#!/usr/bin/env python3
"""
mock_stb.py - local fake set-top box for testing the Java/Android client.

Listens on TCP 20001, speaks the real login handshake, returns a synthetic
108-byte record, then accepts framed commands and prints them. By default it
advertises XML mode; pass --json to advertise compact-JSON mode (flag bit 6).
Like a real receiver it answers action requests with 16-byte GCDH frames and
rejects bodies in the wrong format with status 2 (format error).

    python android/tools/mock_stb.py
    python android/tools/mock_stb.py 20001 --json
    java -cp android/tools/out com.harris.stbremote.ProtoCheck --no-scan 127.0.0.1
"""
import argparse
import re
import socket
import struct
import sys
import time
import zlib

MAGIC = b"39WwijOog54a"
XOR = 0x5B
HANDSHAKE = b"HANDSHAKE_MOBILE"


def obfuscate(plain: bytes) -> bytes:
    return bytes(b ^ XOR for b in reversed(plain))


def make_record(json_mode: bool = False) -> bytes:
    b = bytearray(108)
    b[0:12] = MAGIC
    b[12:18] = bytes([0x01, 0x5F, 0xFE, 0x05, 0x87, 0x72])
    model = b"MOCK-STB"
    b[20:20 + len(model)] = model
    b[68:72] = bytes([1, 0, 0, 127])          # 127.0.0.1, stored reversed
    b[72] = 96                                 # platform id
    b[73], b[74] = 1, 88                       # sw 344
    b[75] = 64                                 # customer
    b[76] = 7                                  # model id
    b[84] = 4 | (0x40 if json_mode else 0)     # sat + optional JSON mode bit
    b[85] = 1                                  # sat finder
    b[88] = 14                                 # like platform
    return obfuscate(bytes(b))


def recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return buf
        buf += chunk
    return buf


def read_frame(conn: socket.socket):
    head = recv_exact(conn, 5)
    if len(head) < 5:
        return None, head
    if head != b"Start":
        return None, head
    size_raw = recv_exact(conn, 7)
    tail = recv_exact(conn, 3)
    if tail != b"End" or not size_raw.isdigit():
        return None, head + size_raw + tail
    size = int(size_raw)
    return recv_exact(conn, size), b""


def send_gcdh(conn: socket.socket, mtype: int, status: int = 0,
              body: bytes = b"") -> None:
    payload = zlib.compress(body) if body else b""
    header = b"GCDH" + struct.pack("<III", len(payload), mtype, status)
    conn.sendall(header + payload)


def parse_request(frame: bytes):
    """Return (request_id, kind) where kind is 'json' or 'xml'."""
    if frame.lstrip().startswith(b"{"):
        m = re.search(rb'"request"\s*:\s*"?(\d+)"?', frame)
        return (int(m.group(1)) if m else None), "json"
    m = re.search(rb'<Command\s+request="(\d+)"', frame)
    return (int(m.group(1)) if m else None), "xml"


def handle_client(conn: socket.socket, addr, json_mode: bool) -> None:
    print("client:", addr, flush=True)
    conn.settimeout(30)
    try:
        handshake = recv_exact(conn, len(HANDSHAKE))
        print("handshake:", handshake, flush=True)
        if handshake != HANDSHAKE:
            print("unexpected handshake", flush=True)
            return
        conn.sendall(HANDSHAKE)

        # the app waits 300 ms before sending 998
        time.sleep(0.35)
        frame, garbage = read_frame(conn)
        if frame is None:
            print("bad frame:", garbage, flush=True)
            return
        print("login frame:", frame.decode("utf-8", "replace"), flush=True)
        if b'request="998"' not in frame:
            print("expected request 998", flush=True)
            return

        conn.sendall(make_record(json_mode))
        print("sent 108-byte record (mode=%s)" % ("json" if json_mode else "xml"),
              flush=True)
        # Unsolicited notification a real box may send while becoming master.
        send_gcdh(conn, 2015, 0)

        while True:
            frame, garbage = read_frame(conn)
            if frame is None:
                print("connection closed / bad frame:", garbage, flush=True)
                break
            text = frame.decode("utf-8", "replace")
            print("command:", text, flush=True)
            rid, kind = parse_request(frame)
            expected = "json" if json_mode else "xml"
            if rid is None:
                send_gcdh(conn, 0, 2)
                continue
            if kind != expected:
                print("  -> status 2 (format error): expected", expected, flush=True)
                send_gcdh(conn, rid, 2)
                continue
            # Replies the real box sends: empty ACK for actions, body for status.
            if rid == 19:
                body = b'[{"Data":"0"}]' if json_mode else (
                    b'<?xml version="1.0" encoding="UTF-8"?>'
                    b'<Command request="19"><parm><Data>0</Data></parm></Command>')
                send_gcdh(conn, 19, 0, body)
            else:
                send_gcdh(conn, rid, 0)
    except (OSError, socket.timeout) as ex:
        print("client error:", ex, flush=True)
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("port", nargs="?", type=int, default=20001)
    ap.add_argument("--json", action="store_true",
                    help="advertise compact-JSON mode (flags bit 6)")
    args = ap.parse_args()

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", args.port))
    server.listen(4)
    print(f"mock STB listening on 0.0.0.0:{args.port} "
          f"({'json' if args.json else 'xml'} mode)", flush=True)

    try:
        while True:
            conn, addr = server.accept()
            handle_client(conn, addr, args.json)
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
