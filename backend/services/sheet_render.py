"""The filled PQ as the Review screen's live preview draws it: every visible sheet as a grid that
looks like the workbook in Excel.

Taken from the file itself: column widths (also the ones Excel stores for a range of columns), row
heights, hidden rows / columns, merged boxes, fonts (name, size, bold, italic, underline, colour),
fills (also theme and indexed colours, with their tint), borders (also the edge a neighbouring cell
draws), horizontal / vertical alignment, wrap, indent and rotated text, and whether the sheet shows
gridlines. Cell styles are sent once each (a style table), so big sheets stay small.
"""
import io
import re
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional

import openpyxl
from openpyxl.styles.colors import COLOR_INDEX
from openpyxl.utils import get_column_letter, range_boundaries, column_index_from_string

from services.form_layout import column_widths, default_width

MAX_ROWS = 600
MAX_COLS = 80

# Office's default theme, used when the file carries none
_DEFAULT_THEME = ["FFFFFF", "000000", "E7E6E6", "44546A", "4472C4", "ED7D31", "A5A5A5", "FFC000", "5B9BD5", "70AD47",
                  "0563C1", "954F72"]

_BORDER_CSS = {
    "thin": "1px solid", "hair": "1px solid", "dotted": "1px dotted", "dashed": "1px dashed",
    "dashDot": "1px dashed", "dashDotDot": "1px dotted", "medium": "2px solid", "mediumDashed": "2px dashed",
    "mediumDashDot": "2px dashed", "mediumDashDotDot": "2px dotted", "slantDashDot": "2px dashed",
    "thick": "3px solid", "double": "3px double",
}


def _theme_colors(wb) -> List[str]:
    """The workbook's theme colours in Excel's index order (lt1, dk1, lt2, dk2, accent1..6, hlink)."""
    try:
        xml = wb.loaded_theme
        if not xml:
            return _DEFAULT_THEME
        root = ET.fromstring(xml)
        ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
        scheme = root.find(".//a:clrScheme", ns)
        found = {}
        for child in list(scheme):
            tag = child.tag.split("}")[1]
            el = list(child)[0]
            val = el.get("lastClr") or el.get("val")
            if val and re.fullmatch(r"[0-9A-Fa-f]{6}", val):
                found[tag] = val.upper()
        order = ["lt1", "dk1", "lt2", "dk2", "accent1", "accent2", "accent3", "accent4", "accent5", "accent6",
                 "hlink", "folHlink"]
        return [found.get(k, _DEFAULT_THEME[i]) for i, k in enumerate(order)]
    except Exception:
        return _DEFAULT_THEME


def _tint(hex6: str, tint: float) -> str:
    if not tint:
        return hex6
    rgb = [int(hex6[i:i + 2], 16) for i in (0, 2, 4)]
    if tint > 0:
        rgb = [round(c + (255 - c) * tint) for c in rgb]
    else:
        rgb = [round(c * (1 + tint)) for c in rgb]
    return "".join(f"{max(0, min(255, c)):02X}" for c in rgb)


def _color(col, theme: List[str]) -> Optional[str]:
    """An openpyxl Color as "RRGGBB", or None (automatic / not set)."""
    if col is None:
        return None
    try:
        t = col.type
        if t == "rgb":
            v = col.rgb
            if not isinstance(v, str) or len(v) < 6:
                return None
            if len(v) == 8 and v[:2] == "00" and v[2:] == "000000":
                return None                     # "00000000": no colour
            return v[-6:].upper()
        if t == "theme":
            i = col.theme
            if i is None or i >= len(theme):
                return None
            return _tint(theme[i], col.tint or 0)
        if t == "indexed":
            i = col.indexed
            if i is None or i >= 64:            # 64: system foreground / automatic
                return None
            return COLOR_INDEX[i][-6:].upper()
    except Exception:
        return None
    return None


def _side(side, theme) -> Optional[str]:
    if side is None or not side.style:
        return None
    css = _BORDER_CSS.get(side.style, "1px solid")
    c = _color(side.color, theme) or "000000"
    return f"{css} #{c}"


def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        if v.is_integer():
            return str(int(v))
        return f"{v:.10g}"
    if hasattr(v, "strftime"):
        try:
            return v.strftime("%d-%m-%Y")
        except Exception:
            return str(v)
    return str(v)


_CF_OPS = {
    "equal": lambda a, b: a == b, "notEqual": lambda a, b: a != b,
    "greaterThan": lambda a, b: a > b, "lessThan": lambda a, b: a < b,
    "greaterThanOrEqual": lambda a, b: a >= b, "lessThanOrEqual": lambda a, b: a <= b,
}


def _cf_operand(ws, f):
    """A conditional-format operand: a number, a "text" or a cell reference ($A$1)."""
    f = str(f or "").strip()
    if re.fullmatch(r'"[^"]*"', f):
        return f[1:-1]
    try:
        return float(f)
    except ValueError:
        pass
    m = re.fullmatch(r"\$?([A-Z]{1,3})\$?(\d+)", f)
    if m:
        v = ws[f"{m.group(1)}{m.group(2)}"].value
        return "" if v is None else v
    raise ValueError("unsupported")


def _comparable(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a, b
    return ("" if a is None else str(a)).strip().lower(), ("" if b is None else str(b)).strip().lower()


def _conditional_styles(ws, theme, last_r, last_c) -> dict:
    """{(row, col): {"bg": ..., "fc": ...}} from the sheet's simple "cell value is ..." rules, so a
    cell shows the colour Excel shows. Rules with formulas are not evaluated."""
    out = {}
    try:
        rules = ws.conditional_formatting
    except Exception:
        return out
    for cf in rules:
        for rule in cf.rules:
            if rule.type != "cellIs" or rule.operator not in _CF_OPS or not rule.formula or rule.dxf is None:
                continue
            dxf = rule.dxf
            bg = None
            if dxf.fill is not None:
                bg = _color(dxf.fill.bgColor, theme) or _color(dxf.fill.fgColor, theme)
            fc = _color(dxf.font.color, theme) if dxf.font is not None and dxf.font.color is not None else None
            if not bg and not fc:
                continue
            try:
                operand = _cf_operand(ws, rule.formula[0])
            except ValueError:
                continue
            for rng in cf.sqref.ranges:
                c1, r1, c2, r2 = range_boundaries(rng.coord)
                for r in range(r1, min(r2, last_r) + 1):
                    for c in range(c1, min(c2, last_c) + 1):
                        v = ws.cell(r, c).value
                        a, b = _comparable("" if v is None else v, operand)
                        try:
                            hit = _CF_OPS[rule.operator](a, b)
                        except TypeError:
                            hit = False
                        if hit and (r, c) not in out:
                            out[(r, c)] = {k: x for k, x in (("bg", bg), ("fc", fc)) if x}
    return out


def sheet_view_data(xlsx_bytes: bytes, filled_keys: set, manual: Dict[str, set],
                    max_rows: int = MAX_ROWS, max_cols: int = MAX_COLS) -> list:
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
    try:                                   # formulas show their last calculated value, as in Excel
        wb_values = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True)
    except Exception:
        wb_values = None
    theme = _theme_colors(wb)
    out = []
    for ws in wb.worksheets:
        if ws.sheet_state != "visible":
            continue
        sn = ws.title
        filled = {k.rsplit("!", 1)[1] for k in filled_keys if k.rsplit("!", 1)[0] == sn}
        todo = set(manual.get(sn, set()))

        merges = []
        merged_anchor = {}
        for m in ws.merged_cells.ranges:
            c1, r1, c2, r2 = range_boundaries(m.coord)
            if r1 > max_rows or c1 > max_cols:
                continue
            merges.append([r1, c1, r2, c2])
            merged_anchor[(r1, c1)] = (r2, c2)

        # The area to draw: up to the last cell with text (or an answer box), and the merged boxes
        # those sit in. Formatting-only cells far to the right/bottom don't stretch it.
        last_r = last_c = 1
        for (r, c), cell in ws._cells.items():
            if r <= max_rows and c <= max_cols and cell.value is not None and str(cell.value).strip() != "":
                last_r, last_c = max(last_r, r), max(last_c, c)
        for coord in filled | todo:
            mm = re.match(r"([A-Z]+)(\d+)$", coord)
            if mm:
                last_r = max(last_r, min(int(mm.group(2)), max_rows))
                last_c = max(last_c, min(column_index_from_string(mm.group(1)), max_cols))
        for (r1, c1), (r2, c2) in merged_anchor.items():
            v = ws.cell(r1, c1).value
            inside = r1 <= last_r and c1 <= last_c
            if inside and ((v is not None and str(v).strip()) or f"{get_column_letter(c1)}{r1}" in (filled | todo)):
                last_r, last_c = max(last_r, min(r2, max_rows)), max(last_c, min(c2, max_cols))
        last_r += 1                                     # a little margin, like Excel shows
        last_c = min(last_c + 1, max_cols)
        merges = [[r1, c1, min(r2, last_r), min(c2, last_c)] for r1, c1, r2, c2 in merges if r1 <= last_r and c1 <= last_c]

        # sizes
        widths_ch = column_widths(ws)
        dw = default_width(ws)
        widths = []
        for c in range(1, last_c + 1):
            w = widths_ch.get(c, dw)
            widths.append(0 if w == 0 else round(w * 7 + 5))
        dh = ws.sheet_format.defaultRowHeight or 15
        heights, fixed = {}, []
        for r in range(1, last_r + 1):
            d = ws.row_dimensions.get(r)
            if d is not None and d.hidden:
                heights[r] = 0
            elif d is not None and d.height:
                heights[r] = round(d.height * 4 / 3)
                fixed.append(r)
        hidden_cols = [c for c in range(1, last_c + 1) if widths[c - 1] == 0]

        # styles + texts
        styles, style_ix, cells = [], {}, []
        cf = _conditional_styles(ws, theme, last_r, last_c)

        def style_of(cell, r, c):
            f, a = cell.font, cell.alignment
            fill = cell.fill
            bg = None
            if fill is not None and fill.fill_type == "solid":
                bg = _color(fill.fgColor, theme) or _color(fill.start_color, theme)
            elif fill is not None and fill.fill_type and fill.fill_type != "none":
                bg = _color(fill.fgColor, theme)
            b = cell.border
            # an edge may be drawn by the neighbour ("right" of the cell to the left)
            left = _side(b.left, theme) if b else None
            top = _side(b.top, theme) if b else None
            right = _side(b.right, theme) if b else None
            bottom = _side(b.bottom, theme) if b else None
            if (r, c) in merged_anchor:                 # a merged box: its outer edges
                r2, c2 = merged_anchor[(r, c)]
                rb = ws.cell(r, min(c2, last_c)).border
                bb = ws.cell(min(r2, last_r), c).border
                right = _side(rb.right, theme) if rb else right
                bottom = _side(bb.bottom, theme) if bb else bottom
                c_right, r_below = c2 + 1, r2 + 1
            else:
                c_right, r_below = c + 1, r + 1
            if not left and c > 1 and (r, c - 1) in ws._cells:
                left = _side(ws._cells[(r, c - 1)].border.right, theme)
            if not top and r > 1 and (r - 1, c) in ws._cells:
                top = _side(ws._cells[(r - 1, c)].border.bottom, theme)
            if not right and (r, c_right) in ws._cells:
                right = _side(ws._cells[(r, c_right)].border.left, theme)
            if not bottom and (r_below, c) in ws._cells:
                bottom = _side(ws._cells[(r_below, c)].border.top, theme)
            st = {
                "fn": (f.name or None) if f else None,
                "sz": float(f.sz) if f and f.sz else None,
                "b": bool(f and f.b), "i": bool(f and f.i), "u": bool(f and f.u and f.u != "none"),
                "fc": _color(f.color, theme) if f else None,
                "bg": bg,
                "ha": (a.horizontal if a and a.horizontal not in (None, "general") else None),
                "va": (a.vertical if a and a.vertical else None),
                "w": bool(a and a.wrap_text),
                "rot": int(a.text_rotation or 0) if a else 0,
                "ind": int(a.indent or 0) if a else 0,
                "bl": left, "br": right, "bt": top, "bb": bottom,
            }
            st.update(cf.get((r, c), {}))           # conditional formatting wins, as in Excel
            st = {k: v for k, v in st.items() if v not in (None, False, 0, "")}
            key = tuple(sorted(st.items()))
            if key not in style_ix:
                style_ix[key] = len(styles)
                styles.append(st)
            return style_ix[key]

        covered = set()
        for r1, c1, r2, c2 in merges:
            for rr in range(r1, r2 + 1):
                for cc in range(c1, c2 + 1):
                    if (rr, cc) != (r1, c1):
                        covered.add((rr, cc))
        for (r, c), cell in list(ws._cells.items()):
            if r > last_r or c > last_c or (r, c) in covered:
                continue
            value = cell.value
            if isinstance(value, str) and value.startswith("="):
                value = wb_values[sn].cell(r, c).value if wb_values is not None else None
            text = _fmt(value)
            si = style_of(cell, r, c)
            if text or styles[si]:
                num = 1 if isinstance(value, (int, float)) and not isinstance(value, bool) else 0
                cells.append([r, c, text[:1000], si, num])

        out.append({
            "name": sn, "rows": last_r, "cols": last_c, "widths": widths, "heights": heights,
            "fixed": fixed, "default_height": round(dh * 4 / 3), "hidden_cols": hidden_cols,
            "gridlines": bool(ws.sheet_view.showGridLines is not False),
            "styles": styles, "cells": cells, "merges": merges,
            "filled": sorted(filled), "manual": sorted(todo),
        })
    return out
