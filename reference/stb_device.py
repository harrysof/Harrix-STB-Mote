#!/usr/bin/env python3
"""
stb_device.py - discovery and login for the set-top box family used by G-MScreen.

This is the *real* path the app uses. The HiSilicon UPnP/SSDP code in the APK is
a secondary subsystem (mirror page + VIME); device discovery and the control
channel are these:

  discovery : UDP broadcast on port 25860, 108-byte device records,
              obfuscated by reversing the buffer and XOR-ing every byte with 0x5B
  login     : TCP <ip>:20001, ASCII "HANDSHAKE_MOBILE" (16-byte echo),
              then a framed <Command request="998"> with <data>/<uuid>,
              answered with the same 108-byte device record
  format    : the login record's flags byte bit 6 selects the body format for
              every later request: 0 = XML, 1 = compact JSON (all values strings).
              Login request 998 itself is always XML.
  commands  : TCP, ASCII framing  "Start" + %07d length + "End" + body
  replies   : 16-byte little-endian header "GCDH" + len + type + status,
              followed by len bytes of zlib-compressed body when len > 0
  keepalive : request 26 every ~10 s; the receiver drops idle clients

The box also answers "HANDSHAKE_MOBILE_LIST" with the 108-byte record, but it
closes the socket afterwards; that variant is only a port probe, not a session.

Verified against GN-MAMO 090110362354 @ 192.168.100.6.

    python stb_device.py discover
    python stb_device.py --ip 192.168.100.6 info
    python stb_device.py --ip 192.168.100.6 key 5
"""

from __future__ import annotations

import argparse
import json
import platform
import socket
import struct
import sys
import threading
import time
import uuid
import zlib
from xml.sax.saxutils import escape

DISCOVERY_PORT = 25860
LOGIN_PORT = 20001
XOR_KEY = 0x5B
MAGIC = "39WwijOog54a"
RECORD_LEN = 108
HANDSHAKE = b"HANDSHAKE_MOBILE"
XML_DECL = "<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>"

GCDH_MAGIC = b"GCDH"
GCDH_HEADER_LEN = 16
KEEPALIVE_INTERVAL = 10.0

# Command ids (mktvsmart.screen.q); only the ones confirmed in the decompiled
# serialiser are listed here.
CMD_GET_APP_LIST = 12289   # legacy HiSilicon HTTP path, not this channel
CMD_KEEPALIVE = 26         # empty body, sent every ~10 s
CMD_LOGIN = 998            # <Command request="998"><data>..</data><uuid>..</uuid>
CMD_KEY = 1040             # XML: <KeyValue>N</KeyValue> / JSON: array:[{KeyValue}]


def deobfuscate(buf: bytes) -> bytes:
    """Reverse the buffer and XOR every byte with 0x5B (self-inverse)."""
    return bytes(b ^ XOR_KEY for b in reversed(buf))


class Device:
    def __init__(self, raw: bytes):
        b = deobfuscate(raw)
        if b[0:12].decode("ascii", "replace") != MAGIC:
            raise ValueError("bad magic: not a device record")
        self.raw = b
        self.sn_raw = b[12:20]
        self.sn = self._sn()
        self.model = b[20:52].split(b"\x00", 1)[0].decode("utf-8", "replace").strip()
        self.cpu_chip_id = b[52:60].hex()
        self.flash_id = b[60:68].hex()
        self.ip = f"{b[71]}.{b[70]}.{b[69]}.{b[68]}"
        self.platform_id = b[72]
        self.sw_version = (b[73] << 8) | b[74]
        self.customer_id = b[75]
        self.model_id = b[76]
        self.sw_sub_version = b[80] | (b[81] << 8) | (b[82] << 16) | (b[83] << 24)
        flags, flags2 = b[84], b[85]
        self.connected_full = flags & 1
        self.client_type = (flags & 2) >> 1
        self.sat_enable = (flags & 4) >> 2
        self.sat2ip_enable = (flags & 0x18) >> 3
        # bit 6 = body format (0 XML, 1 JSON); bit 7 = spectrum analyser
        self.send_data_type = (flags >> 6) & 1
        self.spectrum_enable = (flags >> 7) & 1
        self.use_json = bool(self.send_data_type)
        self.sat_finder_enable = flags2 & 1
        self.dlna_enable = (flags2 & 2) >> 1
        self.ott_enable = (flags2 & 4) >> 2
        self.like_platform_id = b[88]

    def _sn(self) -> str:
        b = self.sn_raw
        a = ((b[0] & 255) << 16) | ((b[1] & 255) << 8) | (b[2] & 255)
        c = ((b[3] & 255) << 16) | ((b[4] & 255) << 8) | (b[5] & 255)
        return f"{a:06d}{c:06d}"

    def __str__(self) -> str:
        return (f"{self.model} {self.sn} @ {self.ip} "
                f"(platform={self.platform_id} sw={self.sw_version} "
                f"sat={self.sat_enable} sat2ip={self.sat2ip_enable} "
                f"fmt={'json' if self.use_json else 'xml'})")


def discover(timeout: float = 6.0) -> dict[str, Device]:
    """Listen for device broadcasts. The STB sends them spontaneously."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("", DISCOVERY_PORT))
    except OSError:
        # another instance (or the phone app's port forward) may hold it
        s.close()
        return {}
    s.settimeout(0.5)
    found: dict[str, Device] = {}
    dead = time.time() + timeout
    try:
        while time.time() < dead:
            try:
                data, addr = s.recvfrom(2048)
            except socket.timeout:
                continue
            if len(data) != RECORD_LEN:
                continue
            try:
                dev = Device(data)
            except ValueError:
                continue
            found[addr[0]] = dev
    finally:
        s.close()
    return found


class Session:
    """One TCP control connection to a box.

    A background reader drains the receiver's GCDH reply/notification frames and
    a keepalive thread sends request 26 so the receiver does not drop the client.
    """

    def __init__(self, ip: str, port: int = LOGIN_PORT, timeout: float = 5.0,
                 on_lost=None):
        self.ip = ip
        self.port = port
        self.timeout = timeout
        self.sock = socket.create_connection((ip, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.device: Device | None = None
        self.model = platform.node() or "PythonRemote"
        self.uuid = f"{uuid.uuid4()}-{uuid.uuid4()}"
        self.use_json = False
        self._on_lost = on_lost

        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._closed = False
        self._alive = True
        self._lost_notified = False
        self._replies: dict[int, list[tuple[int, bytes, bytes]]] = {}
        self._reply_counts: dict[int, int] = {}
        self._reader_thread: threading.Thread | None = None
        self._keepalive_thread: threading.Thread | None = None

    # -- login -------------------------------------------------------------
    def login(self) -> Device:
        """Open a control session and return the device record.

        mktvsmart.screen.t.c:
          1. write HANDSHAKE_MOBILE, read its 16-byte echo
          2. wait 300 ms
          3. send <Command request="998"><data>MODEL</data><uuid>..</uuid>
          4. read the 108-byte record; the socket stays open for commands

        Request 998 is always XML even when the receiver later expects JSON.
        HANDSHAKE_MOBILE_LIST also returns the record, but the box closes the
        connection after it, so it cannot be used to send keys.
        """
        self.sock.sendall(HANDSHAKE)
        echo = self._read_exact(len(HANDSHAKE))
        if echo.strip() != HANDSHAKE:
            raise RuntimeError(f"bad handshake echo: {echo!r}")
        time.sleep(0.3)
        payload = self._xml_payload(
            CMD_LOGIN,
            f"<data>{escape(self.model)}</data>"
            f"<uuid>{escape(self.uuid)}</uuid>",
        )
        self.send_frame(payload)
        raw = self._read_exact(RECORD_LEN)
        if len(raw) != RECORD_LEN:
            raise RuntimeError(f"short login record: {len(raw)} bytes")
        self.device = Device(raw)
        if self.device.connected_full:
            self.close()
            raise RuntimeError(
                "STB reports no free client slot (connected_full is set)")
        self.use_json = self.device.use_json
        self.sock.settimeout(1.0)
        self._start_background()
        return self.device

    def _read_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            try:
                chunk = self.sock.recv(n - len(buf))
            except socket.timeout:
                break
            if not chunk:
                break
            buf += chunk
        return buf

    def _start_background(self) -> None:
        self._reader_thread = threading.Thread(
            target=self._reader_loop, daemon=True, name="stb-reader")
        self._reader_thread.start()
        self._keepalive_thread = threading.Thread(
            target=self._keepalive_loop, daemon=True, name="stb-keepalive")
        self._keepalive_thread.start()

    # -- framing / payloads ------------------------------------------------
    @staticmethod
    def _xml_payload(request: int, body: str = "") -> bytes:
        if body:
            xml = f'{XML_DECL}<Command request="{request}">{body}</Command>'
        else:
            # Android's KXmlSerializer self-closes an empty element.
            xml = f'{XML_DECL}<Command request="{request}" />'
        return xml.encode("utf-8")

    def _json_payload(self, request: int, fields: dict | None = None) -> bytes:
        obj: dict = {"request": str(request)}
        if fields:
            obj.update(fields)
        # Compact separators matter: the receiver silently rejects spaced JSON.
        return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def send_frame(self, payload: str | bytes) -> None:
        data = payload.encode("utf-8") if isinstance(payload, str) else payload
        frame = b"Start" + f"{len(data):07d}".encode() + b"End" + data
        with self._send_lock:
            if self._closed or not self._alive:
                raise ConnectionError("session is closed")
            try:
                self.sock.sendall(frame)
            except OSError as ex:
                self._mark_lost(f"send failed: {ex}")
                raise ConnectionError(f"send failed: {ex}") from ex

    def send_request(self, request: int, body: str = "",
                     fields: dict | None = None) -> bytes:
        """Send one request in the receiver's negotiated body format."""
        if self.use_json:
            payload = self._json_payload(request, fields)
        else:
            payload = self._xml_payload(request, body)
        self.send_frame(payload)
        return payload

    def command(self, request: int, body: str = "") -> None:
        """Send an XML command; in JSON mode an empty body becomes {"request":N}."""
        if self.use_json:
            if body:
                raise ValueError("XML body passed in JSON mode; use fields=...")
            self.send_request(request)
        else:
            self.send_request(request, body)

    def key(self, value: int) -> None:
        """Send a remote-control key. The value is the box's own key code."""
        if self.use_json:
            self.send_request(CMD_KEY, fields={"array": [{"KeyValue": str(value)}]})
        else:
            self.send_request(CMD_KEY, f"<KeyValue>{value}</KeyValue>")

    # -- raw console -------------------------------------------------------
    def build_raw_payload(self, request: int, body: str = "") -> bytes:
        """Build a payload for the console; accepts XML body or compact JSON."""
        if not self.use_json:
            return self._xml_payload(request, body.strip())
        text = body.strip()
        if not text:
            obj: dict = {"request": str(request)}
        else:
            try:
                if text.startswith("{"):
                    parsed = json.loads(text)
                else:
                    parsed = json.loads("{" + text + "}")
            except json.JSONDecodeError as ex:
                raise ValueError(
                    'JSON body must be fields like "array":[{"KeyValue":"5"}] '
                    f"or a full object: {ex}") from ex
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object")
            if "request" not in parsed:
                parsed = {"request": str(request), **parsed}
            obj = parsed
        return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def reply_count(self, mtype: int) -> int:
        with self._cond:
            return self._reply_counts.get(mtype, 0)

    def wait_reply(self, mtype: int, before: int = 0,
                   timeout: float = 1.0) -> tuple[int, bytes, bytes] | None:
        """Wait for a new reply of `mtype`; returns (status, wire, body)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._reply_counts.get(mtype, 0) <= before:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed or not self._alive:
                    return None
                self._cond.wait(remaining)
            return self._replies[mtype][-1]

    def send_raw(self, request: int, body: str = "", read: bool = False,
                 timeout: float = 1.0):
        """Console helper: send arbitrary request and optionally wait for reply."""
        payload = self.build_raw_payload(request, body)
        before = self.reply_count(request) if read else 0
        self.send_frame(payload)
        reply = self.wait_reply(request, before, timeout) if read else None
        return payload, reply

    # -- background threads ------------------------------------------------
    def _reader_loop(self) -> None:
        buf = bytearray()
        try:
            while not self._stop.is_set() and self._alive:
                try:
                    chunk = self.sock.recv(65536)
                except socket.timeout:
                    continue
                except OSError as ex:
                    if not self._stop.is_set():
                        self._mark_lost(f"read failed: {ex}")
                    break
                if not chunk:
                    if not self._stop.is_set():
                        self._mark_lost("connection closed by STB")
                    break
                buf.extend(chunk)
                while True:
                    if len(buf) < 4:
                        break
                    if bytes(buf[:4]) != GCDH_MAGIC:
                        idx = buf.find(GCDH_MAGIC, 1)
                        if idx < 0:
                            del buf[:-3]
                            break
                        del buf[:idx]
                        continue
                    if len(buf) < GCDH_HEADER_LEN:
                        break
                    length, mtype, status = struct.unpack_from("<III", buf, 4)
                    if length > 8 * 1024 * 1024:
                        del buf[:4]
                        continue
                    if len(buf) < GCDH_HEADER_LEN + length:
                        break
                    wire = bytes(buf[:GCDH_HEADER_LEN + length])
                    raw_body = bytes(buf[GCDH_HEADER_LEN:GCDH_HEADER_LEN + length])
                    del buf[:GCDH_HEADER_LEN + length]
                    body = b""
                    if raw_body:
                        try:
                            body = zlib.decompress(raw_body)
                        except zlib.error:
                            body = raw_body
                    with self._cond:
                        self._replies.setdefault(mtype, []).append(
                            (status, wire, body))
                        self._reply_counts[mtype] = (
                            self._reply_counts.get(mtype, 0) + 1)
                        self._cond.notify_all()
        finally:
            with self._cond:
                self._cond.notify_all()

    def _keepalive_loop(self) -> None:
        while not self._stop.wait(KEEPALIVE_INTERVAL):
            if not self._alive or self._closed:
                break
            try:
                self.send_request(CMD_KEEPALIVE)
            except Exception as ex:
                if not self._closed:
                    self._mark_lost(f"keepalive failed: {ex}")
                break

    def _mark_lost(self, reason: str) -> None:
        notify = False
        with self._state_lock:
            if self._closed or not self._alive:
                return
            self._alive = False
            if not self._lost_notified:
                self._lost_notified = True
                notify = True
        try:
            self.sock.close()
        except OSError:
            pass
        with self._cond:
            self._cond.notify_all()
        if notify and self._on_lost is not None:
            try:
                self._on_lost(reason)
            except Exception:
                pass

    @property
    def alive(self) -> bool:
        return self._alive and not self._closed

    def close(self) -> None:
        with self._state_lock:
            self._closed = True
            self._alive = False
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        with self._cond:
            self._cond.notify_all()
        for thread in (self._reader_thread, self._keepalive_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=0.5)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ip")
    ap.add_argument("--port", type=int, default=LOGIN_PORT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("discover")
    sub.add_parser("info")
    p = sub.add_parser("key")
    p.add_argument("value", type=int)
    args = ap.parse_args(argv)

    if args.cmd == "discover":
        devs = discover()
        if not devs:
            print("no device broadcasts on UDP", DISCOVERY_PORT)
            return 1
        for ip, d in devs.items():
            print(f"  {ip:16} {d}")
        return 0

    if not args.ip:
        devs = discover()
        if not devs:
            sys.exit("no device found; pass --ip")
        args.ip = next(iter(devs))
        print(f"using {args.ip}")

    s = Session(args.ip, args.port)
    dev = s.login()
    if args.cmd == "info":
        for k, v in vars(dev).items():
            if k != "raw":
                print(f"  {k:18} {v}")
    elif args.cmd == "key":
        s.key(args.value)
        # Give the receiver a moment to process and ACK before we close.
        time.sleep(0.25)
        print(f"sent key {args.value} ({'json' if s.use_json else 'xml'} mode)")
    s.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
