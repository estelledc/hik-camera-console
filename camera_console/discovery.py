"""LAN Hikvision device discovery via SADP multicast (with macOS IP_BOUND_IF) and ARP fallback."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ipaddress
import platform
import re
import select
import socket
import struct
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

SADP_MCAST_ADDR = "239.255.255.250"
SADP_MCAST_PORT = 37020
# macOS / BSD socket option for binding a socket to a specific interface index
IP_BOUND_IF = 25

# Common Hikvision OUI prefixes (lowercase, colon-separated)
HIKVISION_OUI_PREFIXES = (
    "18:68:cb",
    "28:57:be",
    "44:19:b6",
    "4c:bd:8f",
    "54:c4:15",
    "64:db:8b",
    "80:7c:62",
    "a4:14:37",
    "b4:a3:82",
    "bc:ad:28",
    "c0:56:e3",
    "c4:2f:90",
    "e0:ba:ad",
    "ec:a9:71",
)


_NON_HEX_MAC_RE = re.compile(r"[^0-9a-fA-F]")
_IFCONFIG_HDR_RE = re.compile(r"^([a-zA-Z0-9]+):\s+flags=\d+<([^>]*)>")
_IFCONFIG_INET_RE = re.compile(r"^\s+inet\s+(\d+\.\d+\.\d+\.\d+)\s+")
_ARP_LINE_RE = re.compile(r"\((\d+\.\d+\.\d+\.\d+)\)\s+at\s+([0-9a-fA-F:]+)")


def normalize_mac(mac: str) -> str:
    cleaned = _NON_HEX_MAC_RE.sub("", mac or "").lower()
    if len(cleaned) != 12:
        return (mac or "").strip().lower()
    return ":".join(cleaned[i : i + 2] for i in range(0, 12, 2))


def _list_physical_ipv4_interfaces() -> List[Tuple[str, int, str]]:
    """Return list of (ifname, ifindex, ipv4_addr) for active non-TUN physical interfaces."""
    results: List[Tuple[str, int, str]] = []
    if platform.system() == "Darwin":
        try:
            out = subprocess.check_output(
                ["/sbin/ifconfig"], text=True, stderr=subprocess.DEVNULL, timeout=3.0
            )
        except Exception:
            return results
        current_if = ""
        is_up = False
        for line in out.splitlines():
            m = _IFCONFIG_HDR_RE.match(line)
            if m:
                current_if = m.group(1)
                flags = m.group(2).split(",")
                is_up = "UP" in flags and "LOOPBACK" not in flags
                continue
            if not current_if or not is_up:
                continue
            if current_if.startswith(("lo", "utun", "awdl", "llw", "anpi", "ap", "bridge", "gif", "stf")):
                continue
            m_inet = _IFCONFIG_INET_RE.match(line)
            if m_inet:
                ip_str = m_inet.group(1)
                try:
                    ip_obj = ipaddress.IPv4Address(ip_str)
                    if ip_obj.is_loopback or ip_obj.is_link_local:
                        continue
                    idx = socket.if_nametoindex(current_if)
                    results.append((current_if, idx, ip_str))
                except Exception:
                    continue
        return results

    # Generic fallback for Linux / other Unix
    try:
        out = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show", "up"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
        )
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            ifname = parts[1]
            if ifname.startswith(("lo", "tun", "tap", "docker", "br-", "veth")):
                continue
            ip_str = parts[3].split("/", 1)[0]
            try:
                ip_obj = ipaddress.IPv4Address(ip_str)
                if ip_obj.is_loopback or ip_obj.is_link_local:
                    continue
                idx = socket.if_nametoindex(ifname)
                results.append((ifname, idx, ip_str))
            except Exception:
                continue
    except Exception:
        pass
    return results


def parse_sadp_response(payload: bytes, source_ip: str = "") -> Optional[Dict[str, Any]]:
    """Parse a Hikvision SADP XML ProbeMatch packet."""
    try:
        text = payload.decode("utf-8", errors="replace").strip()
        if not text.startswith("<"):
            return None
        root = ET.fromstring(text)
    except ET.ParseError:
        return None

    def find_text(tag: str) -> str:
        for el in root.iter():
            local = el.tag.split("}", 1)[-1]
            if local == tag and el.text:
                return el.text.strip()
        return ""

    ip_addr = find_text("IPv4Address") or source_ip
    mac = normalize_mac(find_text("MAC"))
    if not ip_addr and not mac:
        return None

    http_port_raw = find_text("HttpPort") or "80"
    try:
        http_port = int(http_port_raw)
    except ValueError:
        http_port = 80

    return {
        "host": ip_addr,
        "http_port": http_port,
        "mac": mac,
        "model": find_text("DeviceDescription") or find_text("DeviceType"),
        "firmware": find_text("SoftwareVersion"),
        "serial": find_text("DeviceSN"),
        "dhcp": find_text("DHCP").lower() == "true",
        "source": "sadp",
    }


def _discover_sadp(timeout: float = 2.0) -> List[Dict[str, Any]]:
    probe_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        f"<Probe><Uuid>{uuid.uuid4()}</Uuid><Types>inquiry</Types></Probe>"
    ).encode("utf-8")

    interfaces = _list_physical_ipv4_interfaces()
    sockets: List[socket.socket] = []

    def make_sock(ifindex: Optional[int], ip_str: Optional[str]) -> Optional[socket.socket]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            if ifindex is not None and platform.system() == "Darwin":
                try:
                    sock.setsockopt(socket.IPPROTO_IP, IP_BOUND_IF, struct.pack("I", ifindex))
                except OSError:
                    pass
            if ip_str:
                try:
                    sock.setsockopt(
                        socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip_str)
                    )
                except OSError:
                    pass
                sock.bind((ip_str, 0))
            else:
                sock.bind(("", 0))
            sock.setblocking(False)
            sock.sendto(probe_xml, (SADP_MCAST_ADDR, SADP_MCAST_PORT))
            return sock
        except OSError:
            sock.close()
            return None

    if interfaces:
        for _ifname, ifindex, ip_str in interfaces:
            s = make_sock(ifindex, ip_str)
            if s is not None:
                sockets.append(s)
    if not sockets:
        s = make_sock(None, None)
        if s is not None:
            sockets.append(s)

    found: Dict[str, Dict[str, Any]] = {}
    deadline = time.monotonic() + max(0.3, timeout)
    try:
        while sockets and time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            readable, _, _ = select.select(sockets, [], [], min(0.25, remaining))
            for sock in readable:
                try:
                    data, addr = sock.recvfrom(8192)
                except OSError:
                    continue
                item = parse_sadp_response(data, source_ip=addr[0])
                if item:
                    key = item["mac"] or item["host"]
                    found[key] = item
    finally:
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass
    return list(found.values())


def _discover_arp(target_mac: str = "") -> List[Dict[str, Any]]:
    """Fallback: inspect local ARP table for known Hikvision OUI or target MAC."""
    norm_target = normalize_mac(target_mac) if target_mac else ""
    try:
        out = subprocess.check_output(
            ["/usr/sbin/arp", "-an"], text=True, stderr=subprocess.DEVNULL, timeout=2.5
        )
    except Exception:
        try:
            out = subprocess.check_output(
                ["arp", "-an"], text=True, stderr=subprocess.DEVNULL, timeout=2.5
            )
        except Exception:
            return []

    results: List[Dict[str, Any]] = []
    seen = set()
    for line in out.splitlines():
        m = _ARP_LINE_RE.search(line)
        if not m:
            continue
        ip_str = m.group(1)
        # macOS arp omits leading zeros like aa:bb:cc:1:2:3
        parts = m.group(2).split(":")
        if len(parts) != 6:
            continue
        mac = ":".join(p.zfill(2).lower() for p in parts)
        if mac == "ff:ff:ff:ff:ff:ff":
            continue
        is_target = bool(norm_target and mac == norm_target)
        is_hik = any(mac.startswith(prefix) for prefix in HIKVISION_OUI_PREFIXES)
        if not is_target and not is_hik:
            continue
        if mac in seen:
            continue
        seen.add(mac)
        results.append(
            {
                "host": ip_str,
                "http_port": 80,
                "mac": mac,
                "model": "Hikvision (ARP)",
                "firmware": "",
                "serial": "",
                "dhcp": True,
                "source": "arp",
            }
        )
    return results


def discover_cameras(
    timeout: float = 2.0, target_mac: str = ""
) -> List[Dict[str, Any]]:
    """Discover Hikvision cameras on LAN via SADP multicast and ARP fallback in parallel."""
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="discover") as pool:
        f_sadp = pool.submit(_discover_sadp, timeout)
        f_arp = pool.submit(_discover_arp, target_mac)
        sadp_items = f_sadp.result()
        arp_items = f_arp.result()

    merged: Dict[str, Dict[str, Any]] = {}
    for item in sadp_items:
        key = item["mac"] or item["host"]
        merged[key] = item
    for item in arp_items:
        key = item["mac"] or item["host"]
        if key not in merged:
            merged[key] = item

    norm_target = normalize_mac(target_mac) if target_mac else ""
    devices = list(merged.values())
    devices.sort(
        key=lambda d: (
            0 if (norm_target and d.get("mac") == norm_target) else 1,
            0 if d.get("source") == "sadp" else 1,
            d.get("host", ""),
        )
    )
    return devices
