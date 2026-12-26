#!/usr/bin/env python3
"""DIYLC Control MCP server.

Stdlib-only Model Context Protocol server (stdio, newline-delimited JSON-RPC 2.0)
that edits DIY Layout Creator project files directly and renders previews with
DIYLC's built-in headless `--export` mode.

Coordinates in the tool API are inches (DIYLC's internal unit) and default to
0.1 in perfboard grid snapping. No screen scraping or mouse automation is used.
"""

import copy
import json
import math
import os
import re
import shutil
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "diylc-control", "version": "0.2.1"}

DIYLC_ENV_VARS = ("DIYLC_BIN", "DIYLC_APPIMAGE")
PIN_COUNTS = list(range(4, 51, 2))

TYPE_ALIASES = {
    "R": "resistor",
    "resistor": "resistor",
    "diylc.passive.resistor": "resistor",
    "C": "ceramic_cap",
    "cap": "ceramic_cap",
    "capacitor": "ceramic_cap",
    "ceramic": "ceramic_cap",
    "ceramic_cap": "ceramic_cap",
    "radialceramicdiskcapacitor": "ceramic_cap",
    "diylc.passive.radialceramicdiskcapacitor": "ceramic_cap",
    "electrolytic": "electrolytic_cap",
    "ecap": "electrolytic_cap",
    "electrolytic_cap": "electrolytic_cap",
    "radialelectrolytic": "electrolytic_cap",
    "diylc.passive.radialelectrolytic": "electrolytic_cap",
    "LED": "led",
    "led": "led",
    "ledsymbol": "led",
    "diylc.semiconductors.ledsymbol": "led",
    "diode": "diode",
    "1n4148": "diode",
    "diodesymbol": "diode",
    "diylc.semiconductors.diodesymbol": "diode",
    "Q": "to92",
    "to92": "to92",
    "transistor": "to92",
    "transistorto92": "to92",
    "diylc.semiconductors.transistorto92": "to92",
    "ic": "dil_ic",
    "dip": "dil_ic",
    "dil": "dil_ic",
    "dil_ic": "dil_ic",
    "dil__ic": "dil_ic",
    "dip_ic": "dil_ic",
    "diylc.semiconductors.dil__ic": "dil_ic",
    "header": "pin_header",
    "pin_header": "pin_header",
    "pinheader": "pin_header",
    "diylc.electromechanical.pinheader": "pin_header",
    "switch": "tactile_switch",
    "button": "tactile_switch",
    "tactile": "tactile_switch",
    "tactile_switch": "tactile_switch",
    "tactilemicroswitch": "tactile_switch",
    "diylc.electromechanical.tactilemicroswitch": "tactile_switch",
    "text": "label",
    "label": "label",
    "pcb_text": "label",
    "diylc.misc.label": "label",
}

CATALOG = {
    "resistor": {
        "class": "diylc.passive.Resistor",
        "args": "x, y, rotation=0, span=0.4, value/name",
        "notes": "Two-pin axial resistor. rotation 0=horizontal right, 90=down, 180=left, 270=up. Anchor is first lead; x,y and span snap to grid.",
    },
    "ceramic_cap": {
        "class": "diylc.passive.RadialCeramicDiskCapacitor",
        "args": "x, y, rotation=0, span=0.1, value/name",
        "notes": "Radial ceramic disk capacitor, 0.1 in pin spacing.",
    },
    "electrolytic_cap": {
        "class": "diylc.passive.RadialElectrolytic",
        "args": "x, y, rotation=0, span=0.1, value/name, voltage=_63V",
        "notes": "Polarized radial electrolytic; pin 1 is the positive lead at anchor.",
    },
    "led": {
        "class": "diylc.semiconductors.LEDSymbol",
        "args": "x, y, rotation=0, span=0.2, value/name",
        "notes": "Two-pin LED symbol. Anchor is anode-side first point.",
    },
    "diode": {
        "class": "diylc.semiconductors.DiodeSymbol",
        "args": "x, y, rotation=0, span=0.2, value/name",
        "notes": "Two-pin diode symbol.",
    },
    "to92": {
        "class": "diylc.semiconductors.TransistorTO92",
        "args": "x, y, rotation=0, pin_spacing=0.1, value/name",
        "notes": "TO-92 transistor. Anchor is pin 1. orientation DEFAULT pins run down, _90 left, _180 up, _270 right.",
    },
    "dil_ic": {
        "class": "diylc.semiconductors.DIL__IC",
        "args": "x, y, pin_count=8, rotation=0, row_spacing=0.3, pin_spacing=0.1, value, pin_names",
        "notes": "DIP IC. Anchor is pin 1 at the notch. DEFAULT: row 1 runs down, row 2 sits to the right. pin_count must be even, 4..50.",
    },
    "pin_header": {
        "class": "diylc.electromechanical.PinHeader",
        "args": "x, y, pins_x=4, pins_y=1, rotation=0, spacing=0.1",
        "notes": "Header. Anchor is pin 1. With DEFAULT, pins_x runs right, pins_y runs down; rotation rotates around pin 1.",
    },
    "tactile_switch": {
        "class": "diylc.electromechanical.TactileMicroSwitch",
        "args": "x, y (rotation 0 only)",
        "notes": "4-pin 6mm tactile switch, fixed footprint.",
    },
    "label": {
        "class": "diylc.misc.Label",
        "args": "x, y, text, font_size=14, rotation=0, font_name=Dialog.plain",
        "notes": "Normal non-mirrored text annotation on top silkscreen.",
    },
}


class ToolError(Exception):
    pass


# ------------------------------------------------------------------ helpers


def _fmt(value):
    text = ("%.4f" % float(value)).rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _num(value, label="value"):
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ToolError("%s must be a number, got %r" % (label, value))


def _int(value, label="value"):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ToolError("%s must be an integer, got %r" % (label, value))


def _snap(value, grid):
    if not grid:
        return value
    return round(round(value / grid) * grid, 6)


def _grid(root):
    el = root.find("gridSpacing")
    if el is None:
        return 0.1
    val = _num(el.get("value", 0.1))
    unit = el.get("unit", "in")
    return val / 25.4 if unit == "mm" else val


def _is_executable(path):
    if not path or not os.path.isfile(path):
        return False
    if sys.platform.startswith("win"):
        return True
    return os.access(path, os.X_OK)


def _diylyc_candidates():
    home = Path.home()
    cands = []
    for name in ("diy_layout_creator", "diy_layout_creator.AppImage", "DIYLC", "diylc",
                 "diy_layout_creator.exe", "DIYLayoutCreator.exe"):
        found = shutil.which(name)
        if found:
            cands.append(found)
    if sys.platform == "darwin":
        cands += [
            "/Applications/DIY Layout Creator.app/Contents/MacOS/DIY Layout Creator",
            "/Applications/DIY Layout Creator.app/Contents/MacOS/DIYLayoutCreator",
            "/Applications/DIYLayoutCreator.app/Contents/MacOS/DIYLayoutCreator",
        ]
    else:
        cands += [
            str(home / "AppImages" / "diy_layout_creator.appimage"),
            str(home / "Applications" / "diy_layout_creator.appimage"),
            str(home / ".local" / "bin" / "diy_layout_creator"),
            "/usr/local/bin/diy_layout_creator",
            "/usr/bin/diy_layout_creator",
        ]
    return cands


def _diylyc_bin():
    for env_name in DIYLC_ENV_VARS:
        value = os.environ.get(env_name)
        if value:
            path = os.path.abspath(os.path.expanduser(value))
            if not _is_executable(path):
                raise ToolError("%s does not point to an executable DIYLC file: %s" % (env_name, path))
            return path
    for cand in _diylyc_candidates():
        if _is_executable(cand):
            return os.path.abspath(cand)
    raise ToolError(
        "DIYLC executable not found. Set DIYLC_BIN to the DIY Layout Creator executable "
        "(AppImage, GUI binary, or launcher script). Also searched PATH for "
        "diy_layout_creator/DIYLC and common AppImage locations."
    )


def _resolve_path(args, must_exist=True):
    path = args.get("path") or STATE.get("project")
    if not path:
        default = os.environ.get("DIYLC_PROJECT") or os.path.join(
            os.environ.get("ZCODE_PROJECT_DIR") or os.getcwd(), "layout.diy"
        )
        path = default
    path = os.path.abspath(os.path.expanduser(str(path)))
    if must_exist and not os.path.exists(path):
        raise ToolError("project not found: %s (call diylc_create_project first)" % path)
    STATE["project"] = path
    return path


def _parse_project(path):
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise ToolError("invalid DIYLC XML in %s: %s" % (path, exc))
    comps = root.find("components")
    if comps is None:
        comps = ET.SubElement(root, "components")
    return root, comps


def _file_major(root):
    fv = root.find("fileVersion")
    if fv is None:
        return 5
    try:
        return int(fv.findtext("major", "5"))
    except ValueError:
        return 5


def _save_project(path, root):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if os.path.exists(path):
        shutil.copy2(path, path + ".bak")
    ET.indent(root, space="  ")
    text = '<?xml version="1.0" encoding="UTF-8" ?>\n' + ET.tostring(root, encoding="unicode") + "\n"
    tmp = path + ".tmp"
    Path(tmp).write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _short_type(comp):
    return comp.tag.split(".")[-1]


def _geom_points(comp):
    for tag in ("controlPoints", "points", "controlPoints2"):
        holder = comp.find(tag)
        if holder is not None:
            pts = holder.findall("point")
            if pts:
                return pts
    pt = comp.find("point")
    if pt is not None and pt.get("x") is not None:
        return [pt]
    fp = comp.find("firstPoint")
    if fp is not None:
        return [fp]
    return []


def _point_els(comp):
    return [
        el
        for el in comp.iter()
        if el.tag in ("point", "firstPoint", "secondPoint") and el.get("x") is not None and el.get("y") is not None
    ]


def _pt_tuple(el):
    return (float(el.get("x", 0)), float(el.get("y", 0)))


def _anchor(comp):
    pts = _geom_points(comp)
    return _pt_tuple(pts[0]) if pts else (0.0, 0.0)


def _bbox(comp):
    pts = [_pt_tuple(p) for p in _geom_points(comp)]
    if not pts:
        return None
    return {
        "x_min": min(p[0] for p in pts),
        "y_min": min(p[1] for p in pts),
        "x_max": max(p[0] for p in pts),
        "y_max": max(p[1] for p in pts),
    }


def _pin_points(comp):
    holder = comp.find("points")
    if holder is not None:
        pts = holder.findall("point")
        if len(pts) >= 3:
            return pts[:2]  # third point is the midpoint, not a pin
        return pts
    return _geom_points(comp)


def _comp_value(comp):
    v = comp.find("value")
    if v is None:
        return ""
    if v.get("value") is not None:
        return v.get("value")
    return (v.text or "").strip()


def _alpha(comp, root, value=127):
    if _file_major(root) >= 6:
        ap = ET.SubElement(comp, "alphaPercent")
        ET.SubElement(ap, "value").text = str(value if value <= 100 else 100)
    else:
        ET.SubElement(comp, "alpha").text = str(value)


def _size(parent, tag, value, unit="in"):
    el = ET.SubElement(parent, tag)
    el.set("value", _fmt(value))
    el.set("unit", unit)
    return el


def _size_in(el):
    if el is None:
        return None
    value = _num(el.get("value", "0"), el.tag)
    return value / 25.4 if el.get("unit", "in") == "mm" else value


def _color(parent, tag, hex_value):
    el = ET.SubElement(parent, tag)
    el.set("hex", hex_value)
    return el


def _add_point(parent, x, y, tag="point"):
    el = ET.SubElement(parent, tag)
    el.set("x", _fmt(x))
    el.set("y", _fmt(y))
    return el


def _points_holder(comp, tag, points):
    holder = ET.SubElement(comp, tag)
    for x, y in points:
        _add_point(holder, x, y)
    return holder


def _rot_vec(dx, dy, deg):
    if deg == 0:
        return dx, dy
    if deg == 90:
        return -dy, dx
    if deg == 180:
        return -dx, -dy
    if deg == 270:
        return dy, -dx
    raise ToolError("rotation must be 0, 90, 180 or 270")


def _orientation(args):
    if args.get("orientation") is not None:
        text = str(args["orientation"]).strip().upper().replace("-", "_")
        mapping = {"0": "DEFAULT", "DEFAULT": "DEFAULT", "90": "_90", "_90": "_90",
                   "180": "_180", "_180": "_180", "270": "_270", "_270": "_270"}
        if text not in mapping:
            raise ToolError("orientation must be DEFAULT, _90, _180 or _270")
        return mapping[text]
    rot = _int(args.get("rotation", 0), "rotation") % 360
    if rot not in (0, 90, 180, 270):
        raise ToolError("rotation must be 0, 90, 180 or 270")
    return {0: "DEFAULT", 90: "_90", 180: "_180", 270: "_270"}[rot]


def _rotation(args):
    rot = _int(args.get("rotation", 0), "rotation") % 360
    if rot not in (0, 90, 180, 270):
        raise ToolError("rotation must be 0, 90, 180 or 270")
    return rot


def _xy(args, path, grid):
    x = args.get("x")
    y = args.get("y")
    if x is None or y is None:
        raise ToolError("x and y are required (inches)")
    x = _num(x, "x")
    y = _num(y, "y")
    if args.get("snap", True):
        x, y = _snap(x, grid), _snap(y, grid)
    return x, y


def _normalize_type(value):
    if not value:
        raise ToolError("type is required")
    key = str(value).strip().lower()
    if key in TYPE_ALIASES:
        return TYPE_ALIASES[key]
    raise ToolError("unsupported type %r; call diylc_component_catalog for supported types" % value)


def _next_name(comps, prefix):
    top = 0
    for c in comps:
        name = c.findtext("name") or ""
        m = re.fullmatch(re.escape(prefix) + r"(\d+)", name.strip())
        if m:
            top = max(top, int(m.group(1)))
    return "%s%d" % (prefix, top + 1)


def _find_component(comps, args):
    ident = args.get("id")
    name = args.get("name")
    if not ident and not name:
        raise ToolError("provide id or name")
    matches = []
    for c in comps:
        if ident and (c.findtext("id") or "").strip() == str(ident):
            matches = [c]
            break
        if name and (c.findtext("name") or "").strip() == str(name):
            matches.append(c)
    if not matches:
        raise ToolError("component not found (id=%r name=%r)" % (ident, name))
    if len(matches) > 1:
        ids = [(c.findtext("id") or "").strip() for c in matches]
        raise ToolError("name %r is ambiguous; pass id instead. Matching ids: %s" % (name, ", ".join(ids)))
    return matches[0]


def _window(root):
    board = None
    comps_el = root.find("components")
    for c in list(comps_el) if comps_el is not None else []:
        if _short_type(c) in ("PerfBoard", "MarshallPerfBoard", "PCB"):
            board = c
            break
    if board is None:
        return 0.0, 0.0, 0.0, 0.0
    bb = _bbox(board)
    return bb["x_min"], bb["y_min"], bb["x_max"], bb["y_max"]


# --------------------------------------------------------------- builders


def _build_two_pin(comp_tag, root, comps, x, y, grid, args, kind):
    span = _num(args.get("span", {"resistor": 0.4, "led": 0.2, "diode": 0.2}.get(kind, 0.1)), "span")
    rot = _rotation(args)
    dx, dy = _rot_vec(span, 0, rot)
    ex, ey = x + dx, y + dy
    if args.get("snap", True):
        ex, ey = _snap(ex, grid), _snap(ey, grid)
    mx, my = (x + ex) / 2.0, (y + ey) / 2.0
    value = args.get("value")
    name = args.get("name") or (str(value) if value is not None else None)

    comp = ET.Element(comp_tag)
    ET.SubElement(comp, "id").text = str(uuid.uuid4())
    ET.SubElement(comp, "name").text = name or _next_name(comps, {"resistor": "R", "led": "D", "diode": "D"}.get(kind, "C"))
    _alpha(comp, root, 127 if kind not in ("led", "diode") else 127)
    if kind == "resistor":
        _size(comp, "length", 10.0, "mm")
        _size(comp, "width", 0.125, "in")
    elif kind == "ceramic_cap":
        _size(comp, "length", 0.25, "in")
        _size(comp, "width", 0.125, "in")
    elif kind == "electrolytic_cap":
        _size(comp, "length", 4.0, "mm")
    else:
        _size(comp, "length", 0.1, "in")
        _size(comp, "width", 0.1, "in")
    _points_holder(comp, "points", [(x, y), (ex, ey), (mx, my)])

    if kind == "resistor":
        _color(comp, "bodyColor", "82cffd")
        _color(comp, "borderColor", "5b90b1")
        _color(comp, "labelColor", "000000")
        _color(comp, "leadColor", "cccccc")
        _two_pin_common(comp)
        if value is not None:
            try:
                numeric_value = _fmt(_num(value, "value"))
            except ToolError:
                numeric_value = None
            if numeric_value is not None:
                vel = ET.SubElement(comp, "value")
                vel.set("value", numeric_value)
        ET.SubElement(comp, "power").text = "HALF"
        ET.SubElement(comp, "colorCode").text = "_5_BAND"
        ET.SubElement(comp, "shape").text = "Standard"
    elif kind == "ceramic_cap":
        _color(comp, "bodyColor", "f0e68c")
        _color(comp, "borderColor", "a8a162")
        _color(comp, "labelColor", "000000")
        _color(comp, "leadColor", "cccccc")
        _two_pin_common(comp)
        _size(comp, "pinSpacing", 0.1, "in")
        ET.SubElement(comp, "voltage").text = str(args.get("voltage", "_63V"))
    elif kind == "electrolytic_cap":
        _color(comp, "bodyColor", "6b6dce")
        _color(comp, "borderColor", "4a4c90")
        _color(comp, "labelColor", "ffffff")
        _color(comp, "leadColor", "cccccc")
        _two_pin_common(comp)
        _size(comp, "pinSpacing", 0.1, "in")
        ET.SubElement(comp, "voltage").text = str(args.get("voltage", "_63V"))
        _color(comp, "markerColor", "8cacea")
        _color(comp, "tickColor", "ffffff")
        ET.SubElement(comp, "polarized").text = "true"
        ET.SubElement(comp, "folded").text = "false"
        _size(comp, "height", 0.4, "in")
        ET.SubElement(comp, "invert").text = "false"
    else:
        _color(comp, "bodyColor", "0000ff")
        _color(comp, "labelColor", "000000")
        _color(comp, "leadColor", "000000")
        _two_pin_common(comp)
        ET.SubElement(comp, "labelPosition").text = "ABOVE"
        ET.SubElement(comp, "value").text = ""
    return comp


def _two_pin_common(comp):
    ET.SubElement(comp, "display").text = "NAME"
    ET.SubElement(comp, "flipStanding").text = "false"
    ET.SubElement(comp, "labelOrientation").text = "Directional"
    ET.SubElement(comp, "moveLabel").text = "false"
    ET.SubElement(comp, "hideShortLeads").text = "false"


def _build_to92(root, comps, x, y, grid, args):
    ori = _orientation(args)
    spacing = _num(args.get("pin_spacing", 0.1), "pin_spacing")
    if args.get("snap", True):
        spacing = _snap(spacing, grid) or spacing
    pts = [(x, y)]
    if ori == "DEFAULT":
        pts += [(x, y + spacing), (x, y + 2 * spacing)]
    elif ori == "_90":
        pts += [(x - spacing, y), (x - 2 * spacing, y)]
    elif ori == "_180":
        pts += [(x, y - spacing), (x, y - 2 * spacing)]
    else:
        pts += [(x + spacing, y), (x + 2 * spacing, y)]

    comp = ET.Element("diylc.semiconductors.TransistorTO92")
    ET.SubElement(comp, "id").text = str(uuid.uuid4())
    ET.SubElement(comp, "name").text = args.get("name") or (str(args["value"]) if args.get("value") is not None else _next_name(comps, "Q"))
    _alpha(comp, root, 100)
    ET.SubElement(comp, "value").text = "" if args.get("value") is None else str(args["value"])
    ET.SubElement(comp, "orientation").text = ori
    _points_holder(comp, "controlPoints", pts)
    _color(comp, "bodyColor", "808080")
    _color(comp, "borderColor", "595959")
    _color(comp, "labelColor", "000000")
    ET.SubElement(comp, "display").text = "NAME"
    ET.SubElement(comp, "folded").text = "false"
    _size(comp, "pinSpacing", spacing, "in")
    return comp


def _dil_points(x, y, n, ori, ps, rs):
    half = n // 2
    row1, row2 = [], []
    for i in range(half):
        if ori == "DEFAULT":
            dx1, dy1, dx2, dy2 = 0, i * ps, rs, i * ps
        elif ori == "_90":
            dx1, dy1, dx2, dy2 = -i * ps, 0, -i * ps, rs
        elif ori == "_180":
            dx1, dy1, dx2, dy2 = 0, -i * ps, -rs, -i * ps
        else:
            dx1, dy1, dx2, dy2 = i * ps, 0, i * ps, -rs
        row1.append((x + dx1, y + dy1))
        row2.append((x + dx2, y + dy2))
    return row1 + row2


def _build_dil_ic(root, comps, x, y, grid, args):
    ori = _orientation(args)
    n = _int(args.get("pin_count", args.get("pins", 8)), "pin_count")
    if n not in PIN_COUNTS:
        raise ToolError("pin_count must be an even number from 4 to 50")
    ps = _num(args.get("pin_spacing", 0.1), "pin_spacing")
    rs = _num(args.get("row_spacing", 0.3), "row_spacing")
    pts = _dil_points(x, y, n, ori, ps, rs)

    comp = ET.Element("diylc.semiconductors.DIL__IC")
    ET.SubElement(comp, "id").text = str(uuid.uuid4())
    ET.SubElement(comp, "name").text = args.get("name") or _next_name(comps, "IC")
    _alpha(comp, root, 127)
    ET.SubElement(comp, "value").text = "" if args.get("value") is None else str(args["value"])
    ET.SubElement(comp, "orientation").text = ori
    ET.SubElement(comp, "pinCount").text = "_%d" % n
    _size(comp, "pinSpacing", ps, "in")
    _size(comp, "rowSpacing", rs, "in")
    _points_holder(comp, "controlPoints", pts)
    ET.SubElement(comp, "display").text = "BOTH"
    _color(comp, "bodyColor", "808080")
    _color(comp, "borderColor", "595959")
    _color(comp, "labelColor", "ffffff")
    _color(comp, "indentColor", "595959")
    ET.SubElement(comp, "displayNumbers").text = str(args.get("display_numbers", "NO"))
    if args.get("pin_names") is not None:
        ET.SubElement(comp, "pinNames").text = str(args["pin_names"])
    return comp


def _build_pin_header(root, comps, x, y, grid, args):
    ori = _orientation(args)
    px = _int(args.get("pins_x", args.get("rows", 4)), "pins_x")
    py = _int(args.get("pins_y", args.get("columns", 1)), "pins_y")
    if px < 1 or py < 1 or px * py > 200:
        raise ToolError("pins_x and pins_y must be >= 1 and product <= 200")
    sp = _num(args.get("spacing", 0.1), "spacing")
    pts = []
    for j in range(px):
        for i in range(py):
            dx, dy = _rot_vec(j * sp, i * sp, {"DEFAULT": 0, "_90": 90, "_180": 180, "_270": 270}[ori])
            pts.append((x + dx, y + dy))

    comp = ET.Element("diylc.electromechanical.PinHeader")
    ET.SubElement(comp, "id").text = str(uuid.uuid4())
    ET.SubElement(comp, "name").text = args.get("name") or _next_name(comps, "PH")
    _alpha(comp, root, 127)
    ET.SubElement(comp, "orientation").text = ori
    _points_holder(comp, "controlPoints", pts)
    ET.SubElement(comp, "rowCount").text = str(px)
    ET.SubElement(comp, "columnCount").text = str(py)
    _size(comp, "spacing", sp, "in")
    ET.SubElement(comp, "shrouded").text = "true" if args.get("shrouded") else "false"
    _color(comp, "bodyColor", "808080")
    _color(comp, "shroudColor", "595959")
    return comp


def _build_tactile(root, comps, x, y, grid, args):
    if _rotation(args) != 0:
        raise ToolError("tactile_switch supports rotation 0 only; use x/y to position it")
    offsets = [(0, 0), (0, 0.175), (0.255, 0), (0.255, 0.175)]
    comp = ET.Element("diylc.electromechanical.TactileMicroSwitch")
    ET.SubElement(comp, "id").text = str(uuid.uuid4())
    ET.SubElement(comp, "name").text = args.get("name") or _next_name(comps, "SW")
    _alpha(comp, root, 127)
    ET.SubElement(comp, "value").text = "" if args.get("value") is None else str(args["value"])
    ET.SubElement(comp, "orientation").text = "DEFAULT"
    _points_holder(comp, "controlPoints", [(x + dx, y + dy) for dx, dy in offsets])
    ET.SubElement(comp, "display").text = "BOTH"
    _color(comp, "bodyColor", "c0c0c0")
    _color(comp, "borderColor", "595959")
    _color(comp, "labelColor", "ffffff")
    _size(comp, "caseSize", 6.0, "mm")
    _size(comp, "pinSpacing", 4.5, "mm")
    _size(comp, "rowSpacing", 6.5, "mm")
    ET.SubElement(comp, "selectedPosition").text = "0"
    return comp


def _build_label(root, comps, x, y, grid, args):
    text = args.get("text")
    if text is None:
        raise ToolError("text is required for label")
    ori = _orientation(args)
    comp = ET.Element("diylc.misc.Label")
    ET.SubElement(comp, "id").text = str(uuid.uuid4())
    ET.SubElement(comp, "name").text = args.get("name") or _next_name(comps, "LAB")
    _add_point(comp, x, y)
    ET.SubElement(comp, "text").text = str(text)
    font = ET.SubElement(comp, "font")
    font.set("name", str(args.get("font_name", "Dialog.plain")))
    font.set("size", str(_int(args.get("font_size", 14), "font_size")))
    font.set("style", str(args.get("font_style", 0)))
    _color(comp, "color", str(args.get("color", "000000")))
    ET.SubElement(comp, "horizontalAlignment").text = str(args.get("horizontal_alignment", "LEFT"))
    ET.SubElement(comp, "verticalAlignment").text = str(args.get("vertical_alignment", "CENTER"))
    ET.SubElement(comp, "orientation").text = ori
    return comp


BUILDERS = {
    "resistor": lambda root, comps, x, y, grid, args: _build_two_pin("diylc.passive.Resistor", root, comps, x, y, grid, args, "resistor"),
    "ceramic_cap": lambda root, comps, x, y, grid, args: _build_two_pin("diylc.passive.RadialCeramicDiskCapacitor", root, comps, x, y, grid, args, "ceramic_cap"),
    "electrolytic_cap": lambda root, comps, x, y, grid, args: _build_two_pin("diylc.passive.RadialElectrolytic", root, comps, x, y, grid, args, "electrolytic_cap"),
    "led": lambda root, comps, x, y, grid, args: _build_two_pin("diylc.semiconductors.LEDSymbol", root, comps, x, y, grid, args, "led"),
    "diode": lambda root, comps, x, y, grid, args: _build_two_pin("diylc.semiconductors.DiodeSymbol", root, comps, x, y, grid, args, "diode"),
    "to92": _build_to92,
    "dil_ic": _build_dil_ic,
    "pin_header": _build_pin_header,
    "tactile_switch": _build_tactile,
    "label": _build_label,
}


def _perfboard(root, x, y, width, height):
    board = ET.Element("diylc.boards.PerfBoard")
    ET.SubElement(board, "id").text = str(uuid.uuid4())
    ET.SubElement(board, "name").text = "Board1"
    _alpha(board, root, 127)
    ET.SubElement(board, "value").text = ""
    _points_holder(board, "controlPoints", [(x, y), (x + width, y + height)])
    _add_point(board, x, y, tag="firstPoint")
    _add_point(board, x + width, y + height, tag="secondPoint")
    _color(board, "boardColor", "f8ebb3")
    _color(board, "borderColor", "ada47d")
    _color(board, "coordinateColor", "b6b6b6")
    ET.SubElement(board, "xType").text = "Numbers"
    ET.SubElement(board, "coordinateOrigin").text = "Top_Left"
    ET.SubElement(board, "coordinateDisplay").text = "One_Side"
    ET.SubElement(board, "yType").text = "Letters"
    _size(board, "length", width * 25.4, "mm")
    _size(board, "width", height * 25.4, "mm")
    ET.SubElement(board, "mode").text = "TwoPoints"
    ET.SubElement(board, "boardUndersideDisplay").text = "NONE"
    _size(board, "undersideOffset", 0.1, "in")
    ET.SubElement(board, "undersideTransparency").text = "true"
    _size(board, "spacing", _grid(root), "in")
    _color(board, "padColor", "da8a67")
    return board


def _find_board(comps, comp_id=None):
    boards = [c for c in comps if "Board" in _short_type(c) or _short_type(c) in ("PCB", "PerfBoard")]
    if comp_id:
        for c in boards:
            if (c.findtext("id") or "").strip() == str(comp_id):
                return c
        raise ToolError("board id not found: %s" % comp_id)
    if not boards:
        raise ToolError("no board found in project")
    return boards[0]


def _board_summary(board):
    bb = _bbox(board)
    return {
        "id": (board.findtext("id") or "").strip(),
        "name": (board.findtext("name") or "").strip(),
        "type": _short_type(board),
        "x_min": bb["x_min"], "y_min": bb["y_min"],
        "x_max": bb["x_max"], "y_max": bb["y_max"],
        "width_in": round(bb["x_max"] - bb["x_min"], 4),
        "height_in": round(bb["y_max"] - bb["y_min"], 4),
    }


def _component_summary(comp):
    pts = [_pt_tuple(p) for p in _geom_points(comp)]
    data = {
        "id": (comp.findtext("id") or "").strip(),
        "type": _short_type(comp),
        "name": (comp.findtext("name") or "").strip(),
        "value": _comp_value(comp),
    }
    if pts:
        data["anchor"] = [round(pts[0][0], 4), round(pts[0][1], 4)]
        data["points"] = [[round(x, 4), round(y, 4)] for x, y in pts]
        data["bbox"] = {
            "x_min": round(min(x for x, _ in pts), 4),
            "y_min": round(min(y for _, y in pts), 4),
            "x_max": round(max(x for x, _ in pts), 4),
            "y_max": round(max(y for _, y in pts), 4),
        }
    return data


# ------------------------------------------------------------------ tools


def tool_create_project(args):
    path = _resolve_path(args, must_exist=False)
    grid = _num(args.get("grid", 0.1), "grid")
    origin_x = _num(args.get("origin_x", 0.0), "origin_x")
    origin_y = _num(args.get("origin_y", 0.0), "origin_y")
    width = _num(args.get("width_in", 3.8), "width_in")
    height = _num(args.get("height_in", 2.5), "height_in")
    if width <= 0 or height <= 0:
        raise ToolError("width_in and height_in must be positive")

    root = ET.Element("project")
    fv = ET.SubElement(root, "fileVersion")
    ET.SubElement(fv, "major").text = "5"
    ET.SubElement(fv, "minor").text = "12"
    ET.SubElement(fv, "build").text = "0"
    ET.SubElement(root, "title").text = str(args.get("title", "New Project"))
    ET.SubElement(root, "author").text = str(args.get("author", os.environ.get("USER") or os.environ.get("USERNAME") or "user"))
    root_w = max(15.0, round(width * 2.54 + 1.0, 1))
    root_h = max(10.0, round(height * 2.54 + 1.0, 1))
    w_el = ET.SubElement(root, "width"); w_el.set("value", _fmt(root_w)); w_el.set("unit", "cm")
    h_el = ET.SubElement(root, "height"); h_el.set("value", _fmt(root_h)); h_el.set("unit", "cm")
    g_el = ET.SubElement(root, "gridSpacing"); g_el.set("value", _fmt(grid)); g_el.set("unit", "in")
    ET.SubElement(root, "dotSpacing").text = "1"
    comps = ET.SubElement(root, "components")
    comps.append(_perfboard(root, origin_x, origin_y, width, height))
    ET.SubElement(root, "groups")
    ET.SubElement(root, "groupsEx")
    ET.SubElement(root, "lockedLayers")
    ET.SubElement(root, "lockedComponents")
    ET.SubElement(root, "hiddenLayers")
    font = ET.SubElement(root, "font"); font.set("name", "Dialog.plain"); font.set("size", "14"); font.set("style", "0")
    _save_project(path, root)
    return json.dumps({"path": path, "board": _board_summary(comps[0]), "grid": grid}, indent=2)


def tool_project_info(args):
    path = _resolve_path(args)
    root, comps = _parse_project(path)
    boards = [_board_summary(c) for c in comps if "Board" in _short_type(c) or _short_type(c) in ("PCB", "PerfBoard")]
    counts = Counter(_short_type(c) for c in comps)
    info = {
        "path": path,
        "title": root.findtext("title") or "",
        "file_major": _file_major(root),
        "grid_in": _grid(root),
        "boards": boards,
        "component_count": len(comps),
        "counts": dict(counts),
    }
    return json.dumps(info, indent=2)


def tool_component_catalog(_args):
    return json.dumps(CATALOG, indent=2)


def tool_list_components(args):
    path = _resolve_path(args)
    root, comps = _parse_project(path)
    type_filter = args.get("type")
    if type_filter:
        wanted = _normalize_type(type_filter)
        class_filter = CATALOG[wanted]["class"]
    else:
        wanted = None
        class_filter = None
    name_filter = args.get("name")
    limit = min(max(_int(args.get("limit", 100), "limit"), 1), 1000)
    rows = []
    total = 0
    for c in comps:
        if class_filter and c.tag != class_filter:
            continue
        if name_filter and str(name_filter).lower() not in ((c.findtext("name") or "").lower()):
            continue
        total += 1
        if len(rows) < limit:
            rows.append(_component_summary(c))
    return json.dumps({"path": path, "total": total, "returned": len(rows), "components": rows}, indent=2)


def tool_get_component(args):
    path = _resolve_path(args)
    _root, comps = _parse_project(path)
    comp = _find_component(comps, args)
    clone = copy.deepcopy(comp)
    ET.indent(clone, space="  ")
    return json.dumps({"summary": _component_summary(comp), "xml": ET.tostring(clone, encoding="unicode")}, indent=2)


def tool_add_component(args):
    path = _resolve_path(args)
    root, comps = _parse_project(path)
    kind = _normalize_type(args.get("type"))
    x, y = _xy(args, path, _grid(root))
    comp = BUILDERS[kind](root, comps, x, y, _grid(root), args)
    comps.append(comp)
    _save_project(path, root)
    return json.dumps({"added": _component_summary(comp)}, indent=2)


def tool_add_trace(args):
    path = _resolve_path(args)
    root, comps = _parse_project(path)
    grid = _grid(root)
    pts = args.get("points")
    if pts is None:
        start, end = args.get("start"), args.get("end")
        if not isinstance(start, (list, tuple)) or not isinstance(end, (list, tuple)) or len(start) != 2 or len(end) != 2:
            raise ToolError("provide points [[x,y],...] or start [x,y] and end [x,y]")
        pts = [start, end]
    if len(pts) < 2:
        raise ToolError("at least 2 points required")
    coords = []
    for p in pts:
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            raise ToolError("each point must be [x, y]")
        px, py = _num(p[0], "point x"), _num(p[1], "point y")
        if args.get("snap", True):
            px, py = _snap(px, grid), _snap(py, grid)
        coords.append((px, py))
    layer = str(args.get("layer", "_1"))
    thickness = _num(args.get("thickness_mm", 1.0), "thickness_mm")
    base_name = args.get("name")
    added = []
    for i in range(len(coords) - 1):
        (x1, y1), (x2, y2) = coords[i], coords[i + 1]
        if abs(x1 - x2) < 1e-9 and abs(y1 - y2) < 1e-9:
            raise ToolError("zero-length trace segment at point %d" % i)
        if base_name:
            name = base_name if len(coords) == 2 else "%s%d" % (base_name, i + 1)
        else:
            name = _next_name(comps, "Trace")
        comp = ET.Element("diylc.connectivity.CopperTrace")
        ET.SubElement(comp, "id").text = str(uuid.uuid4())
        ET.SubElement(comp, "name").text = name
        _alpha(comp, root, 127)
        _points_holder(comp, "points", [(x1, y1), (x2, y2), ((x1 + x2) / 2.0, (y1 + y2) / 2.0)])
        _color(comp, "bodyColor", "ffffff")
        _color(comp, "borderColor", "000000")
        _color(comp, "labelColor", "000000")
        _color(comp, "leadColor", "000000")
        ET.SubElement(comp, "display").text = "NAME"
        ET.SubElement(comp, "flipStanding").text = "false"
        ET.SubElement(comp, "labelOriantation").text = "Directional"
        ET.SubElement(comp, "moveLabel").text = "false"
        ET.SubElement(comp, "hideShortLeads").text = "false"
        _size(comp, "thickness", thickness, "mm")
        ET.SubElement(comp, "layer").text = layer
        ET.SubElement(comp, "endingStyle").text = str(args.get("ending_style", "Round"))
        comps.append(comp)
        added.append(_component_summary(comp))
    _save_project(path, root)
    return json.dumps({"added": added, "segments": len(added)}, indent=2)


def tool_add_jumper(args):
    path = _resolve_path(args)
    root, comps = _parse_project(path)
    grid = _grid(root)
    start, end = args.get("start"), args.get("end")
    if not isinstance(start, (list, tuple)) or not isinstance(end, (list, tuple)) or len(start) != 2 or len(end) != 2:
        raise ToolError("provide start [x,y] and end [x,y]")
    x1, y1 = _num(start[0], "start x"), _num(start[1], "start y")
    x2, y2 = _num(end[0], "end x"), _num(end[1], "end y")
    if args.get("snap", True):
        x1, y1 = _snap(x1, grid), _snap(y1, grid)
        x2, y2 = _snap(x2, grid), _snap(y2, grid)
    comp = ET.Element("diylc.connectivity.Jumper")
    ET.SubElement(comp, "id").text = str(uuid.uuid4())
    ET.SubElement(comp, "name").text = args.get("name") or _next_name(comps, "J")
    _alpha(comp, root, 127)
    _points_holder(comp, "points", [(x1, y1), (x2, y2), ((x1 + x2) / 2.0, (y1 + y2) / 2.0)])
    _color(comp, "bodyColor", "ffffff")
    _color(comp, "borderColor", "000000")
    _color(comp, "labelColor", "000000")
    _color(comp, "leadColor", str(args.get("color", "0000ff")))
    ET.SubElement(comp, "display").text = "NAME"
    ET.SubElement(comp, "flipStanding").text = "false"
    ET.SubElement(comp, "labelOriantation").text = "Directional"
    ET.SubElement(comp, "moveLabel").text = "false"
    ET.SubElement(comp, "hideShortLeads").text = "false"
    ET.SubElement(comp, "style").text = str(args.get("style", "SOLID"))
    comps.append(comp)
    _save_project(path, root)
    return json.dumps({"added": _component_summary(comp)}, indent=2)


def _route_coord(value, grid, snap, label):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ToolError("%s must be [x, y]" % label)
    x, y = _num(value[0], "%s x" % label), _num(value[1], "%s y" % label)
    if snap:
        return _snap(x, grid), _snap(y, grid)
    for v, axis in ((x, "x"), (y, "y")):
        if abs(v / grid - round(v / grid)) >= 1e-4:
            raise ToolError("%s %s=%g is off-grid; pass snap=true or use grid coordinates" % (label, axis, v))
    return x, y


def _route_color(item, default, label):
    color = str(item.get("color", default)).lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", color):
        raise ToolError("%s color must be 6 hex characters, got %r" % (label, item.get("color")))
    return color


def tool_add_routes(args):
    path = _resolve_path(args)
    root, comps = _parse_project(path)
    grid = _grid(root)
    snap = bool(args.get("snap", True))
    traces, jumpers, links = args.get("traces"), args.get("jumpers"), args.get("links")
    traces = traces or []
    jumpers = jumpers or []
    links = links or []
    for name, value in (("traces", traces), ("jumpers", jumpers), ("links", links)):
        if not isinstance(value, list):
            raise ToolError("%s must be a list of {start, end, ...} objects" % name)
    if not traces and not jumpers and not links:
        raise ToolError("provide at least one of traces, jumpers or links")

    xmin, ymin, xmax, ymax = _window(root)
    tol = 1e-6

    def validate(items, kind, axis_aligned):
        out = []
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                raise ToolError("%s[%d] must be an object" % (kind, i))
            label = "%s[%d]" % (kind, i)
            x1, y1 = _route_coord(item.get("start"), grid, snap, label + " start")
            x2, y2 = _route_coord(item.get("end"), grid, snap, label + " end")
            for x, y in ((x1, y1), (x2, y2)):
                if not (xmin - tol <= x <= xmax + tol and ymin - tol <= y <= ymax + tol):
                    raise ToolError("%s endpoint (%g, %g) is outside the board" % (label, x, y))
            length = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
            if length <= 1e-9:
                raise ToolError("%s has zero length" % label)
            if axis_aligned and abs(x1 - x2) >= 1e-9 and abs(y1 - y2) >= 1e-9:
                raise ToolError("%s must be axis-aligned (horizontal or vertical)" % label)
            entry = {"item": item, "start": (x1, y1), "end": (x2, y2)}
            if kind == "traces":
                role = str(item.get("role", "signal"))
                lead = "ff2b00" if role == "power" else "000000"
                if item.get("color") is not None:
                    lead = _route_color(item, "000000", label)
                entry["lead"] = lead
                entry["thickness"] = _num(item.get("thickness_mm", 1.0), label + " thickness_mm")
            elif kind == "jumpers":
                entry["lead"] = _route_color(item, "0000ff", label)
            out.append(entry)
        return out

    vtraces = validate(traces, "traces", True)
    vjumpers = validate(jumpers, "jumpers", True)
    vlinks = validate(links, "links", False)

    used_names = set()

    def take_name(item, prefix):
        name = item.get("name")
        if name is not None:
            name = str(name)
        else:
            n = int(re.fullmatch(re.escape(prefix) + r"(\d+)", _next_name(comps, prefix)).group(1))
            while ("%s%d" % (prefix, n)) in used_names:
                n += 1
            name = "%s%d" % (prefix, n)
        if name in used_names:
            raise ToolError("duplicate name %r in batch" % name)
        used_names.add(name)
        return name

    trace_names, jumper_names, link_names = [], [], []
    for entry in vtraces:
        item, (x1, y1), (x2, y2) = entry["item"], entry["start"], entry["end"]
        comp = ET.Element("diylc.connectivity.CopperTrace")
        ET.SubElement(comp, "id").text = str(uuid.uuid4())
        ET.SubElement(comp, "name").text = take_name(item, "Trace")
        _alpha(comp, root, 127)
        _points_holder(comp, "points", [(x1, y1), (x2, y2), ((x1 + x2) / 2.0, (y1 + y2) / 2.0)])
        _color(comp, "bodyColor", "ffffff")
        _color(comp, "borderColor", "000000")
        _color(comp, "labelColor", "000000")
        _color(comp, "leadColor", entry["lead"])
        ET.SubElement(comp, "display").text = "NAME"
        ET.SubElement(comp, "flipStanding").text = "false"
        ET.SubElement(comp, "labelOrientation").text = "Directional"
        ET.SubElement(comp, "moveLabel").text = "false"
        ET.SubElement(comp, "hideShortLeads").text = "false"
        _size(comp, "thickness", entry["thickness"], "mm")
        ET.SubElement(comp, "layer").text = "_1"
        ET.SubElement(comp, "endingStyle").text = "Round"
        comps.append(comp)
        trace_names.append((comp.findtext("name") or "").strip())
    for entry in vjumpers:
        item, (x1, y1), (x2, y2) = entry["item"], entry["start"], entry["end"]
        comp = ET.Element("diylc.connectivity.Jumper")
        ET.SubElement(comp, "id").text = str(uuid.uuid4())
        ET.SubElement(comp, "name").text = take_name(item, "J")
        _alpha(comp, root, 127)
        _points_holder(comp, "points", [(x1, y1), (x2, y2), ((x1 + x2) / 2.0, (y1 + y2) / 2.0)])
        _color(comp, "bodyColor", "ffffff")
        _color(comp, "borderColor", "000000")
        _color(comp, "labelColor", "000000")
        _color(comp, "leadColor", entry["lead"])
        ET.SubElement(comp, "display").text = "NAME"
        ET.SubElement(comp, "flipStanding").text = "false"
        ET.SubElement(comp, "labelOriantation").text = "Directional"
        ET.SubElement(comp, "moveLabel").text = "false"
        ET.SubElement(comp, "hideShortLeads").text = "false"
        ET.SubElement(comp, "style").text = str(item.get("style", "SOLID"))
        comps.append(comp)
        jumper_names.append((comp.findtext("name") or "").strip())
    for entry in vlinks:
        item, (x1, y1), (x2, y2) = entry["item"], entry["start"], entry["end"]
        dx, dy = x2 - x1, y2 - y1
        length = (dx * dx + dy * dy) ** 0.5
        bx, by = (0.0, 0.0)
        if length > 0:
            bx, by = -dy / length * 0.05, dx / length * 0.05
        comp = ET.Element("diylc.connectivity.HookupWire")
        ET.SubElement(comp, "id").text = str(uuid.uuid4())
        ET.SubElement(comp, "name").text = take_name(item, "W")
        _alpha(comp, root, 100)
        pts = [
            (x1, y1),
            (x1 + 0.25 * dx + bx, y1 + 0.25 * dy + by),
            (x1 + 0.75 * dx + bx, y1 + 0.75 * dy + by),
            (x2, y2),
        ]
        _points_holder(comp, "controlPoints2", pts)
        _color(comp, "color", "00ff00")
        ET.SubElement(comp, "pointCount").text = "FOUR"
        ET.SubElement(comp, "style").text = "SOLID"
        ET.SubElement(comp, "smooth").text = "true"
        ET.SubElement(comp, "lastUpdatePointIndex").text = "-1"
        ET.SubElement(comp, "gauge").text = "_22"
        ET.SubElement(comp, "striped").text = "false"
        _color(comp, "stripeColor", "ffff00")
        comps.append(comp)
        link_names.append((comp.findtext("name") or "").strip())

    _save_project(path, root)
    return json.dumps({
        "traces": len(vtraces),
        "jumpers": len(vjumpers),
        "links": len(vlinks),
        "names": {"traces": trace_names, "jumpers": jumper_names, "links": link_names},
    }, indent=2)


def tool_add_components(args):
    path = _resolve_path(args)
    root, comps = _parse_project(path)
    items = args.get("items")
    if not isinstance(items, list) or not items:
        raise ToolError("items is required (non-empty list of component objects)")
    grid = _grid(root)
    added, pending_labels = [], []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise ToolError("items[%d] must be an object" % i)
        kind = _normalize_type(item.get("type"))
        x, y = _xy(item, path, grid)
        comp = BUILDERS[kind](root, comps, x, y, grid, item)
        comps.append(comp)
        added.append(comp)
        if kind == "pin_header" and item.get("pin_names") is not None:
            names = item["pin_names"]
            if isinstance(names, str):
                names = [p.strip() for p in names.split(",") if p.strip()]
            if not isinstance(names, list):
                raise ToolError("items[%d] pin_names must be a list" % i)
            pts = comp.find("controlPoints")
            pin_pts = pts.findall("point") if pts is not None else []
            if len(names) != len(pin_pts):
                raise ToolError("items[%d] pin_names length (%d) does not match header control points (%d)"
                                % (i, len(names), len(pin_pts)))
            pending_labels.append((comp, item, names, pin_pts))
    for comp, item, names, pin_pts in pending_labels:
        header_name = (comp.findtext("name") or "").strip()
        for i, (name, pt) in enumerate(zip(names, pin_pts)):
            label = _build_label(root, comps, float(pt.get("x")), float(pt.get("y")), grid, {
                "text": str(name),
                "name": "pin_%s_%d" % (header_name, i + 1),
                "color": item.get("pin_label_color", "ffffff"),
                "font_size": item.get("pin_label_font_size", 7),
                "orientation": "DEFAULT",
            })
            comps.append(label)
            added.append(label)
    _save_project(path, root)
    return json.dumps({"added": len(added), "components": [_component_summary(c) for c in added]}, indent=2)


def _recompute_control_points(comp, kind, ori):
    x, y = _anchor(comp)
    if kind == "DIL__IC":
        n = _int((comp.findtext("pinCount") or "_8").lstrip("_"), "pinCount")
        ps = _size_in(comp.find("pinSpacing")) or 0.1
        rs = _size_in(comp.find("rowSpacing")) or 0.3
        replacement = _points_holder(ET.Element("tmp"), "controlPoints", _dil_points(x, y, n, ori, ps, rs))
    elif kind == "TransistorTO92":
        ps = _size_in(comp.find("pinSpacing")) or 0.1
        pts = [(x, y)]
        if ori == "DEFAULT":
            pts += [(x, y + ps), (x, y + 2 * ps)]
        elif ori == "_90":
            pts += [(x - ps, y), (x - 2 * ps, y)]
        elif ori == "_180":
            pts += [(x, y - ps), (x, y - 2 * ps)]
        else:
            pts += [(x + ps, y), (x + 2 * ps, y)]
        replacement = _points_holder(ET.Element("tmp"), "controlPoints", pts)
    elif kind == "PinHeader":
        px = _int(comp.findtext("rowCount") or "1", "rowCount")
        py = _int(comp.findtext("columnCount") or "1", "columnCount")
        sp = _size_in(comp.find("spacing")) or 0.1
        pts = []
        for j in range(px):
            for i in range(py):
                dx, dy = _rot_vec(j * sp, i * sp, {"DEFAULT": 0, "_90": 90, "_180": 180, "_270": 270}[ori])
                pts.append((x + dx, y + dy))
        replacement = _points_holder(ET.Element("tmp"), "controlPoints", pts)
    else:
        raise ToolError("orientation change is not supported for %s; delete and re-add it instead" % kind)
    old = comp.find("controlPoints")
    if old is not None:
        comp.remove(old)
    comp.append(replacement)


def tool_update_component(args):
    path = _resolve_path(args)
    root, comps = _parse_project(path)
    comp = _find_component(comps, args)
    kind = _short_type(comp)
    changes = []

    if args.get("dx") is not None or args.get("dy") is not None:
        dx = _num(args.get("dx", 0), "dx")
        dy = _num(args.get("dy", 0), "dy")
        for el in _point_els(comp):
            el.set("x", _fmt(float(el.get("x")) + dx))
            el.set("y", _fmt(float(el.get("y")) + dy))
        changes.append("translated by (%s, %s)" % (_fmt(dx), _fmt(dy)))

    if args.get("x") is not None or args.get("y") is not None:
        if args.get("x") is None or args.get("y") is None:
            raise ToolError("pass both x and y for absolute move")
        nx, ny = _num(args["x"], "x"), _num(args["y"], "y")
        if args.get("snap", True):
            grid = _grid(root)
            nx, ny = _snap(nx, grid), _snap(ny, grid)
        ax, ay = _anchor(comp)
        dx, dy = nx - ax, ny - ay
        for el in _point_els(comp):
            el.set("x", _fmt(float(el.get("x")) + dx))
            el.set("y", _fmt(float(el.get("y")) + dy))
        changes.append("moved to (%s, %s)" % (_fmt(nx), _fmt(ny)))

    if args.get("orientation") is not None:
        ori = _orientation(args)
        if kind in ("DIL__IC", "TransistorTO92", "PinHeader"):
            _recompute_control_points(comp, kind, ori)
        elif kind not in ("Label", "PCBText"):
            raise ToolError("orientation change is not supported for %s; delete and re-add it instead" % kind)
        ori_el = comp.find("orientation")
        if ori_el is None:
            ori_el = ET.SubElement(comp, "orientation")
        ori_el.text = ori
        changes.append("orientation=" + ori)

    if args.get("new_name") is not None:
        name_el = comp.find("name")
        if name_el is None:
            name_el = ET.SubElement(comp, "name")
        name_el.text = str(args["new_name"])
        changes.append("name=%s" % args["new_name"])

    if args.get("value") is not None:
        val = args["value"]
        val_el = comp.find("value")
        if kind in ("Resistor", "ResistorSymbol"):
            if val_el is None:
                val_el = ET.SubElement(comp, "value")
            val_el.set("value", _fmt(_num(val, "value")))
            val_el.attrib.pop("unit", None)
        elif val_el is not None:
            if val_el.get("value") is not None:
                val_el.set("value", _fmt(_num(val, "value")))
            else:
                val_el.text = str(val)
        else:
            raise ToolError("%s has no value property; use new_name to change its label" % kind)
        changes.append("value=%s" % val)

    props = args.get("props") or {}
    if not isinstance(props, dict):
        raise ToolError("props must be an object")
    for tag, val in props.items():
        el = comp.find(tag)
        if el is None:
            el = ET.SubElement(comp, tag)
        if isinstance(val, dict):
            for k, v in val.items():
                if k == "text":
                    el.text = str(v)
                else:
                    el.set(str(k), _fmt(v) if isinstance(v, (int, float)) else str(v))
        elif el.get("value") is not None and isinstance(val, (int, float)):
            el.set("value", _fmt(val))
        elif el.get("hex") is not None:
            el.set("hex", str(val))
        else:
            if isinstance(val, bool):
                el.text = "true" if val else "false"
            elif isinstance(val, float):
                el.text = _fmt(val)
            else:
                el.text = str(val)
        changes.append("%s updated" % tag)

    if not changes:
        raise ToolError("nothing to update; pass x/y, dx/dy, orientation, new_name, value or props")
    _save_project(path, root)
    return json.dumps({"updated": _component_summary(comp), "changes": changes}, indent=2)


def tool_remove_component(args):
    path = _resolve_path(args)
    root, comps = _parse_project(path)
    comp = _find_component(comps, args)
    summary = _component_summary(comp)
    comps.remove(comp)
    _save_project(path, root)
    return json.dumps({"removed": summary}, indent=2)


def tool_resize_board(args):
    path = _resolve_path(args)
    root, comps = _parse_project(path)
    board = _find_board(comps, args.get("id"))
    bb = _bbox(board)
    x = bb["x_min"] if args.get("origin_x") is None else _num(args["origin_x"], "origin_x")
    y = bb["y_min"] if args.get("origin_y") is None else _num(args["origin_y"], "origin_y")
    width = bb["x_max"] - bb["x_min"] if args.get("width_in") is None else _num(args["width_in"], "width_in")
    height = bb["y_max"] - bb["y_min"] if args.get("height_in") is None else _num(args["height_in"], "height_in")
    if width <= 0 or height <= 0:
        raise ToolError("board width and height must be positive")
    cp = board.find("controlPoints")
    index = list(board).index(cp) if cp is not None else len(board)
    if cp is not None:
        board.remove(cp)
    board.insert(index, _points_holder(ET.Element("tmp"), "controlPoints", [(x, y), (x + width, y + height)]))
    fp, sp = board.find("firstPoint"), board.find("secondPoint")
    if fp is None:
        fp = ET.SubElement(board, "firstPoint")
    if sp is None:
        sp = ET.SubElement(board, "secondPoint")
    fp.set("x", _fmt(x)); fp.set("y", _fmt(y))
    sp.set("x", _fmt(x + width)); sp.set("y", _fmt(y + height))
    len_el = board.find("length")
    if len_el is None:
        len_el = ET.SubElement(board, "length")
    len_el.set("value", _fmt(width * 25.4)); len_el.set("unit", "mm")
    wid_el = board.find("width")
    if wid_el is None:
        wid_el = ET.SubElement(board, "width")
    wid_el.set("value", _fmt(height * 25.4)); wid_el.set("unit", "mm")
    _save_project(path, root)
    return json.dumps({"board": _board_summary(board)}, indent=2)


ROUTE_TYPES = ("CopperTrace", "Jumper", "HookupWire")
NON_COMP_TYPES = {
    "PerfBoard", "MarshallPerfBoard", "PCB", "Label", "Rectangle", "Text",
    "CopperTrace", "Jumper", "HookupWire",
}


def _route_segment(comp):
    """Return (type, a, b, layer, is_power) for a route component, or None."""
    t = _short_type(comp)
    pts = _geom_points(comp)
    if t == "CopperTrace":
        if len(pts) < 2:
            return None
        lc = comp.find("leadColor")
        hexv = (lc.get("hex") if lc is not None and lc.get("hex") else "000000").lower()
        layer = (comp.findtext("layer") or "_1")
        return (t, _pt_tuple(pts[0]), _pt_tuple(pts[1]), layer, hexv == "ff2b00")
    if t == "Jumper":
        if len(pts) < 2:
            return None
        return (t, _pt_tuple(pts[0]), _pt_tuple(pts[1]), "_1", False)
    if t == "HookupWire":
        if len(pts) < 2:
            return None
        return (t, _pt_tuple(pts[0]), _pt_tuple(pts[-1]), "_1", False)
    return None


def _seg_length(a, b):
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _point_on_segment(pt, a, b, eps=1e-6):
    """True if pt is collinear on an axis-aligned segment (endpoint or interior)."""
    x, y = pt
    ax, ay = a
    bx, by = b
    if x < min(ax, bx) - eps or x > max(ax, bx) + eps:
        return False
    if y < min(ay, by) - eps or y > max(ay, by) + eps:
        return False
    if abs(ax - bx) <= eps and abs(x - ax) <= eps:
        return True
    if abs(ay - by) <= eps and abs(y - ay) <= eps:
        return True
    return False


def _point_interior_on_segment(p, a, b, eps=1e-9):
    """True if p lies strictly inside segment a-b (collinear, exclusive of endpoints)."""
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    len2 = dx * dx + dy * dy
    if len2 <= eps * eps:
        return False
    cross = dx * (p[1] - ay) - dy * (p[0] - ax)
    if abs(cross) > eps * max(1.0, math.sqrt(len2)):
        return False
    t = ((p[0] - ax) * dx + (p[1] - ay) * dy) / len2
    return eps < t < 1.0 - eps


def _route_metrics(comps, grid):
    traces, jumpers, links = [], [], []
    for c in comps:
        seg = _route_segment(c)
        if seg is None:
            continue
        t, a, b, layer, power = seg
        if t == "CopperTrace":
            traces.append((a, b, layer, power))
        elif t == "Jumper":
            jumpers.append((a, b))
        else:
            links.append((a, b))

    bottom_traces = [s for s in traces if s[2] != "_2"]
    top_traces = [s for s in traces if s[2] == "_2"]
    bottom_power = sum(1 for s in bottom_traces if s[3])
    bottom_signal = len(bottom_traces) - bottom_power
    bottom_trace_length = sum(_seg_length(s[0], s[1]) for s in bottom_traces)
    top_copper_length = sum(_seg_length(s[0], s[1]) for s in top_traces)
    top_jumper_length = sum(_seg_length(a, b) for a, b in jumpers)
    bottom_link_length = sum(_seg_length(a, b) for a, b in links)

    denom = bottom_trace_length + top_copper_length + top_jumper_length
    top_share = round((top_copper_length + top_jumper_length) / denom, 4) if denom else 0

    # component pin coordinates (excluding route comps, boards, annotations)
    pin_pts = set()
    for c in comps:
        if _short_type(c) in NON_COMP_TYPES:
            continue
        for el in _pin_points(c):
            px, py = _pt_tuple(el)
            pin_pts.add((round(px, 4), round(py, 4)))

    vias = set()
    for a, b in jumpers + links:
        for p in (a, b):
            key = (round(p[0], 4), round(p[1], 4))
            if key in pin_pts:
                vias.add(key)
                continue
            for ta, tb, _layer, _power in bottom_traces:
                if _point_on_segment(p, ta, tb):
                    vias.add(key)
                    break

    # same-layer perpendicular crossings (strictly interior to both segments)
    crossings = 0
    for i in range(len(traces)):
        ai, bi, li, _ = traces[i]
        hi = abs(ai[1] - bi[1]) <= 1e-9
        for j in range(i + 1, len(traces)):
            aj, bj, lj, _ = traces[j]
            if lj != li:
                continue
            hj = abs(aj[1] - bj[1]) <= 1e-9
            if hi == hj:
                continue  # parallel; only perpendicular pairs cross
            if hi:
                h, v = (ai, bi), (aj, bj)
            else:
                h, v = (aj, bj), (ai, bi)
            x = v[0][0]
            y = h[0][1]
            if (min(h[0][0], h[1][0]) + 1e-9 < x < max(h[0][0], h[1][0]) - 1e-9
                    and abs(y - h[0][1]) <= 1e-9
                    and min(v[0][1], v[1][1]) + 1e-9 < y < max(v[0][1], v[1][1]) - 1e-9):
                crossings += 1

    # T junctions: an endpoint of one segment strictly inside the other
    tjunctions = 0
    for i in range(len(traces)):
        ai, bi, _li, _p = traces[i]
        for j in range(i + 1, len(traces)):
            aj, bj, lj, _p2 = traces[j]
            if traces[i][2] != lj:
                continue
            hit = (_point_interior_on_segment(ai, aj, bj) or _point_interior_on_segment(bi, aj, bj)
                   or _point_interior_on_segment(aj, ai, bi) or _point_interior_on_segment(bj, ai, bi))
            if hit:
                tjunctions += 1

    non_manhattan = 0
    for a, b, _layer, _power in traces:
        if abs(b[0] - a[0]) > 1e-9 and abs(b[1] - a[1]) > 1e-9:
            non_manhattan += 1
    for a, b in jumpers:
        if abs(b[0] - a[0]) > 1e-9 and abs(b[1] - a[1]) > 1e-9:
            non_manhattan += 1

    long_jumpers = sum(1 for a, b in jumpers if _seg_length(a, b) > 1.5)
    long_links = sum(1 for a, b in links if _seg_length(a, b) > 0.4)

    endpoints = []
    for a, b in jumpers + links:
        endpoints.extend([a, b])
    for a, b, _layer, _power in traces:
        endpoints.extend([a, b])
    off_grid = 0
    if grid:
        for x, y in endpoints:
            if abs(x / grid - round(x / grid)) > 1e-4 or abs(y / grid - round(y / grid)) > 1e-4:
                off_grid += 1

    return {
        "bottom_trace_segments": len(bottom_traces),
        "bottom_power_segments": bottom_power,
        "bottom_signal_segments": bottom_signal,
        "bottom_trace_length_in": round(bottom_trace_length, 3),
        "top_copper_segments": len(top_traces),
        "top_copper_length_in": round(top_copper_length, 3),
        "top_jumper_count": len(jumpers),
        "top_jumper_length_in": round(top_jumper_length, 3),
        "bottom_link_count": len(links),
        "bottom_link_length_in": round(bottom_link_length, 3),
        "top_share": top_share,
        "vias": len(vias),
        "same_layer_crossings": crossings,
        "t_junctions": tjunctions,
        "non_manhattan": non_manhattan,
        "long_jumpers": long_jumpers,
        "long_links": long_links,
        "_off_grid_endpoints": off_grid,
    }


class _UnionFind:
    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def _validate_nets(nets):
    if not isinstance(nets, dict):
        raise ToolError("nets must be an object mapping net names to terminal lists")
    for name, terms in nets.items():
        if not isinstance(terms, (list, tuple)):
            raise ToolError("net %r terminals must be a list of [x, y] pairs" % name)
        for term in terms:
            if (not isinstance(term, (list, tuple)) or len(term) != 2
                    or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in term)):
                raise ToolError("net %r terminals must be [x, y] numeric pairs" % name)
    return nets


def _netlist_check(comps, nets, grid):
    uf = _UnionFind()
    eps = 1e-9
    for c in comps:
        seg = _route_segment(c)
        if seg is None:
            continue
        t, a, b, _layer, _power = seg
        if t != "CopperTrace":
            # insulated wire: endpoints connect only to each other
            ka = (round(a[0], 4), round(a[1], 4))
            kb = (round(b[0], 4), round(b[1], 4))
            uf.union(ka, kb)
            continue
        dx, dy = b[0] - a[0], b[1] - a[1]
        on_grid = (abs(a[0] / grid - round(a[0] / grid)) < 1e-4 and abs(a[1] / grid - round(a[1] / grid)) < 1e-4
                   and abs(b[0] / grid - round(b[0] / grid)) < 1e-4 and abs(b[1] / grid - round(b[1] / grid)) < 1e-4) if grid else False
        ka = (round(a[0], 4), round(a[1], 4))
        uf.find(ka)
        if not on_grid:
            uf.union(ka, (round(b[0], 4), round(b[1], 4)))
            continue
        horizontal = abs(dy) <= eps
        vertical = abs(dx) <= eps
        if horizontal:
            y = a[1]
            for k in range(int(round(min(a[0], b[0]) / grid)), int(round(max(a[0], b[0]) / grid)) + 1):
                uf.union(ka, (round(k * grid, 4), round(y, 4)))
        elif vertical:
            x = a[0]
            for k in range(int(round(min(a[1], b[1]) / grid)), int(round(max(a[1], b[1]) / grid)) + 1):
                uf.union(ka, (round(x, 4), round(k * grid, 4)))
        else:
            uf.union(ka, (round(b[0], 4), round(b[1], 4)))

    opens, shorts, net_errors = [], [], []
    root_coords = {}
    root_nets = {}
    for name in sorted(nets):
        terms = nets[name]
        roots = []
        seen = set()
        for tx, ty in terms:
            key = (round(float(tx), 4), round(float(ty), 4))
            r = uf.find(key)
            if r not in seen:
                seen.add(r)
                roots.append(r)
                root_coords.setdefault(r, key)
            root_nets.setdefault(r, set()).add(name)
        if len(roots) > 1:
            groups = [list(root_coords[r]) for r in roots]
            opens.append({"net": name, "groups": groups})
            net_errors.append("net %s open: %d groups (%s)" % (
                name, len(roots), ", ".join("(%s, %s)" % tuple(g) for g in groups)))
    for r in sorted(root_nets):
        names = sorted(root_nets[r])
        if len(names) > 1:
            x, y = root_coords[r]
            shorts.append({"nets": names, "at": [x, y]})
            net_errors.append("short between nets %s and %s at (%s, %s)" % (names[0], names[1], x, y))
    return opens, shorts, net_errors


def tool_validate(args):
    path = _resolve_path(args)
    root, comps = _parse_project(path)
    errors, warnings = [], []
    ids = [(c.findtext("id") or "").strip() for c in comps]
    dupes = [i for i, n in Counter(ids).items() if n > 1 and i]
    if dupes:
        errors.append("duplicate component ids: " + ", ".join(dupes))
    boards = [c for c in comps if "Board" in _short_type(c) or _short_type(c) in ("PCB", "PerfBoard")]
    if not boards:
        warnings.append("no board component found")
    bx1, by1, bx2, by2 = _window(root)
    grid = _grid(root)
    off_grid = []
    outside = []
    if boards:
        for c in comps:
            if c in boards or _short_type(c) in ROUTE_TYPES:
                continue
            bb = _bbox(c)
            if not bb:
                continue
            if bb["x_min"] < bx1 - 1e-4 or bb["y_min"] < by1 - 1e-4 or bb["x_max"] > bx2 + 1e-4 or bb["y_max"] > by2 + 1e-4:
                outside.append((c.findtext("name") or "?").strip())
            if grid:
                for el in _pin_points(c):
                    px, py = _pt_tuple(el)
                    if abs(px / grid - round(px / grid)) > 1e-3 or abs(py / grid - round(py / grid)) > 1e-3:
                        off_grid.append((c.findtext("name") or "?").strip())
                        break
    if outside:
        warnings.append("%d component(s) extend outside board bounds: %s" % (len(outside), ", ".join(outside[:12])))
    if off_grid:
        warnings.append("%d component(s) have points off the %.4g in grid: %s" % (len(off_grid), grid, ", ".join(off_grid[:12])))
    route = _route_metrics(comps, grid)
    off_grid_endpoints = route.pop("_off_grid_endpoints", 0)
    if route["top_share"] > 0.35:
        warnings.append("top jumper/copper share %.1f%% exceeds 35%%; prefer bottom copper and short straight top bridges" % (route["top_share"] * 100))
    if route["same_layer_crossings"] > 0:
        warnings.append("%d same-layer trace crossing(s); verify they are intentional junctions" % route["same_layer_crossings"])
    if route["non_manhattan"] > 0:
        warnings.append("%d routed segment(s) are not horizontal/vertical" % route["non_manhattan"])
    if route["long_jumpers"] > 0:
        warnings.append("%d top jumper(s) longer than 1.5 in" % route["long_jumpers"])
    if route["long_links"] > 0:
        warnings.append("%d bottom link(s) longer than 0.4 in" % route["long_links"])
    if off_grid_endpoints:
        warnings.append("%d route endpoint(s) off the %.4g in grid" % (off_grid_endpoints, grid))
    result = {"ok": not errors, "errors": errors, "warnings": warnings,
              "component_count": len(comps), "route": route, "path": path}
    nets = args.get("nets")
    if isinstance(nets, dict) and nets:
        _validate_nets(nets)
        opens, shorts, net_errors = _netlist_check(comps, nets, grid)
        errors.extend(net_errors)
        result["ok"] = not errors
        result["netlist"] = {"checked": len(nets), "opens": opens, "shorts": shorts}
    return json.dumps(result, indent=2)


def tool_export(args):
    path = _resolve_path(args)
    fmt = str(args.get("format", "png")).lower().lstrip(".")
    if fmt not in ("png", "pdf"):
        raise ToolError("format must be png or pdf")
    out = args.get("output")
    if out:
        out = os.path.abspath(os.path.expanduser(str(out)))
    else:
        out = str(Path(path).with_suffix("." + fmt))
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    app = _diylyc_bin()
    cmd = [app, path, "--export"]
    if os.path.exists(out):
        cmd.append("--force")
    cmd.append(out)
    timeout = _int(args.get("timeout", 120), "timeout")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")
    except subprocess.TimeoutExpired:
        raise ToolError("DIYLC export timed out after %ss" % timeout)
    output = (proc.stdout or "") + (proc.stderr or "")
    warn_lines = [ln.strip() for ln in output.splitlines() if " WARN " in ln or " ERROR " in ln]
    if proc.returncode != 0 or not os.path.exists(out):
        tail = [ln.strip() for ln in output.splitlines() if ln.strip()][-12:]
        raise ToolError("export failed (exit %s): %s" % (proc.returncode, " | ".join(tail)))
    result = {
        "ok": True,
        "path": out,
        "bytes": os.path.getsize(out),
        "format": fmt,
    }
    if warn_lines:
        result["warnings"] = warn_lines[:10]
    return json.dumps(result, indent=2)


def tool_open(args):
    path = _resolve_path(args)
    app = _diylyc_bin()
    env = dict(os.environ)
    env.setdefault("DESKTOPINTEGRATION", "1")
    try:
        proc = subprocess.Popen(
            [app, path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
            cwd=os.path.dirname(path) or ".",
        )
    except OSError as exc:
        raise ToolError("could not launch DIYLC: %s" % exc)
    return json.dumps({
        "launched": True,
        "pid": proc.pid,
        "path": path,
        "note": "Opened in a DIYLC window. An already-open window does not auto-reload the file; reopen it to see external edits.",
    }, indent=2)


# ------------------------------------------------------------ tool schemas

TOOLS = {
    "diylc_create_project": {
        "handler": tool_create_project,
        "description": "Create a new DIYLC perfboard project (.diy) and make it the active project. Coordinates and sizes are inches; grid defaults to 0.1 in.",
        "schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path of the .diy file to create (default: workspace/layout.diy)."},
                "title": {"type": "string"},
                "author": {"type": "string"},
                "width_in": {"type": "number", "default": 3.8},
                "height_in": {"type": "number", "default": 2.5},
                "origin_x": {"type": "number", "default": 0.0},
                "origin_y": {"type": "number", "default": 0.0},
                "grid": {"type": "number", "default": 0.1},
            },
        },
    },
    "diylc_project_info": {
        "handler": tool_project_info,
        "description": "Summarize the active DIYLC project: title, grid, board bounds, component counts.",
        "schema": {"type": "object", "properties": {"path": {"type": "string"}}},
    },
    "diylc_component_catalog": {
        "handler": tool_component_catalog,
        "description": "List component types accepted by diylc_add_component, with arguments and geometry notes.",
        "schema": {"type": "object", "properties": {}},
    },
    "diylc_list_components": {
        "handler": tool_list_components,
        "description": "List components with id, name, type, value, pins/points and bounding box. Filter by type/name and cap output with limit.",
        "schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "type": {"type": "string"},
                "name": {"type": "string", "description": "Case-insensitive substring of component name."},
                "limit": {"type": "integer", "default": 100, "maximum": 1000},
            },
        },
    },
    "diylc_get_component": {
        "handler": tool_get_component,
        "description": "Get one component's parsed summary and full XML by id or unique name.",
        "schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "id": {"type": "string"}, "name": {"type": "string"}},
        },
    },
    "diylc_add_component": {
        "handler": tool_add_component,
        "description": "Add a component at x,y (inches, snapped to grid by default). Call diylc_component_catalog for types/arguments; rotation is degrees clockwise 0/90/180/270. Returns new component id and geometry.",
        "schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "type": {"type": "string"},
                "x": {"type": "number"}, "y": {"type": "number"},
                "rotation": {"type": "integer", "default": 0},
                "orientation": {"type": "string", "description": "Optional explicit DEFAULT/_90/_180/_270 (overrides rotation)."},
                "name": {"type": "string"},
                "value": {"type": ["string", "number"]},
                "span": {"type": "number"},
                "pin_count": {"type": "integer"},
                "row_spacing": {"type": "number"},
                "pin_spacing": {"type": "number"},
                "pins_x": {"type": "integer"},
                "pins_y": {"type": "integer"},
                "spacing": {"type": "number"},
                "text": {"type": "string"},
                "font_size": {"type": "integer"},
                "layer": {"type": "string"},
                "snap": {"type": "boolean", "default": True},
            },
            "required": ["type", "x", "y"],
        },
    },
    "diylc_add_trace": {
        "handler": tool_add_trace,
        "description": "Add straight CopperTrace segment(s) on the copper layer. Pass 2 points for one trace, or >2 points to emit chained straight segments. Points snap to grid.",
        "schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "points": {"type": "array", "items": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}},
                "start": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                "end": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                "layer": {"type": "string", "default": "_1", "description": "_1 bottom copper, _2 top copper."},
                "thickness_mm": {"type": "number", "default": 1.0},
                "name": {"type": "string"},
                "ending_style": {"type": "string", "default": "Round"},
                "snap": {"type": "boolean", "default": True},
            },
        },
    },
    "diylc_add_jumper": {
        "handler": tool_add_jumper,
        "description": "Add a straight bare-wire Jumper link between two grid points.",
        "schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                "end": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                "name": {"type": "string"},
                "color": {"type": "string", "default": "0000ff"},
                "snap": {"type": "boolean", "default": True},
            },
            "required": ["start", "end"],
        },
    },
    "diylc_add_routes": {
        "handler": tool_add_routes,
        "description": "Batch-add CopperTrace, Jumper and HookupWire routes in one save. Each item needs start/end [x,y] in inches; traces and jumpers must be axis-aligned, links may be any orientation. Endpoints must lie on the board and snap to grid by default. Every item is validated before anything is written.",
        "schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "traces": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "start": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                            "end": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                            "role": {"type": "string", "enum": ["signal", "power"], "default": "signal",
                                     "description": "power sets leadColor ff2b00, signal 000000."},
                            "color": {"type": "string", "description": "Optional 6-hex leadColor override."},
                            "thickness_mm": {"type": "number", "default": 1.0},
                            "name": {"type": "string"},
                        },
                        "required": ["start", "end"],
                    },
                },
                "jumpers": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "start": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                            "end": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                            "color": {"type": "string", "default": "0000ff"},
                            "style": {"type": "string", "default": "SOLID"},
                            "name": {"type": "string"},
                        },
                        "required": ["start", "end"],
                    },
                },
                "links": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "start": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                            "end": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                            "name": {"type": "string"},
                        },
                        "required": ["start", "end"],
                    },
                },
                "snap": {"type": "boolean", "default": True},
            },
        },
    },
    "diylc_add_components": {
        "handler": tool_add_components,
        "description": "Batch-add components in one save. Each item takes the same fields as diylc_add_component (type, x, y, rotation, etc.). For pin_header items, pin_names must match the header's control-point count; one Label per pin is appended after the header named pin_<headerName>_<i>.",
        "schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string"},
                            "x": {"type": "number"}, "y": {"type": "number"},
                            "rotation": {"type": "integer", "default": 0},
                            "orientation": {"type": "string"},
                            "name": {"type": "string"},
                            "value": {"type": ["string", "number"]},
                            "span": {"type": "number"},
                            "pin_count": {"type": "integer"},
                            "row_spacing": {"type": "number"},
                            "pin_spacing": {"type": "number"},
                            "pins_x": {"type": "integer"},
                            "pins_y": {"type": "integer"},
                            "spacing": {"type": "number"},
                            "text": {"type": "string"},
                            "font_size": {"type": "integer"},
                            "pin_names": {"type": "array", "items": {"type": "string"}},
                            "pin_label_color": {"type": "string", "default": "ffffff"},
                            "pin_label_font_size": {"type": "integer", "default": 7},
                            "snap": {"type": "boolean", "default": True},
                        },
                        "required": ["type", "x", "y"],
                    },
                },
                "snap": {"type": "boolean", "default": True},
            },
            "required": ["items"],
        },
    },
    "diylc_update_component": {
        "handler": tool_update_component,
        "description": "Update a component by id or unique name: move (x/y or dx/dy), rotate supported packages via orientation, rename, set value, or set arbitrary XML props (e.g. {\"thickness\": 1.5, \"display\": \"NAME\"}).",
        "schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "id": {"type": "string"},
                "name": {"type": "string", "description": "Selector: current component name."},
                "new_name": {"type": "string"},
                "x": {"type": "number"}, "y": {"type": "number"},
                "dx": {"type": "number"}, "dy": {"type": "number"},
                "orientation": {"type": "string"},
                "value": {"type": ["string", "number"]},
                "props": {"type": "object"},
                "snap": {"type": "boolean", "default": True},
            },
        },
    },
    "diylc_remove_component": {
        "handler": tool_remove_component,
        "description": "Delete a component by id or unique name.",
        "schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "id": {"type": "string"}, "name": {"type": "string"}},
        },
    },
    "diylc_resize_board": {
        "handler": tool_resize_board,
        "description": "Move and/or resize the perfboard. Coordinates and dimensions are inches.",
        "schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "id": {"type": "string", "description": "Optional board component id; defaults to first board."},
                "origin_x": {"type": "number"}, "origin_y": {"type": "number"},
                "width_in": {"type": "number"}, "height_in": {"type": "number"},
            },
        },
    },
    "diylc_validate": {
        "handler": tool_validate,
        "description": "Validate active project: duplicate ids, missing board, components outside board bounds, off-grid points; routing style metrics and warnings; optional netlist continuity/short check via nets.",
        "schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "nets": {
                    "type": "object",
                    "description": "Optional net terminals in inches: {\"NETNAME\": [[x, y], ...], ...}. When provided, checks net continuity (opens) and shorts between nets.",
                    "additionalProperties": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                    },
                },
            },
        },
    },
    "diylc_export": {
        "handler": tool_export,
        "description": "Render the .diy project to PNG or PDF using DIYLC's headless export. Returns the output path; inspect the PNG with the Read tool for visual verification.",
        "schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "output": {"type": "string", "description": "Output image path; default replaces .diy extension with .png/.pdf."},
                "format": {"type": "string", "enum": ["png", "pdf"], "default": "png"},
                "timeout": {"type": "integer", "default": 120},
            },
        },
    },
    "diylc_open": {
        "handler": tool_open,
        "description": "Open the active .diy project in a DIYLC GUI window. Note: an already-open window does not auto-reload external file edits.",
        "schema": {"type": "object", "properties": {"path": {"type": "string"}}},
    },
}


# ------------------------------------------------------------ JSON-RPC loop

STATE = {}


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def rpc_error(request_id, code, message):
    send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def handle(request):
    method = request.get("method")
    request_id = request.get("id")
    params = request.get("params") or {}

    if method == "initialize":
        requested = params.get("protocolVersion") or PROTOCOL_VERSION
        send({
            "jsonrpc": "2.0", "id": request_id,
            "result": {
                "protocolVersion": requested,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        })
        return

    if method in ("notifications/initialized", "initialized"):
        return

    if method == "ping":
        send({"jsonrpc": "2.0", "id": request_id, "result": {}})
        return

    if method == "tools/list":
        listing = []
        for name, spec in TOOLS.items():
            listing.append({"name": name, "description": spec["description"], "inputSchema": spec["schema"]})
        send({"jsonrpc": "2.0", "id": request_id, "result": {"tools": listing}})
        return

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        spec = TOOLS.get(name)
        if not spec:
            rpc_error(request_id, -32602, "unknown tool: %s" % name)
            return
        try:
            text = spec["handler"](arguments)
            is_error = False
        except ToolError as exc:
            text = str(exc)
            is_error = True
        except Exception as exc:  # noqa: BLE001 - surface unexpected failures as tool errors
            text = "%s: %s" % (type(exc).__name__, exc)
            is_error = True
        send({
            "jsonrpc": "2.0", "id": request_id,
            "result": {"content": [{"type": "text", "text": str(text)}], "isError": is_error},
        })
        return

    if request_id is not None:
        rpc_error(request_id, -32601, "method not found: %s" % method)


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(request, list):
            for item in request:
                handle(item)
        else:
            handle(request)


if __name__ == "__main__":
    main()
