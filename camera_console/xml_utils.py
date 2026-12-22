"""XML parsing/patching, input validation, and credential redaction helpers."""

from __future__ import annotations

import functools
import math
import re
from typing import Any, Collection, Dict, List, Optional, Tuple
import urllib.parse
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

HIK_NS = "http://www.hikvision.com/ver20/XMLSchema"
NS = {"h": HIK_NS}
ET.register_namespace("", HIK_NS)
_NON_HEX_RE = re.compile(r"[^0-9a-f]")
_XMLNS_ATTR_RE = re.compile(r'\s+xmlns="[^"]*"')


@functools.lru_cache(maxsize=128)
def _tag_replace_pattern(tag: str) -> re.Pattern[str]:
    escaped = re.escape(tag)
    return re.compile(rf"(<{escaped}(?:\s[^>]*)?>)(.*?)(</{escaped}>)", re.DOTALL)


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
    pattern = _tag_replace_pattern(tag)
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


def _find_child(elem: ET.Element, name: str) -> Optional[ET.Element]:
    for child in elem:
        if local_tag(child.tag) == name:
            return child
    return None


def parse_stream_capabilities_xml(root: ET.Element) -> Dict[str, Any]:
    """Parse /ISAPI/Streaming/channels/{id}/capabilities into structured video options."""
    video = root.find("h:Video", namespaces=NS)
    if video is None:
        return {
            "resolutions": [],
            "codecs": [],
            "fps_options": [],
            "bitrate_min": 32,
            "bitrate_max": 16384,
            "quality_control_types": ["CBR", "VBR"],
            "h264_profiles": ["Baseline", "Main", "High"],
        }

    def split_opt(tag: str) -> List[str]:
        el = video.find(f"h:{tag}", namespaces=NS)
        if el is None:
            return []
        raw = (el.attrib.get("opt") or "").strip()
        if raw:
            return [p.strip() for p in raw.split(",") if p.strip()]
        txt = (el.text or "").strip()
        return [txt] if txt else []

    widths = split_opt("videoResolutionWidth")
    heights = split_opt("videoResolutionHeight")
    res_pairs: List[Tuple[int, int]] = []
    seen_res = set()
    for w_str, h_str in zip(widths, heights):
        if w_str.isdigit() and h_str.isdigit():
            pair = (int(w_str), int(h_str))
            if pair not in seen_res:
                seen_res.add(pair)
                res_pairs.append(pair)
    res_pairs.sort(key=lambda p: (p[0] * p[1], p[0], p[1]), reverse=True)
    resolutions = [
        {"width": w, "height": h, "label": f"{h}P ({w}×{h})"} for w, h in res_pairs
    ]

    codecs = [c for c in split_opt("videoCodecType") if c in ("H.264", "H.265", "MJPEG")]
    if not codecs:
        codecs = ["H.264"]

    raw_fps = split_opt("maxFrameRate")
    fps_set = set()
    for item in raw_fps:
        if item.isdigit():
            val = int(item)
            if val >= 100:
                fps_set.add(round(val / 100.0, 2))
    fps_options = sorted(fps_set, reverse=True)

    cbr_el = video.find("h:constantBitRate", namespaces=NS)
    vbr_el = video.find("h:vbrUpperCap", namespaces=NS)
    br_el = cbr_el if cbr_el is not None else vbr_el
    bitrate_min, bitrate_max = 32, 16384
    if br_el is not None:
        try:
            bitrate_min = max(32, int(br_el.attrib.get("min", "32")))
            bitrate_max = max(bitrate_min, int(br_el.attrib.get("max", "16384")))
        except ValueError:
            pass

    qct = split_opt("videoQualityControlType") or ["CBR", "VBR"]
    h264_profiles = split_opt("H264Profile") or ["Baseline", "Main", "High"]

    return {
        "resolutions": resolutions,
        "codecs": codecs,
        "fps_options": fps_options,
        "bitrate_min": bitrate_min,
        "bitrate_max": bitrate_max,
        "quality_control_types": qct,
        "h264_profiles": h264_profiles,
    }


def _set_or_insert_video_tag(text: str, tag: str, value: str, anchor_tag: str) -> str:
    try:
        return set_xml_tag_text(text, tag, value, after_marker="<Video")
    except ValueError:
        pattern = re.compile(
            rf"(</{re.escape(anchor_tag)}>)", re.DOTALL
        )
        escaped = xml_escape(str(value))
        new_text, count = pattern.subn(
            rf"\1\n<{tag}>{escaped}</{tag}>", text, count=1
        )
        if count > 0:
            return new_text
        return text


def patch_stream_video_xml(xml_text: str, updates: Dict[str, Any]) -> str:
    """Patch <Video> fields in a Hikvision StreamingChannel XML document."""
    txt = xml_text
    if "codec" in updates:
        txt = set_xml_tag_text(txt, "videoCodecType", str(updates["codec"]), after_marker="<Video")
    if "width" in updates:
        txt = set_xml_tag_text(txt, "videoResolutionWidth", str(updates["width"]), after_marker="<Video")
    if "height" in updates:
        txt = set_xml_tag_text(txt, "videoResolutionHeight", str(updates["height"]), after_marker="<Video")
    if "quality_control" in updates:
        txt = set_xml_tag_text(
            txt, "videoQualityControlType", str(updates["quality_control"]), after_marker="<Video"
        )
    if "bitrate_kbps" in updates:
        br_str = str(updates["bitrate_kbps"])
        qct = str(updates.get("quality_control", "")).upper()
        if qct == "VBR":
            txt = _set_or_insert_video_tag(txt, "vbrUpperCap", br_str, "videoQualityControlType")
            try:
                txt = set_xml_tag_text(txt, "constantBitRate", br_str, after_marker="<Video")
            except ValueError:
                pass
        else:
            txt = _set_or_insert_video_tag(txt, "constantBitRate", br_str, "videoQualityControlType")
            try:
                txt = set_xml_tag_text(txt, "vbrUpperCap", br_str, after_marker="<Video")
            except ValueError:
                pass
    if "max_frame_rate_raw" in updates:
        txt = set_xml_tag_text(
            txt, "maxFrameRate", str(updates["max_frame_rate_raw"]), after_marker="<Video"
        )
    if "h264_profile" in updates:
        try:
            txt = set_xml_tag_text(
                txt, "H264Profile", str(updates["h264_profile"]), after_marker="<Video"
            )
        except ValueError:
            pass
    if "gov_length" in updates:
        try:
            txt = set_xml_tag_text(
                txt, "GovLength", str(updates["gov_length"]), after_marker="<Video"
            )
        except ValueError:
            pass
    return txt


def _find_children(elem: ET.Element, name: str) -> List[ET.Element]:
    return [child for child in elem if local_tag(child.tag) == name]


def _child_text(elem: ET.Element, name: str, default: str = "") -> str:
    child = _find_child(elem, name)
    if child is None or child.text is None:
        return default
    return child.text.strip()


def _child_int(elem: ET.Element, name: str, default: int = 0) -> int:
    raw = _child_text(elem, name, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _ns_prefix(tag: str) -> str:
    if tag.startswith("{") and "}" in tag:
        return tag.split("}", 1)[0] + "}"
    return ""


def _serialize_xml_like(orig_text: str, root: ET.Element) -> str:
    has_decl = orig_text.lstrip().startswith("<?xml")
    body = ET.tostring(root, encoding="unicode")
    # If original root had no xmlns, strip any accidental xmlns declaration
    if 'xmlns="' not in orig_text[:300]:
        body = _XMLNS_ATTR_RE.sub("", body)
    if has_decl:
        return '<?xml version="1.0" encoding="UTF-8"?>\n' + body
    return body


def decode_motion_grid(
    grid_hex: str, rows: int = 18, cols: int = 22
) -> List[List[int]]:
    """Decode Hikvision hex gridMap into a rows x cols matrix of 0/1 ints."""
    hex_per_row = (cols + 3) // 4
    row_bits = hex_per_row * 4
    cleaned = _NON_HEX_RE.sub("", (grid_hex or "").strip().lower())
    matrix: List[List[int]] = []
    for r in range(rows):
        start = r * hex_per_row
        seg = cleaned[start : start + hex_per_row]
        if len(seg) < hex_per_row:
            seg = seg.ljust(hex_per_row, "0")
        val = int(seg, 16) if seg else 0
        row = [1 if (val & (1 << (row_bits - 1 - c))) else 0 for c in range(cols)]
        matrix.append(row)
    return matrix


def encode_motion_grid(
    matrix: List[List[int]], rows: int = 18, cols: int = 22
) -> str:
    """Encode a rows x cols matrix of 0/1 ints into Hikvision hex gridMap."""
    hex_per_row = (cols + 3) // 4
    row_bits = hex_per_row * 4
    out: List[str] = []
    for r in range(rows):
        src_row = matrix[r] if r < len(matrix) else []
        val = 0
        for c in range(cols):
            if c < len(src_row) and src_row[c]:
                val |= 1 << (row_bits - 1 - c)
        out.append(f"{val:0{hex_per_row}x}")
    return "".join(out)


def motion_rect_to_grid(
    x1: int, y1: int, x2: int, y2: int, rows: int = 18, cols: int = 22
) -> List[List[int]]:
    """Convert normalized 0..1000 rectangle (top-left origin) into motion grid matrix."""
    lo_x = max(0, min(1000, min(int(x1), int(x2))))
    hi_x = max(0, min(1000, max(int(x1), int(x2))))
    lo_y = max(0, min(1000, min(int(y1), int(y2))))
    hi_y = max(0, min(1000, max(int(y1), int(y2))))
    matrix: List[List[int]] = []
    for r in range(rows):
        cy = (r + 0.5) * 1000.0 / rows
        row: List[int] = []
        for c in range(cols):
            cx = (c + 0.5) * 1000.0 / cols
            row.append(1 if (lo_x <= cx <= hi_x and lo_y <= cy <= hi_y) else 0)
        matrix.append(row)
    return matrix


def parse_line_detection_xml(root: ET.Element) -> Dict[str, Any]:
    norm = _find_child(root, "normalizedScreenSize")
    width = _child_int(norm, "normalizedScreenWidth", 1000) if norm is not None else 1000
    height = _child_int(norm, "normalizedScreenHeight", 1000) if norm is not None else 1000
    if width <= 0:
        width = 1000
    if height <= 0:
        height = 1000

    items: List[Dict[str, Any]] = []
    item_list = _find_child(root, "LineItemList")
    if item_list is not None:
        for item in _find_children(item_list, "LineItem"):
            pts: List[Dict[str, int]] = []
            coord_list = _find_child(item, "CoordinatesList")
            if coord_list is not None:
                for coord in _find_children(coord_list, "Coordinates"):
                    px = _child_int(coord, "positionX", 0)
                    py_hik = _child_int(coord, "positionY", 0)
                    pts.append(
                        {
                            "x": max(0, min(width, px)),
                            "y": max(0, min(height, height - py_hik)),
                        }
                    )
            configured = len(pts) >= 2 and (
                pts[0]["x"] != pts[1]["x"] or pts[0]["y"] != pts[1]["y"]
            )
            items.append(
                {
                    "id": _child_int(item, "id", 0),
                    "enabled": _child_text(item, "enabled", "false") == "true",
                    "sensitivity": _child_int(item, "sensitivityLevel", 50),
                    "direction": _child_text(item, "directionSensitivity", "any"),
                    "points": pts[:2],
                    "configured": configured,
                }
            )
    return {
        "enabled": _child_text(root, "enabled", "false") == "true",
        "width": width,
        "height": height,
        "items": items,
    }


def patch_line_detection_xml(xml_text: str, payload: Dict[str, Any]) -> str:
    root = ET.fromstring(xml_text)
    norm = _find_child(root, "normalizedScreenSize")
    width = _child_int(norm, "normalizedScreenWidth", 1000) if norm is not None else 1000
    height = _child_int(norm, "normalizedScreenHeight", 1000) if norm is not None else 1000
    if width <= 0:
        width = 1000
    if height <= 0:
        height = 1000

    if "enabled" in payload:
        en_el = _find_child(root, "enabled")
        if en_el is None:
            raise ValueError("LineDetection XML missing <enabled>")
        en_el.text = safe_bool_str(payload["enabled"])

    if "item_id" in payload and payload["item_id"] is not None:
        target_id = safe_int(payload["item_id"], 1, 4, "item_id")
        item_list = _find_child(root, "LineItemList")
        if item_list is None:
            raise ValueError("LineDetection XML missing <LineItemList>")
        target_item: Optional[ET.Element] = None
        for item in _find_children(item_list, "LineItem"):
            if _child_int(item, "id", 0) == target_id:
                target_item = item
                break
        if target_item is None:
            raise ValueError(f"LineDetection XML missing LineItem #{target_id}")

        if "item_enabled" in payload:
            en_el = _find_child(target_item, "enabled")
            if en_el is not None:
                en_el.text = safe_bool_str(payload["item_enabled"])
        if "sensitivity" in payload:
            sens = str(safe_int(payload["sensitivity"], 1, 100, "sensitivity"))
            s_el = _find_child(target_item, "sensitivityLevel")
            if s_el is not None:
                s_el.text = sens
        if "direction" in payload:
            direction = safe_enum(
                payload["direction"], ("any", "left-right", "right-left"), "direction"
            )
            d_el = _find_child(target_item, "directionSensitivity")
            if d_el is not None:
                d_el.text = direction
        if "points" in payload:
            raw_pts = payload["points"]
            if raw_pts == []:
                raw_pts = [{"x": 0, "y": 0}, {"x": 0, "y": 0}]
            if not isinstance(raw_pts, list) or len(raw_pts) != 2:
                raise ValueError("越界线需要 2 个端点坐标")
            prefix = _ns_prefix(target_item.tag)
            coord_list = _find_child(target_item, "CoordinatesList")
            if coord_list is None:
                coord_list = ET.SubElement(target_item, f"{prefix}CoordinatesList")
            else:
                coord_list.clear()
            for idx, pt in enumerate(raw_pts):
                if not isinstance(pt, dict):
                    raise ValueError(f"端点 {idx + 1} 格式无效")
                px = safe_int(pt.get("x", 0), 0, width, "x")
                py_screen = safe_int(pt.get("y", 0), 0, height, "y")
                py_hik = max(0, min(height, height - py_screen))
                coord = ET.SubElement(coord_list, f"{prefix}Coordinates")
                el_x = ET.SubElement(coord, f"{prefix}positionX")
                el_x.text = str(px)
                el_y = ET.SubElement(coord, f"{prefix}positionY")
                el_y.text = str(py_hik)

    return _serialize_xml_like(xml_text, root)


def parse_field_detection_xml(root: ET.Element) -> Dict[str, Any]:
    norm = _find_child(root, "normalizedScreenSize")
    width = _child_int(norm, "normalizedScreenWidth", 1000) if norm is not None else 1000
    height = _child_int(norm, "normalizedScreenHeight", 1000) if norm is not None else 1000
    if width <= 0:
        width = 1000
    if height <= 0:
        height = 1000

    regions: List[Dict[str, Any]] = []
    reg_list = _find_child(root, "FieldDetectionRegionList")
    if reg_list is not None:
        for reg in _find_children(reg_list, "FieldDetectionRegion"):
            pts: List[Dict[str, int]] = []
            coord_list = _find_child(reg, "RegionCoordinatesList")
            if coord_list is not None:
                for coord in _find_children(coord_list, "RegionCoordinates"):
                    px = _child_int(coord, "positionX", 0)
                    py_hik = _child_int(coord, "positionY", 0)
                    pts.append(
                        {
                            "x": max(0, min(width, px)),
                            "y": max(0, min(height, height - py_hik)),
                        }
                    )
            regions.append(
                {
                    "id": _child_int(reg, "id", 0),
                    "enabled": _child_text(reg, "enabled", "false") == "true",
                    "sensitivity": _child_int(reg, "sensitivityLevel", 50),
                    "time_threshold": _child_int(reg, "timeThreshold", 5),
                    "points": pts,
                    "configured": len(pts) >= 3,
                }
            )
    return {
        "enabled": _child_text(root, "enabled", "false") == "true",
        "width": width,
        "height": height,
        "regions": regions,
    }


def patch_field_detection_xml(xml_text: str, payload: Dict[str, Any]) -> str:
    root = ET.fromstring(xml_text)
    norm = _find_child(root, "normalizedScreenSize")
    width = _child_int(norm, "normalizedScreenWidth", 1000) if norm is not None else 1000
    height = _child_int(norm, "normalizedScreenHeight", 1000) if norm is not None else 1000
    if width <= 0:
        width = 1000
    if height <= 0:
        height = 1000

    if "enabled" in payload:
        en_el = _find_child(root, "enabled")
        if en_el is None:
            raise ValueError("FieldDetection XML missing <enabled>")
        en_el.text = safe_bool_str(payload["enabled"])

    if "region_id" in payload and payload["region_id"] is not None:
        target_id = safe_int(payload["region_id"], 1, 4, "region_id")
        reg_list = _find_child(root, "FieldDetectionRegionList")
        if reg_list is None:
            raise ValueError("FieldDetection XML missing <FieldDetectionRegionList>")
        target_reg: Optional[ET.Element] = None
        for reg in _find_children(reg_list, "FieldDetectionRegion"):
            if _child_int(reg, "id", 0) == target_id:
                target_reg = reg
                break
        if target_reg is None:
            raise ValueError(f"FieldDetection XML missing FieldDetectionRegion #{target_id}")

        if "region_enabled" in payload:
            en_el = _find_child(target_reg, "enabled")
            if en_el is not None:
                en_el.text = safe_bool_str(payload["region_enabled"])
        if "sensitivity" in payload:
            sens = str(safe_int(payload["sensitivity"], 1, 100, "sensitivity"))
            s_el = _find_child(target_reg, "sensitivityLevel")
            if s_el is not None:
                s_el.text = sens
        if "time_threshold" in payload:
            tt = str(safe_int(payload["time_threshold"], 1, 10, "time_threshold"))
            t_el = _find_child(target_reg, "timeThreshold")
            if t_el is not None:
                t_el.text = tt
        if "points" in payload:
            raw_pts = payload["points"]
            prefix = _ns_prefix(target_reg.tag)
            coord_list = _find_child(target_reg, "RegionCoordinatesList")
            if coord_list is None:
                coord_list = ET.SubElement(target_reg, f"{prefix}RegionCoordinatesList")
            else:
                coord_list.clear()
            if raw_pts == []:
                pass
            elif isinstance(raw_pts, list) and len(raw_pts) == 4:
                for idx, pt in enumerate(raw_pts):
                    if not isinstance(pt, dict):
                        raise ValueError(f"顶点 {idx + 1} 格式无效")
                    px = safe_int(pt.get("x", 0), 0, width, "x")
                    py_screen = safe_int(pt.get("y", 0), 0, height, "y")
                    py_hik = max(0, min(height, height - py_screen))
                    coord = ET.SubElement(coord_list, f"{prefix}RegionCoordinates")
                    el_x = ET.SubElement(coord, f"{prefix}positionX")
                    el_x.text = str(px)
                    el_y = ET.SubElement(coord, f"{prefix}positionY")
                    el_y.text = str(py_hik)
            else:
                raise ValueError("入侵区域需要 4 个顶点坐标或空数组清除")

    return _serialize_xml_like(xml_text, root)


def parse_motion_detection_xml(root: ET.Element) -> Dict[str, Any]:
    grid_el = _find_child(root, "Grid")
    rows = _child_int(grid_el, "rowGranularity", 18) if grid_el is not None else 18
    cols = _child_int(grid_el, "columnGranularity", 22) if grid_el is not None else 22
    if rows <= 0:
        rows = 18
    if cols <= 0:
        cols = 22

    layout_outer = _find_child(root, "MotionDetectionLayout")
    sensitivity = _child_int(layout_outer, "sensitivityLevel", 0) if layout_outer is not None else 0
    layout_inner = _find_child(layout_outer, "layout") if layout_outer is not None else None
    grid_hex = _child_text(layout_inner, "gridMap", "") if layout_inner is not None else ""
    cells = decode_motion_grid(grid_hex, rows=rows, cols=cols)
    active_cells = sum(sum(r) for r in cells)
    return {
        "enabled": _child_text(root, "enabled", "false") == "true",
        "sensitivity": sensitivity,
        "rows": rows,
        "cols": cols,
        "grid_map": grid_hex,
        "cells": cells,
        "active_cells": active_cells,
    }


def patch_motion_detection_xml(xml_text: str, payload: Dict[str, Any]) -> str:
    root = ET.fromstring(xml_text)
    grid_el = _find_child(root, "Grid")
    rows = _child_int(grid_el, "rowGranularity", 18) if grid_el is not None else 18
    cols = _child_int(grid_el, "columnGranularity", 22) if grid_el is not None else 22
    if rows <= 0:
        rows = 18
    if cols <= 0:
        cols = 22

    if "enabled" in payload:
        en_el = _find_child(root, "enabled")
        if en_el is None:
            raise ValueError("MotionDetection XML missing <enabled>")
        en_el.text = safe_bool_str(payload["enabled"])

    layout_outer = _find_child(root, "MotionDetectionLayout")
    if "sensitivity" in payload and layout_outer is not None:
        s_el = _find_child(layout_outer, "sensitivityLevel")
        if s_el is not None:
            s_el.text = str(safe_int(payload["sensitivity"], 0, 100, "sensitivity"))

    new_hex: Optional[str] = None
    if "grid_map" in payload and payload["grid_map"] is not None:
        raw_hex = str(payload["grid_map"]).strip().lower()
        expected_len = rows * ((cols + 3) // 4)
        if not re.fullmatch(r"[0-9a-f]+", raw_hex) or len(raw_hex) != expected_len:
            raise ValueError(f"grid_map 必须是 {expected_len} 位十六进制字符串")
        new_hex = raw_hex
    elif "cells" in payload and payload["cells"] is not None:
        raw_cells = payload["cells"]
        if not isinstance(raw_cells, list):
            raise ValueError("cells 必须是二维数组")
        new_hex = encode_motion_grid(raw_cells, rows=rows, cols=cols)
    elif "rect" in payload and isinstance(payload["rect"], dict):
        rect = payload["rect"]
        matrix = motion_rect_to_grid(
            safe_int(rect.get("x1", 0), 0, 1000, "x1"),
            safe_int(rect.get("y1", 0), 0, 1000, "y1"),
            safe_int(rect.get("x2", 1000), 0, 1000, "x2"),
            safe_int(rect.get("y2", 1000), 0, 1000, "y2"),
            rows=rows,
            cols=cols,
        )
        new_hex = encode_motion_grid(matrix, rows=rows, cols=cols)

    if new_hex is not None:
        if layout_outer is None:
            raise ValueError("MotionDetection XML missing <MotionDetectionLayout>")
        layout_inner = _find_child(layout_outer, "layout")
        if layout_inner is None:
            raise ValueError("MotionDetection XML missing <layout>")
        gm_el = _find_child(layout_inner, "gridMap")
        if gm_el is None:
            raise ValueError("MotionDetection XML missing <gridMap>")
        gm_el.text = new_hex

    return _serialize_xml_like(xml_text, root)
