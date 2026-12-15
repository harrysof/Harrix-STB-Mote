#!/usr/bin/env python3
"""
scan.py - find HiSilicon HiMultiScreen STBs on the local network.

SSDP alone is fragile (Windows firewall, multiple NICs, IGMP snooping), so this
tries several paths and then optionally port-scans the subnet.

    python scan.py                 # discovery only
    python scan.py --deep          # + TCP probe of the /24 for STB service ports
    python scan.py --deep --net 192.168.100.0/24
"""

from __future__ import annotations

import argparse
import ipaddress
import re
import socket
import struct
import sys
import threading
import time

ST = "urn:schemas-upnp-org:device:HiMultiScreenServerDevice:1"
MC = "239.255.255.250"
# the real device channel (see docs §0.5)
DEVICE_UDP_PORT = 25860
DEVICE_TCP_PORT = 20001
XOR_KEY = 0x5B
MAGIC = "39WwijOog54a"
# ports where an STB could plausibly answer
PROBE_PORTS = [20001, 20000, 2015, 2019, 8822, 8867, 8080, 554]


def local_ipv4() -> list[tuple[str, str, int]]:
    """[(iface-name, ip, prefix)] for real IPv4 interfaces."""
    out = []
    try:
        import psutil  # optional
        for name, addrs in psutil.net_if_addrs().items():
            for a in addrs:
                if a.family == socket.AF_INET and not a.address.startswith("127."):
                    out.append((name, a.address, 24))
        if out:
            return out
    except ImportError:
        pass
    # stdlib fallback: one address via a routed socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 53))
        out.append(("default", s.getsockname()[0], 24))
    except OSError:
        pass
    finally:
        s.close()
    return out


def msearch(dst: str, port: int, src_ip: str, mx: int = 1) -> None:
    msg = ("M-SEARCH * HTTP/1.1\r\n"
           f"HOST: {dst}:{port}\r\n"
           'MAN: "ssdp:discover"\r\n'
           f"MX: {mx}\r\n"
           f"ST: {ST}\r\n\r\n").encode("ascii")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        try:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                         socket.inet_aton(src_ip))
        except OSError:
            pass
        s.bind((src_ip, 0))
        s.sendto(msg, (dst, port))
    finally:
        s.close()


def listen(duration: float, src_ip: str) -> dict[str, str]:
    """Collect SSDP replies. Binds the SSDP port where possible."""
    found: dict[str, str] = {}
    socks = []
    for port in (8009, 1900, 0):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((src_ip, port))
            s.settimeout(0.3)
            socks.append(s)
        except OSError:
            continue
    if not socks:
        return found

    deadline = time.time() + duration
    while time.time() < deadline:
        for s in socks:
            try:
                data, addr = s.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                continue
            text = data.decode("latin-1", "replace")
            loc = re.search(r"(?im)^LOCATION:\s*(\S+)", text)
            if loc and addr[0] not in found:
                found[addr[0]] = loc.group(1).strip()
                print(f"  + SSDP reply from {addr[0]:15} {loc.group(1).strip()}")
    for s in socks:
        s.close()
    return found


def probe_host(ip: str, timeout: float = 0.35) -> list[int]:
    open_ports = []
    for port in PROBE_PORTS:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            if s.connect_ex((ip, port)) == 0:
                open_ports.append(port)
    return open_ports


def deep_scan(net: str, src_ip: str) -> dict[str, list[int]]:
    hosts = [str(h) for h in ipaddress.ip_network(net, strict=False).hosts()]
    hosts = [h for h in hosts if h != src_ip]
    results: dict[str, list[int]] = {}
    lock = threading.Lock()

    def worker(chunk):
        for ip in chunk:
            ports = probe_host(ip)
            if ports:
                with lock:
                    results[ip] = ports
                    print(f"  + {ip:15} open {ports}")

    size = max(1, len(hosts) // 64)
    threads = [threading.Thread(target=worker, args=(hosts[i:i + size],))
               for i in range(0, len(hosts), size)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def describe(location: str) -> None:
    from urllib.parse import urlsplit
    import http.client
    import xml.etree.ElementTree as ET

    p = urlsplit(location)
    try:
        conn = http.client.HTTPConnection(p.hostname, p.port or 80, timeout=4)
        conn.request("GET", p.path or "/")
        resp = conn.getresponse()
        root = ET.fromstring(resp.read())
        conn.close()
    except Exception as ex:  # noqa: BLE001
        print(f"    ! cannot fetch description: {ex}")
        return
    ns = {"d": "urn:schemas-upnp-org:device-1-0"}
    name = root.findtext(".//d:friendlyName", default="?", namespaces=ns)
    udn = root.findtext(".//d:UDN", default="?", namespaces=ns)
    model = root.findtext(".//d:modelName", default="?", namespaces=ns)
    print(f"    friendlyName = {name!r}")
    print(f"    UDN          = {udn}")
    print(f"    modelName    = {model!r}")
    for svc in root.iter():
        if svc.tag.rsplit("}", 1)[-1] != "service":
            continue
        st = svc.findtext("serviceType") or ""
        print(f"      - {st.split(':')[-2] if ':' in st else st:22} "
              f"-> {svc.findtext('controlURL')}")


def device_broadcast(duration: float = 6.0) -> list[str]:
    """Listen on UDP 25860 for the native device records (the real discovery)."""
    print(f"\nlistening for device broadcasts on UDP {DEVICE_UDP_PORT}")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("", DEVICE_UDP_PORT))
    s.settimeout(0.5)
    seen: dict[str, str] = {}
    dead = time.time() + duration
    while time.time() < dead:
        try:
            data, addr = s.recvfrom(2048)
        except socket.timeout:
            continue
        except OSError:
            break
        if len(data) != 108:
            continue
        plain = bytes(b ^ XOR_KEY for b in reversed(data))
        if plain[0:12].decode("ascii", "replace") != MAGIC:
            continue
        model = plain[20:52].split(b"\x00", 1)[0].decode("utf-8", "replace").strip()
        sn_raw = plain[12:20]
        a = ((sn_raw[0] & 255) << 16) | ((sn_raw[1] & 255) << 8) | (sn_raw[2] & 255)
        c = ((sn_raw[3] & 255) << 16) | ((sn_raw[4] & 255) << 8) | (sn_raw[5] & 255)
        sn = f"{a:06d}{c:06d}"
        seen[addr[0]] = f"{model} {sn}"
        print(f"  + {addr[0]:15} {model} {sn}   (tcp {DEVICE_TCP_PORT})")
    s.close()
    print(f"  -> {len(seen)} device(s)")
    return list(seen)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--deep", action="store_true", help="also TCP-probe the /24")
    ap.add_argument("--net", default=None, help="CIDR for --deep")
    args = ap.parse_args(argv)

    ifaces = local_ipv4()
    print("interfaces:")
    for name, ip, plen in ifaces:
        print(f"  {ip}/{plen}  ({name})")
    if not ifaces:
        print("no usable IPv4 interface")
        return 1

    device_broadcast()

    hits: dict[str, str] = {}
    for name, ip, plen in ifaces:
        print(f"\nprobing via {ip} ({name})")
        for dst, port in ((MC, 8009), (MC, 1900), ("255.255.255.255", 8009)):
            for _ in range(2):
                try:
                    msearch(dst, port, ip)
                except OSError as ex:
                    print(f"  ! send {dst}:{port} failed: {ex}")
                time.sleep(0.05)
        # subnet broadcast
        net = ipaddress.ip_network(f"{ip}/{plen}", strict=False)
        try:
            msearch(str(net.broadcast_address), 8009, ip)
        except OSError:
            pass
        hits.update(listen(3.0, ip))

    print("\nSSDP results:", f"{len(hits)} device(s)" if hits else "none")
    for ip, loc in hits.items():
        print(f"  {ip}")
        describe(loc)

    if args.deep:
        targets = []
        for _, ip, plen in ifaces:
            if ip.startswith("172.17.") or ip.startswith("172.28."):
                continue  # skip Hyper-V / docker style virtual nets
            targets.append(args.net or f"{ip}/{plen}")
        for net in targets:
            print(f"\nTCP probe {net} (ports {PROBE_PORTS})")
            res = deep_scan(net, next(i for _, i, _ in ifaces))
            print(f"  {len(res)} host(s) with interesting ports")
            for ip, ports in res.items():
                if 2015 in ports or 2019 in ports or 8867 in ports:
                    print(f"    candidate STB: {ip} -> {ports}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
