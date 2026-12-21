"""XML parsing/patching, input validation, and credential redaction helpers."""

from __future__ import annotations

import math
import re
from typing import Any, Collection, List, Optional, Tuple
import urllib.parse
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

NS = {"h": "http://www.hikvision.com/ver20/XMLSchema"}


def redact(text: str, secret: str) -> str:
    if not text or not secret:
        return text
    encoded = urllib.parse.quote(secret, safe="")
    return text.replace(secret, "***").replace(encoded, "***")


def parse_xml(raw: bytes) -> Tuple[str, ET.Element]:
    text = raw.decode("utf-8", errors="replace")
    return text, ET.fromstring(text)


def local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def xml_tag_text(elem: ET.Element, path: str, default: str = "") -> str:
    val = elem.findtext(path, default=default, namespaces=NS)
    if val is None:
        return default
    return val.strip()


def xml_tag_int(elem: ET.Element, path: str, default: int = 0) -> int:
    raw = xml_tag_text(elem, path, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def set_xml_tag_text(
    text: str, tag: str, value: str, after_marker: Optional[str] = None
) -> str:
    start_idx = 0
    if after_marker:
        pos = text.find(after_marker)
        if pos >= 0:
            start_idx = pos
    pattern = re.compile(
        rf"(<{re.escape(tag)}(?:\s[^>]*)?>)(.*?)(</{re.escape(tag)}>)", re.DOTALL
    )
    head = text[:start_idx]
    tail = text[start_idx:]
    escaped_val = xml_escape(str(value))
    new_tail, count = pattern.subn(
        lambda m: f"{m.group(1)}{escaped_val}{m.group(3)}", tail, count=1
    )
    if count == 0:
        raise ValueError(f"Camera XML missing tag <{tag}>")
    return head + new_tail


def parse_bool_caps_xml(root: ET.Element) -> Tuple[List[str], List[str]]:
    supported: List[str] = []
    unsupported: List[str] = []
    seen = set()
    for el in root.iter():
        val = (el.text or "").strip()
        if val not in ("true", "false"):
            continue
        name = local_tag(el.tag)
        if name in seen:
            continue
        seen.add(name)
        if val == "true":
            supported.append(name)
        else:
            unsupported.append(name)
    supported.sort()
    unsupported.sort()
    return supported, unsupported


def safe_int(val: Any, lo: int, hi: int, name: str) -> int:
    try:
        fval = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid integer for {name}") from exc
    if not math.isfinite(fval):
        raise ValueError(f"Invalid integer for {name}")
    num = int(round(fval))
    return max(lo, min(hi, num))


def safe_bool_str(val: Any) -> str:
    return "true" if bool(val) else "false"


def safe_enum(val: Any, allowed: Collection[str], name: str) -> str:
    text = str(val)
    if text not in allowed:
        opts = " / ".join(allowed)
        raise ValueError(f"{name} 仅支持 {opts}")
    return text
