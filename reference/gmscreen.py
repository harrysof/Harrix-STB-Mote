#!/usr/bin/env python3
"""
gmscreen.py - reference client for HiSilicon "HiMultiScreen" set-top boxes.

Implements the protocol reconstructed from G-MScreen 1.0.22176
(see docs/g-mscreen-protocol.md). Standard library only.

    python gmscreen.py discover
    python gmscreen.py --ip 192.168.1.20 keys home down down ok
    python gmscreen.py --ip 192.168.1.20 text "hello"
    python gmscreen.py --ip 192.168.1.20 mouse 40 -10

Nothing here has been run against real hardware, so expect to adjust the two
known-soft spots called out in the doc: Ping/Hello output-argument names and
the VIME checkStatus reply layout.
"""

from __future__ import annotations

import argparse
import http.client
import re
import socket
import struct
import sys
import time
import uuid
import xml.etree.ElementTree as ET

SSDP_ADDR = ("239.255.255.250", 8009)
SSDP_ST = "urn:schemas-upnp-org:device:HiMultiScreenServerDevice:1"

SVC_ACCESS = "urn:schemas-upnp-org:service:AccessControlServer:1"
SVC_VINPUT = "urn:schemas-upnp-org:service:VinputControlServer:1"
SVC_VIME = "urn:schemas-upnp-org:service:VIMEControlServer:1"
SVC_MIRROR = "urn:schemas-upnp-org:service:MirrorControlServer:1"
SVC_GSENSOR = "urn:schemas-upnp-org:service:GsensorControlServer:1"

VAR_VINPUT = "HI_UPNP_VAR_VinpuServerURI"
VAR_GSENSOR = "HI_UPNP_VAR_GsensorServerURI"
VAR_VIME_CTL = "HI_UPNP_VAR_VIMEControlServerURI"
VAR_VIME_DATA = "HI_UPNP_VAR_VIMEDataServerURI"

DEFAULT_PORTS = {VAR_VINPUT: 8822, VAR_GSENSOR: 11021,
                 VAR_VIME_CTL: 2015, VAR_VIME_DATA: 2019}

# Action ids (Action.java)
A_VIME_ENABLE = 4353
A_VIME_RET_ENABLE = 4354
A_VIME_DISABLE = 4369
A_VIME_RET_DISABLE = 4370
A_VIME_CHECK = 4385
A_VIME_RET_CHECK = 4386
A_VIME_SEND_TEXT = 20497
A_VIME_RET_SEND_TEXT = 20498
A_VIME_END_INPUT = 20513
A_VIME_RET_END_INPUT = 20514

# Linux input key codes used on the STB side (KeyInfo.java)
KEYS = {
    "back": 158, "home": 102, "menu": 139, "info": 358, "search": 217,
    "up": 103, "down": 108, "left": 105, "right": 106,
    "ok": 28, "enter": 28, "tab": 15, "space": 57, "del": 14, "backspace": 14,
    "volup": 115, "voldown": 114, "mute": 113,
    "play": 164, "stop": 128,
    "chup": 402, "chdown": 403,
    "red": 59, "green": 60, "yellow": 61, "blue": 62,
    "rew": 104, "ff": 109, "f12": 88,
}
for _i, _d in enumerate("1234567890"):
    KEYS[_d] = 2 + _i


# --------------------------------------------------------------------------
# SOAP / HTTP plumbing
# --------------------------------------------------------------------------

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_args(body: bytes) -> dict[str, str]:
    """Flatten the first response element into {element-name: text}."""
    if not body:
        return {}
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return {}
    out: dict[str, str] = {}
    for node in root.iter():
        name = _local(node.tag)
        if name.endswith("Response") and node is not root:
            continue
        if len(node) == 0 and node.text and node.text.strip():
            out.setdefault(name, node.text.strip())
    return out


class Service:
    def __init__(self, stype: str, base: str, el: ET.Element):
        self.type = stype
        self.control_url = _url(base, el.findtext("controlURL") or "/")

    def soap(self, action: str, args: dict, timeout: float = 3.0) -> dict:
        ns = self.type
        body = (
            '<?xml version="1.0"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            f'<s:Body><u:{action} xmlns:u="{ns}">'
            + "".join(f"<{k}>{_esc(v)}</{k}>" for k, v in args.items())
            + f"</u:{action}></s:Body></s:Envelope>"
        ).encode("utf-8")
        return _soap_post(self.control_url, ns, action, body, timeout)


def _esc(value) -> str:
    return (str(value).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))


def _url(base: str, path: str) -> str:
    if path.startswith("http://") or path.startswith("https://"):
        return path
    return base.rstrip("/") + "/" + path.lstrip("/")


def _soap_post(url: str, ns: str, action: str, body: bytes,
               timeout: float) -> dict:
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname, parts.port or 80,
                                      timeout=timeout)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    conn.request("POST", path, body, {
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPACTION": f'"{ns}#{action}"',
        "Connection": "close",
    })
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return _parse_args(data)


def _post_xml(host: str, port: int, body: bytes,
              timeout: float = 3.0) -> tuple[int, bytes]:
    """Raw POST the way HiHttpClient does: HTTP/1.0, no Host, cookies, etc."""
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.settimeout(timeout)
        head = (f"POST / HTTP/1.0\r\n"
                f"CONNECTION: close\r\n"
                f"CONTENT-LENGTH: {len(body)}\r\n\r\n").encode("ascii")
        s.sendall(head + body)
        chunks = []
        while True:
            try:
                b = s.recv(65536)
            except socket.timeout:
                break
            if not b:
                break
            chunks.append(b)
    raw = b"".join(chunks)
    if not raw:
        return 0, b""
    head, _, rest = raw.partition(b"\r\n\r\n")
    status = 0
    m = re.match(rb"HTTP/\d\.\d\s+(\d+)", head)
    if m:
        status = int(m.group(1))
    clen = re.search(rb"(?i)content-length:\s*(\d+)", head)
    if clen:
        rest = rest[:int(clen.group(1))]
    return status, rest


# --------------------------------------------------------------------------
# XML action body (SaxXmlUtil.serialize)
# --------------------------------------------------------------------------

class Argument:
    """One <argument> = one logical argument with N <value> children."""

    def __init__(self, values: list[tuple[str, str, object]] | None = None):
        self.values = values or []


def build_action(action_id: int, name: str, arguments: list[Argument],
                 respond: bool = True, response_id: int = 0) -> bytes:
    def jtype(v) -> str:
        if isinstance(v, bool):
            return "Boolean"
        if isinstance(v, int):
            return "Integer"
        if isinstance(v, float):
            return "Double"
        return "String"

    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="no"?>',
        f'<action id="0x{action_id:x}">',
        f"<name>{name}</name>",
    ]
    if arguments:
        parts.append(f'<argumentList number="{len(arguments)}">')
        for arg in arguments:
            parts.append(f'<argument number="{len(arg.values)}">')
            for key, typ, value in arg.values:
                if typ == "byte[]" and isinstance(value, (bytes, bytearray)):
                    import base64
                    text = base64.b64encode(value).decode("ascii")
                else:
                    text = _esc(value)
                parts.append(f'<value name="{key}" type="{typ}">{text}</value>')
            parts.append("</argument>")
        parts.append("</argumentList>")
    parts.append(f'<response responseFlag="{"yes" if respond else "no"}" '
                 f'responseId="0x{response_id:x}"/>')
    parts.append("</action>")
    return "".join(parts).encode("utf-8")


# --------------------------------------------------------------------------
# Device
# --------------------------------------------------------------------------

class Device:
    def __init__(self, ip: str, location: str, root: ET.Element):
        self.ip = ip
        self.location = location
        self.friendly_name = root.findtext(".//device/friendlyName") or ""
        self.udn = root.findtext(".//device/UDN") or ""
        self.base = re.match(r"(https?://[^/]+)", location).group(1)
        self.services: dict[str, Service] = {}
        for el in root.iter("service"):
            stype = el.findtext("serviceType") or ""
            self.services[stype] = Service(stype, self.base, el)
        self.ports: dict[str, int] = {}
        self.remote_id = _mac()
        self.remote_ip = _local_ip_towards(ip)
        self.support_video = "jpeg"
        self.support_hme = 0

    # -- ports -------------------------------------------------------------
    def query(self, service_type: str, var_name: str) -> str | None:
        svc = self.services.get(service_type)
        if not svc:
            return None
        try:
            out = svc.soap("QueryStateVariable", {"varName": var_name})
        except OSError:
            return None
        for key in ("return", "queryStateVariableReturn", "value"):
            if key in out:
                return out[key]
        return next(iter(out.values()), None)

    def resolve_ports(self) -> None:
        owner = {
            VAR_VINPUT: SVC_VINPUT,
            VAR_GSENSOR: SVC_GSENSOR,
            VAR_VIME_CTL: SVC_VIME,
            VAR_VIME_DATA: SVC_VIME,
        }
        for var, svc in owner.items():
            uri = self.query(svc, var)
            port = DEFAULT_PORTS[var]
            if uri:
                m = re.search(r":(\d+)\s*$", uri.strip())
                if m:
                    port = int(m.group(1))
            self.ports[var] = port

    def port(self, var: str) -> int:
        return self.ports.get(var, DEFAULT_PORTS[var])

    # -- session -----------------------------------------------------------
    def hello(self, timeout: float = 3.0) -> bool:
        svc = self.services.get(SVC_ACCESS)
        if not svc:
            raise RuntimeError("no AccessControlServer service")
        out = svc.soap("Hello", {
            "RemoteID": self.remote_id,
            "RemoteIP": self.remote_ip,
            "Version": "3.0.1.0",
            "DeviceInfo": "python-gmscreen",
            "SDKVersion": 30,
        }, timeout)
        got = out.get("CurrentRemoteID")
        if got is not None and got != self.remote_id:
            return False
        self.support_video = out.get("SupportVideo", self.support_video)
        try:
            self.support_hme = int(out.get("SupportHME", 0))
        except ValueError:
            self.support_hme = 0
        return True

    def ping(self, elapsed_ms: int, timeout: float = 3.0) -> str:
        svc = self.services.get(SVC_ACCESS)
        if not svc:
            raise RuntimeError("no AccessControlServer service")
        out = svc.soap("Ping", {
            "RemoteID": self.remote_id,
            "PingTime": elapsed_ms,
        }, timeout)
        values = list(out.values())
        return values[0] if values else ""

    def byebye(self) -> None:
        svc = self.services.get(SVC_ACCESS)
        if svc:
            svc.soap("Byebye", {"RemoteID": self.remote_id})

    def start_vinput(self) -> bool:
        svc = self.services.get(SVC_VINPUT)
        return bool(svc and svc.soap("StartVinput", {"RemoteID": self.remote_id}))

    # -- input (UDP) -------------------------------------------------------
    def _send_input(self, payload: bytes, port: int | None = None) -> None:
        if len(payload) < 12:
            raise ValueError("payload too short")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(payload, (self.ip, port or self.port(VAR_VINPUT)))

    def key(self, code: int, hold_ms: int = 0) -> None:
        self._send_input(_keyboard(code, 1))
        if hold_ms:
            time.sleep(hold_ms / 1000.0)
        self._send_input(_keyboard(code, 0))

    def key_named(self, name: str) -> None:
        self.key(KEYS[name.lower()])

    def mouse(self, kind: int, dx: int = 0, dy: int = 0) -> None:
        self._send_input(_mouse(kind, dx, dy))

    def touch(self, points: list[tuple[int, int, bool]]) -> None:
        self._send_input(_touch(points))

    def sensor(self, stype: int, x: float, y: float, z: float) -> None:
        self._send_input(_sensor(stype, x, y, z), port=self.port(VAR_GSENSOR))

    # -- VIME --------------------------------------------------------------
    def vime_enable(self) -> int | None:
        """POST enableVirtualIME to the control port. Returns the reply id."""
        status, body = _post_xml(self.ip, self.port(VAR_VIME_CTL), build_action(
            A_VIME_ENABLE, "enableVirtualIME", [Argument()],
            True, A_VIME_RET_ENABLE))
        if status != 200:
            return None
        out = _parse_args(body)
        return 0 if not out else A_VIME_RET_ENABLE

    def vime_disable(self) -> None:
        _post_xml(self.ip, self.port(VAR_VIME_CTL), build_action(
            A_VIME_DISABLE, "disableVirtualIME", [Argument()],
            True, A_VIME_RET_DISABLE))

    def vime_check(self, status_index: int) -> int | None:
        status, body = _post_xml(self.ip, self.port(VAR_VIME_CTL), build_action(
            A_VIME_CHECK, "checkStatus",
            [Argument([("status", "Integer", status_index)])],
            True, A_VIME_RET_CHECK))
        if status != 200:
            return None
        root = ET.fromstring(body) if body else None
        if root is None:
            return None
        values = [n.text for n in root.iter() if _local(n.tag) == "value"]
        if len(values) >= 2 and values[1] is not None:
            try:
                return int(values[1])
            except ValueError:
                return None
        return None

    def vime_send_text(self, text: str, sequence: int = 0,
                       start: int = 0, end: int | None = None) -> None:
        if end is None:
            end = start + len(text)
        _post_xml(self.ip, self.port(VAR_VIME_DATA), build_action(
            A_VIME_SEND_TEXT, "sendText",
            [Argument([
                ("sequence", "Integer", sequence),
                ("srcText", "String", text),
                ("srcStartSelection", "Integer", start),
                ("srcEndSelection", "Integer", end),
            ])],
            True, A_VIME_RET_SEND_TEXT))

    def vime_end_input(self, ime_options: int = 0) -> None:
        _post_xml(self.ip, self.port(VAR_VIME_DATA), build_action(
            A_VIME_END_INPUT, "endInputFromPhone",
            [Argument([("imeOptions", "Integer", ime_options)])],
            True, A_VIME_RET_END_INPUT))

    # -- mirror ------------------------------------------------------------
    def mirror_start(self, fps: int = 15, source: str | None = None,
                     video_play: int = 0, cport: int = 8888) -> bool:
        svc = self.services.get(SVC_MIRROR)
        if not svc:
            return False
        param = (f"fps={fps},resend=0,cip={self.remote_ip},cport={cport},"
                 f"video_play={video_play},source={source or self.support_video}")
        svc.soap("SetMirrorParameter", {
            "RemoteID": self.remote_id, "MirrorParameter": param})
        for _ in range(2):
            if svc.soap("StartMirror", {"RemoteID": self.remote_id}):
                return True
        return False

    def mirror_stop(self) -> None:
        svc = self.services.get(SVC_MIRROR)
        if svc:
            svc.soap("StopMirror", {"RemoteID": self.remote_id})


# --------------------------------------------------------------------------
# Packet builders (all little-endian)
# --------------------------------------------------------------------------

def _header(msg_type: int, total: int) -> bytes:
    return struct.pack("<6H", 1, 2, msg_type, total, 0, 0)


def _keyboard(code: int, state: int) -> bytes:
    return _header(2, 22) + struct.pack("<Hii", 263, code, state)


def _mouse(kind: int, dx: int, dy: int) -> bytes:
    return _header(3, 22) + struct.pack("<hii", kind, int(dx), int(dy))


def _touch(points: list[tuple[int, int, bool]]) -> bytes:
    count = max(2, min(5, len(points)))
    body = struct.pack("<i", count)
    for i in range(5):
        if i < len(points):
            x, y, pressed = points[i]
            body += struct.pack("<iii", x, y, 1 if pressed else 0)
        else:
            body += struct.pack("<iii", 0, 0, 0)
    return _header(4, 12 + len(body)) + body


def _sensor(stype: int, x: float, y: float, z: float) -> bytes:
    return struct.pack("<3H3f", 0, stype, 0, x, y, z)


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------

def discover(timeout: float = 2.5) -> list[Device]:
    msg = ("M-SEARCH * HTTP/1.1\r\n"
           f"HOST: {SSDP_ADDR[0]}:{SSDP_ADDR[1]}\r\n"
           'MAN: "ssdp:discover"\r\n'
           "MX: 2\r\n"
           f"ST: {SSDP_ST}\r\n\r\n").encode("ascii")

    locations: dict[str, str] = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.settimeout(0.4)
        s.sendto(msg, SSDP_ADDR)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data, addr = s.recvfrom(4096)
            except socket.timeout:
                continue
            text = data.decode("latin-1", "replace")
            m = re.search(r"(?im)^LOCATION:\s*(\S+)", text)
            if m:
                locations[addr[0]] = m.group(1).strip()

    devices = []
    for ip, location in locations.items():
        try:
            root = ET.fromstring(_http_get(location))
        except (OSError, ET.ParseError):
            continue
        devices.append(Device(ip, location, root))
    return devices


def _http_get(url: str, timeout: float = 4.0) -> bytes:
    from urllib.parse import urlsplit

    p = urlsplit(url)
    conn = http.client.HTTPConnection(p.hostname, p.port or 80, timeout=timeout)
    conn.request("GET", p.path or "/", headers={"Connection": "close"})
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return data


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _mac() -> str:
    n = uuid.getnode()
    return ":".join(f"{(n >> (8 * i)) & 0xFF:02x}" for i in range(5, -1, -1))


def _local_ip_towards(target: str) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 9))
        return s.getsockname()[0]
    finally:
        s.close()


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _pick(ip: str | None) -> Device:
    devices = discover()
    if not devices:
        sys.exit("no HiMultiScreen device found (are you on the same LAN?)")
    if ip:
        for d in devices:
            if d.ip == ip:
                return d
        sys.exit(f"{ip} not found; saw: {', '.join(d.ip for d in devices)}")
    return devices[0]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="HiMultiScreen reference client")
    ap.add_argument("--ip", help="STB address (default: first discovered)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("discover")
    sub.add_parser("hello")

    p = sub.add_parser("keys")
    p.add_argument("names", nargs="+", help="e.g. home down down ok")

    p = sub.add_parser("code")
    p.add_argument("value", type=int)

    p = sub.add_parser("mouse")
    p.add_argument("dx", type=int)
    p.add_argument("dy", type=int)

    p = sub.add_parser("touch")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)

    p = sub.add_parser("text")
    p.add_argument("text")

    sub.add_parser("mirror")

    args = ap.parse_args(argv)

    if args.cmd == "discover":
        for d in discover():
            print(f"{d.ip:15} {d.udn}  {d.friendly_name}")
        return 0

    dev = _pick(args.ip)
    print(f"# {dev.ip} {dev.friendly_name!r} id={dev.remote_id}")

    if args.cmd == "hello":
        dev.resolve_ports()
        print("ports:", dev.ports)
        print("hello:", dev.hello())
        print("support_video:", dev.support_video, "hme:", dev.support_hme)
        return 0

    dev.resolve_ports()
    if not dev.hello():
        sys.exit("Hello refused (another phone may hold the session)")

    if args.cmd == "keys":
        dev.start_vinput()
        for name in args.names:
            dev.key_named(name)
            time.sleep(0.08)
    elif args.cmd == "code":
        dev.start_vinput()
        dev.key(args.value)
    elif args.cmd == "mouse":
        dev.start_vinput()
        dev.mouse(256, args.dx, args.dy)
    elif args.cmd == "touch":
        dev.start_vinput()
        dev.touch([(args.x, args.y, True)])
        time.sleep(0.05)
        dev.touch([(args.x, args.y, False)])
    elif args.cmd == "text":
        print("vime enable ->", dev.vime_enable())
        dev.vime_send_text(args.text)
    elif args.cmd == "mirror":
        print("mirror:", dev.mirror_start())

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
