"""
Form layout analyser: finds the exact answer cell for every question on a PQ sheet.

Pre-qualification forms come in very different shapes:
  * questionnaire tables  -- "S.No | Parameter | Criteria | Vendor's Response | Documents attached"
  * label / answer forms   -- "Full Company Name  :  ______________________" on a fine grid of
                              narrow columns, with the answer box a long merged, underlined cell
  * matrices               -- "Total assets | FY 24-25 | FY 23-24 | FY 22-23" (one box per year)
  * tick boxes             -- "[ ] Yes   [ ] No", and option lists "☐ Public  ☐ Government ..."
  * data grids             -- project tables: a header row and blank bordered rows to fill

Offering the AI "every blank cell near some text" (the old approach) gives it 5-40 candidate
cells per question on such forms, and it guesses -- answers land in the criteria column, in
the label area, or two answers end up in one box. This module reads the sheet's own structure
(header rows, merged blocks, borders, ":" separators, column emptiness) and returns one slot per
answer, with the question it belongs to:

    analyze_sheet_layout(ws) -> {"N16": {"label": "Full Company Name", "kind": "text", ...}, ...}

kind:  text   - write the answer here
       doc    - "Documents attached" column of a questionnaire row
       grid   - a cell of a blank data table (project lists etc.)
       tick   - a tick box next to an option ("Yes", "No"); only one per group gets a mark
       choice - an option cell that starts with ☐; selecting it turns ☐ into ☑ in place

Everything here is deterministic (no AI) and only reads the worksheet.
"""
from __future__ import annotations

import hashlib
import io
import re
from typing import Dict, List, Optional, Tuple

from openpyxl.utils import get_column_letter

SEPARATOR_RE = re.compile(r"^\s*(?::-?|-+|–|=|:\s*-|\.{2,}|_+)\s*$")
SERIAL_RE = re.compile(r"^\s*(?:\d+(?:\.\d+)*|[ivxlcdm]+|[a-z]|[A-Z]\.?\d*)[\.\)]?\s*$", re.I)
YES_NO_RE = re.compile(r"^\s*(yes|no|n\s*/\s*a|na|not applicable)\s*(?:$|[.,:;)\-/])", re.I)
CHECKBOX_CHARS = "☐□❏❐▢⬜"
CHECKED_CHARS = "☑☒✓✔"
DOC_HEADER_RE = re.compile(r"\b(document|attach|enclos|proof|evidence|annex|supporting)", re.I)
REMARK_HEADER_RE = re.compile(r"\b(remark|comment|note|observation)", re.I)
INSTRUCTION_RE = re.compile(r"^(provide|please|attach|enclose|mention|furnish|kindly|refer|indicate)\b", re.I)

MAX_SCAN_ROWS = 2000

# What a question asks for, from its own words only (never the sheet title or a column heading:
# "Vendor Pre Qualification Document Checklist" made every row on a sheet "a document").
ATTACH_VERB_RE = re.compile(r"\b(attach|enclos|photo ?copy|copy of|upload|documentary|supporting doc|proof|evidence)", re.I)
DOC_NOUN_RE = re.compile(r"\b(certificat\w*|polic(y|ies)|manual|chart|licen[cs]e|plan|procedures?|hira|statements?|audited|"
                         r"balance ?sheet|brochure|profile|documents?|accreditation|struct\w*|organogram|histogram|cv'?s?|resumes?)\b", re.I)
DETAIL_RE = re.compile(r"\b(name|address|no|nos|number|year|years|date|details?|mention|how many|list|value|amount|turn ?over|"
                       r"size|location|contact|e-?mail|phone|mobile|tel|designation|capacity|strength|count|type|trade|website|"
                       r"fax|period|duration|percentage|which|what|when|where|who|describe|outline|regularity|area|code|id|"
                       r"gst|pan|cin|tin|vat|crores?|lakhs?|lacs?|rs|inr|figures?|total|qty|quantity|staff|employees?|"
                       r"projects?|clients?|references?|experience|bank|ifsc|account)\b|\?", re.I)


def question_wants(question: str) -> Tuple[bool, bool]:
    """(asks for information, asks for a document) -- from the question's own text.

    "OHSE Policy"                          -> (False, True)   document only: "Attached"
    "PAN No. (Also, Pl enclose Photo copy)" -> (True, True)    the number AND the copy
    "Year of Company Registration"          -> (True, False)   a detail ("registration" is not a document)
    """
    q = str(question or "")
    doc = bool(ATTACH_VERB_RE.search(q)) or bool(DOC_NOUN_RE.search(q))
    detail = bool(DETAIL_RE.search(q)) or not doc
    return detail, doc


def is_attached_value(v) -> bool:
    return bool(re.fullmatch(r"\s*(as\s+)?attached\.?\s*", str(v or ""), re.I))


def column_widths(ws) -> Dict[int, float]:
    """Width (in characters) of every column with its own setting. Excel stores widths in ranges
    ("L:Z = 2.4"), so looking a column up by its letter alone misses most of them."""
    out: Dict[int, float] = {}
    for dim in ws.column_dimensions.values():
        lo, hi = dim.min or 0, dim.max or 0
        if not lo:
            continue
        w = 0.0 if dim.hidden else (dim.width if dim.width else None)
        for c in range(lo, min(hi, lo + 16384) + 1):
            if w is not None:
                out[c] = w
    return out


def default_width(ws) -> float:
    sf = getattr(ws, "sheet_format", None)
    w = getattr(sf, "defaultColWidth", None) if sf is not None else None
    return float(w) if w else 8.43


def box_width(ws, c1: int, c2: int, widths: Optional[Dict[int, float]] = None) -> float:
    widths = column_widths(ws) if widths is None else widths
    dw = default_width(ws)
    return sum(widths.get(c, dw) for c in range(c1, c2 + 1))


# ───────────────────────── sheet model ─────────────────────────

class _Sheet:
    """Merged-cell aware view of a worksheet, limited to the area the form actually uses."""

    def __init__(self, ws):
        self.ws = ws
        values = {}
        max_r = max_c = 0
        # only cells that exist (iterating the reported range creates empty cells: one form reports
        # 16,000 columns)
        existing = getattr(ws, "_cells", None)
        cells = existing.values() if isinstance(existing, dict) else (c for row in ws.iter_rows() for c in row)
        for c in cells:
            if c.row > MAX_SCAN_ROWS or type(c).__name__ == "MergedCell":
                continue
            if c.value is not None and str(c.value).strip() != "":
                values[(c.row, c.column)] = c
                max_r = max(max_r, c.row)
                max_c = max(max_c, c.column)
        self.values = values
        # Merged blocks that start inside the used area (forms often carry thousands of junk
        # merges far to the right -- GDW's sheet runs to column XEW).
        self.anchor_of: Dict[Tuple[int, int], Tuple[int, int]] = {}
        self.span: Dict[Tuple[int, int], Tuple[int, int, int, int]] = {}
        col_limit = max_c + 2
        for mr in ws.merged_cells.ranges:
            c1, r1, c2, r2 = mr.bounds
            if c1 > col_limit or r1 > max_r + 3:
                continue
            self.span[(r1, c1)] = (r1, c1, r2, c2)
            col_limit_eff = max(col_limit, c2)
            for r in range(r1, r2 + 1):
                for c in range(c1, c2 + 1):
                    self.anchor_of[(r, c)] = (r1, c1)
        self.max_r = max_r
        # one column past the last text: the answer column of a plain "label | answer" sheet is blank
        self.max_c = max([max_c + 1] + [s[3] for s in self.span.values()])
        # Plain sheets (no borders anywhere) give no "box" signal: there any blank cell can be a field.
        bordered = total = 0
        for row in ws.iter_rows(min_row=1, max_row=max_r, max_col=max_c):
            for c in row:
                total += 1
                bd = c.border
                if bd is not None and any(getattr(bd, k).style for k in ("left", "right", "top", "bottom")
                                          if getattr(bd, k) is not None):
                    bordered += 1
        self.relaxed = total > 0 and bordered < 0.03 * total

    # boxes ---------------------------------------------------------------
    def box(self, r, c) -> Tuple[int, int, int, int]:
        a = self.anchor_of.get((r, c), (r, c))
        return self.span.get(a, (a[0], a[1], a[0], a[1]))

    def text(self, r, c) -> str:
        r1, c1, _, _ = self.box(r, c)
        cell = self.values.get((r1, c1))
        return re.sub(r"\s+", " ", str(cell.value)).strip() if cell is not None else ""

    def cell(self, r, c):
        return self.ws.cell(row=r, column=c)

    def row_boxes(self, r) -> List[Tuple[int, int, int, int]]:
        """Boxes whose top-left corner is on row r, left to right."""
        out, c = [], 1
        while c <= self.max_c:
            b = self.box(r, c)
            if b[0] == r and b[1] == c:
                out.append(b)
            c = b[3] + 1 if b[1] == c else c + 1
        return out

    def covering_boxes(self, r) -> List[Tuple[int, int, int, int]]:
        """Every box that covers row r (including ones that start higher up), left to right."""
        out, c = [], 1
        while c <= self.max_c:
            b = self.box(r, c)
            out.append(b)
            c = b[3] + 1
        return out

    # formatting signals ---------------------------------------------------
    def bold(self, b) -> bool:
        f = self.cell(b[0], b[1]).font
        return bool(f and f.bold)

    def shaded(self, b) -> bool:
        f = self.cell(b[0], b[1]).fill
        return bool(f and f.fill_type == "solid")

    def borders(self, b) -> Dict[str, Optional[str]]:
        """Border styles of a box, read from its edge cells."""
        r1, c1, r2, c2 = b
        bl = self.cell(r1, c1).border
        br = self.cell(r1, c2).border
        bb = self.cell(r2, c1).border
        get = lambda side: side.style if side is not None and side.style else None
        bottom = get(bb.bottom) or get(self.cell(r2, c2).border.bottom)
        if not bottom and c2 > c1:
            bottom = get(self.cell(r2, (c1 + c2) // 2).border.bottom)
        return {"left": get(bl.left), "right": get(br.right), "top": get(bl.top), "bottom": bottom}

    def width_chars(self, b) -> float:
        if not hasattr(self, "_widths"):
            self._widths = column_widths(self.ws)
        return box_width(self.ws, b[1], b[3], self._widths)

    def is_empty(self, b) -> bool:
        return (b[0], b[1]) not in self.values

    def answer_like(self, b) -> bool:
        """An empty box that looks like somewhere to write: a merged block, an underlined or
        boxed cell, or simply a wide cell."""
        if not self.is_empty(b):
            return False
        if self.relaxed:
            return True
        bd = self.borders(b)
        # an unbordered block is layout spacing, and side lines alone are a table edge:
        # a box to write in is underlined or boxed
        return bool(bd["bottom"]) or sum(1 for v in bd.values() if v) >= 3

    def tick_box(self, b) -> bool:
        """A small, fully bordered empty cell (the square you tick)."""
        if not self.is_empty(b):
            return False
        bd = self.borders(b)
        return all(bd[k] for k in ("left", "right", "top", "bottom")) and self.width_chars(b) <= 9 and b[2] - b[0] <= 1


def _is_sep(t: str) -> bool:
    return bool(t) and bool(SEPARATOR_RE.match(t))


def _is_serial(t: str) -> bool:
    return bool(t) and len(t) <= 6 and bool(SERIAL_RE.match(t))


def _coord(b) -> str:
    return f"{get_column_letter(b[1])}{b[0]}"


def _clean_label(t: str, limit: int = 160) -> str:
    t = re.sub(r"\s+", " ", t or "").strip().rstrip(":-–").strip()
    return t[:limit]


# ───────────────────────── questionnaire / grid tables ─────────────────────────

def _header_row(sh: _Sheet, r: int):
    """Header row of a table: 2+ short labels, mostly bold / shaded / boxed, no ':' separators.
    Returns [(c1, c2, text)] column groups, or None."""
    boxes = [b for b in sh.row_boxes(r) if not sh.is_empty(b)]
    if len(boxes) < 3:
        return None
    groups = []
    styled = 0
    for b in boxes:
        t = sh.text(b[0], b[1])
        if _is_sep(t) or t.endswith(":") and len(t) < 40 and not any(ch.isdigit() for ch in t):
            return None
        if len(t) > 90:
            return None
        # a numbered row ("1 | Legal entity name | ...") is a question, never a header
        if _is_serial(t) or re.fullmatch(r"[\d.,\s%=+\-]+", t):
            return None
        if sh.bold(b) or sh.shaded(b):
            styled += 1
        groups.append((b[1], b[3], t))
    if styled * 2 < len(groups):
        # unstyled: still a header if the row below is blank under it (a data grid to fill)
        below = [sh.box(r + 1, c1) for c1, _, _ in groups]
        if r + 1 > sh.max_r + 1 or not all(sh.is_empty(b) and any(sh.borders(b).values()) for b in below):
            return None
    return groups


def _extend_groups(sh: _Sheet, groups, r):
    """Column groups of a table whose header starts on row r.

    Headers are often stacked: "Project Information" over "Contract Value" over
    "Electrical | HVAC", with vertical merges for the single-row titles. The groups come from the
    lowest header row (so every data column has its own group) and each takes the most specific
    title, prefixed by a wider title above it ("Contract Value - Electrical").
    Returns (groups, bottom header row).
    """
    def caption_row(rr):
        """Short bold sub-captions under the header ("(City & Country)")."""
        bx = [b for b in sh.row_boxes(rr) if not sh.is_empty(b)]
        return bool(bx) and all(sh.bold(b) and len(sh.text(rr, b[1])) <= 40 and not _is_serial(sh.text(rr, b[1]))
                                for b in bx)

    bottom = r
    while bottom + 1 <= r + 2 and (_header_row(sh, bottom + 1) or caption_row(bottom + 1)):
        bottom += 1
    titled_left = min(c1 for c1, _, _ in groups)
    raw = []
    for b in sh.covering_boxes(bottom):
        if b[1] > sh.max_c:
            break
        own = sh.text(bottom, b[1])
        title = own
        # wider titles above (super-headers) that cover this box
        for rr in range(bottom - 1, r - 1, -1):
            ub = sh.box(rr, b[1])
            if ub[0] > rr or ub[1] > b[1] or ub[3] < b[3]:
                continue
            ut = sh.text(rr, ub[1])
            if not ut or ut == title:
                continue
            if not title:
                title = ut
            elif b[0] == bottom and ub[2] < bottom:
                title = f"{ut} {title}" if title.startswith("(") else f"{ut} - {title}"
                break
        raw.append((b[1], b[3], title))
    # drop untitled columns beyond the last title; merge runs of untitled columns
    while raw and not raw[-1][2]:
        raw.pop()
    out = []
    for c1, c2, t in raw:
        if out and not t and not out[-1][2]:
            out[-1] = (out[-1][0], c2, "")
        else:
            out.append((c1, c2, t))
    if not any(t for _, _, t in out):
        out = sorted(groups)
    return out, bottom


def _analyze_tables(sh: _Sheet, slots: dict, owned_rows: set):
    r = 1
    while r <= sh.max_r:
        hdr = _header_row(sh, r)
        if not hdr:
            r += 1
            continue
        groups, header_bottom = _extend_groups(sh, hdr, r)
        # rows of this table: until the next header row (or the end of the sheet)
        end = sh.max_r
        rr = header_bottom + 1
        while rr <= sh.max_r:
            if _header_row(sh, rr) and rr > header_bottom + 1:
                end = rr - 1
                break
            rr += 1
        body = list(range(header_bottom + 1, end + 1))
        if not body:
            r = header_bottom + 1
            continue

        def group_text(row, g):
            """Text in column group g on this row: every box starting inside the group's columns,
            including boxes merged down from rows above ("Key Position Holder" over its sub-rows)."""
            parts = []
            for b in sh.covering_boxes(row):
                if g[0] <= b[1] <= g[1]:
                    t = sh.text(row, b[1])
                    if t and t not in parts and not _is_sep(t):
                        parts.append(t)
            return " - ".join(parts)

        def own_box(row, g):
            b = sh.box(row, g[0])
            return b if g[0] <= b[1] <= g[1] and b[0] == row else None

        left_edge, right_edge = groups[0][0], groups[-1][1]
        titled = [g for g in groups if g[2]]

        def header_for(b):
            best, ov = "", 0
            for g in titled:
                o = min(g[1], b[3]) - max(g[0], b[1]) + 1
                if o > ov:
                    best, ov = g[2], o
            return best

        def blank_bordered_row(row):
            bxs = [b for b in sh.row_boxes(row) if left_edge <= b[1] <= right_edge]
            if not bxs or any(not sh.is_empty(b) for b in bxs):
                return None
            if any((row, c) in sh.values for c in range(left_edge, right_edge + 1)):
                return None
            bordered = [b for b in bxs if any(sh.borders(b).values())]
            return bxs if len(bordered) * 2 >= len(bxs) and len(bordered) >= 2 else None

        owned_rows.update(range(r, header_bottom + 1))
        above = [b for b in sh.row_boxes(r - 1) if not sh.is_empty(b)] if r > 1 else []
        if above and all((sh.bold(b) or sh.shaded(b)) for b in above) and any(b[3] > b[1] for b in above):
            owned_rows.add(r - 1)            # "Project Information | Contract Information" band
        # ── blank data grid (project list etc.): bordered empty rows right under the header ──
        first = header_bottom + 1
        sep = [b for b in sh.row_boxes(first) if left_edge <= b[1] <= right_edge]
        if len(sep) == 1 and sh.is_empty(sep[0]) and sep[0][3] - sep[0][1] >= (right_edge - left_edge) * 0.8:
            owned_rows.add(first)
            first += 1                       # a blank full-width band between header and rows
        if blank_bordered_row(first) and (blank_bordered_row(first + 1) or first + 1 > sh.max_r):
            row, n = first, 0
            while row <= sh.max_r + 60 and n < 60:
                bxs = blank_bordered_row(row)
                if not bxs:
                    break
                used_headers = set()
                for b in bxs:
                    h = header_for(b)
                    if h and h not in used_headers:      # unmerged rows: the first cell under each heading
                        used_headers.add(h)
                        slots.setdefault(_coord(b), {"label": _clean_label(h), "kind": "grid", "row": row, "span": b, "header_row": r})
                owned_rows.add(row)
                row, n = row + 1, n + 1
            owned_rows.update(range(r, header_bottom + 1))
            r = row
            continue

        # the questionnaire body: rows that keep to the table's columns
        group_starts = {g[0] for g in groups}

        def fits(row):
            for b in sh.row_boxes(row):
                if b[1] < left_edge or b[1] > right_edge:
                    if not sh.is_empty(b):
                        return False
                    continue
                if not sh.is_empty(b) and b[3] >= right_edge and b[1] <= left_edge + 1:
                    continue                                  # a full-width note / heading
            return True

        width = right_edge - left_edge + 1

        def crosses_columns(row):
            """Text stretching over several columns but not the full width: an instruction or the
            next part of the form, so the table has ended."""
            texts = [b for b in sh.row_boxes(row) if not sh.is_empty(b)]
            if len(texts) == 1 and (sh.bold(texts[0]) or sh.shaded(texts[0])) and texts[0][1] <= left_edge + 1:
                return False                              # a section heading inside the table
            for b in sh.row_boxes(row):
                if sh.is_empty(b):
                    continue
                inside = [g for g in groups if g[0] <= b[3] and g[1] >= b[1]]
                if len(inside) >= 2 and (min(b[3], right_edge) - max(b[1], left_edge) + 1) < 0.9 * width:
                    return True
            return False

        body = []
        for row in range(header_bottom + 1, end + 1):
            if not fits(row) or crosses_columns(row):
                break
            body.append(row)
        if not body:
            r = header_bottom + 1
            continue
        text_rows = [row for row in body if any(group_text(row, g) for g in groups)]
        if not text_rows:
            r = header_bottom + 1
            continue

        # ── questionnaire: which column groups hold the client's text, which are blank ──
        stats = []
        for g in groups:
            filled = sum(1 for row in text_rows if group_text(row, g))
            stats.append(filled / len(text_rows))
        label_idx = [i for i, s in enumerate(stats) if s > 0.15]
        if not label_idx:
            r = end + 1
            continue
        first_label = min(label_idx)
        answer_idx = [i for i, s in enumerate(stats) if s <= 0.15 and i > first_label]
        # serial-number columns are never answers
        answer_idx = [i for i in answer_idx if not all(_is_serial(group_text(row, groups[i])) or not group_text(row, groups[i]) for row in body) or groups[i][2]]
        if not answer_idx:
            r = end + 1
            continue
        docs = [i for i in answer_idx if DOC_HEADER_RE.search(groups[i][2] or "")]
        remarks = [i for i in answer_idx if REMARK_HEADER_RE.search(groups[i][2] or "") and i not in docs]
        primary = [i for i in answer_idx if i not in docs and i not in remarks]
        if not primary:
            primary, remarks = remarks[:1], remarks[1:]     # "Remarks" is the only answer column
        if not primary and docs:
            primary, docs = docs[:1], docs[1:]

        # boilerplate in label columns ("Provide the information" on every row) is not a label
        boiler = {}
        for i in label_idx:
            vals = [group_text(row, groups[i]) for row in text_rows if group_text(row, groups[i])]
            commons = {v for v in set(vals) if vals.count(v) >= max(3, len(vals) * 0.4)}
            boiler[i] = commons

        serial_cols = []
        for i in label_idx:
            vals = [group_text(row, groups[i]) for row in text_rows if group_text(row, groups[i])]
            if vals and sum(1 for v in vals if _is_serial(v)) >= 0.8 * len(vals):
                serial_cols.append(i)

        answer_cols = set()
        for i in primary + docs + remarks:
            answer_cols.update(range(groups[i][0], groups[i][1] + 1))
        stop_at = None
        for row in body:
            if any(c in answer_cols for (rr, c) in sh.values if rr == row and not _is_sep(sh.text(rr, c))):
                stop_at = row
                break
        if stop_at:
            body = [row for row in body if row < stop_at]
            end = stop_at - 1

        for row in body:
            texts = []
            for i in label_idx:
                t = group_text(row, groups[i])
                if i in serial_cols and _is_serial(t):
                    continue
                if t and t not in boiler[i] and t not in texts:
                    texts.append(t)
            owned_rows.add(row)                      # the table decides this row; the free pass stays out
            if not texts:
                continue
            # a section heading inside the table: one bold/shaded text, no serial, next row numbered
            row_serial = any(_is_serial(group_text(row, groups[i])) for i in serial_cols)
            own_texts = [b for b in sh.row_boxes(row) if not sh.is_empty(b)]
            if (not row_serial and serial_cols and len(own_texts) == 1 and sh.bold(own_texts[0])
                    and row + 1 <= end and any(_is_serial(group_text(row + 1, groups[i])) for i in serial_cols)):
                continue
            label = _clean_label(" - ".join(texts))
            for i in primary:
                b = own_box(row, groups[i])
                if not b or not sh.answer_like(b):
                    continue
                lab = label if len(primary) == 1 else f"{label} / {_clean_label(groups[i][2])}"
                slots.setdefault(_coord(b), {"label": lab, "kind": "text", "row": row, "span": b, "header_row": r})
            for i in docs:
                b = own_box(row, groups[i])
                if b and sh.answer_like(b):
                    slots.setdefault(_coord(b), {"label": f"{label} (documents attached)", "kind": "doc", "row": row, "span": b,
                                                 "header_row": r, "question": label})
            owned_rows.add(row)
        r = end + 1


# ───────────────────────── tick boxes and ☐ options ─────────────────────────

def _question_for_options(sh: _Sheet, rows: List[int], col: int) -> str:
    """The question a group of options answers: text left of the first option on its row, or the
    nearest text above the options (looking left of / at the option column)."""
    r0 = min(rows)
    left = [sh.text(r0, b[1]) for b in sh.covering_boxes(r0) if b[3] < col and not sh.is_empty(b)]
    left = [t for t in left if t and not _is_serial(t) and not _is_sep(t) and not YES_NO_RE.match(t)]
    if left:
        return _clean_label(max(left, key=len))
    for r in range(r0 - 1, max(0, r0 - 7), -1):
        cands = [sh.text(r, b[1]) for b in sh.covering_boxes(r) if not sh.is_empty(b) and b[1] <= col + 2]
        cands = [t for t in cands if t and not _is_serial(t) and not _is_sep(t) and not YES_NO_RE.match(t)
                 and not t[:1] in CHECKBOX_CHARS]
        if cands:
            return _clean_label(max(cands, key=len))
    return ""


def _analyze_options(sh: _Sheet, slots: dict, taken: set):
    # Yes / No tick boxes: a small bordered box right before (or after) the option word
    ticks = []
    for (r, c), cell in sh.values.items():
        t = sh.text(r, c)
        if not YES_NO_RE.match(t) or (r, c) in taken:
            continue
        for dc in (-1, -2, 1, 2):
            cc = c + dc
            if cc < 1:
                continue
            b = sh.box(r, cc)
            if (b[0], b[1]) == (r, c):
                continue
            if sh.tick_box(b):
                ticks.append((r, c, b, YES_NO_RE.match(t).group(1).strip().title(), t))
                break
    # group: same row, or same column within a few rows
    groups: List[list] = []
    for tk in sorted(ticks):
        for g in groups:
            same_row = any(tk[0] == o[0] for o in g)
            stacked = all(tk[1] == o[1] and 0 < tk[0] - o[0] <= 4 and o[3] != tk[3] for o in g) and \
                all(len({x[0] for x in g}) == len(g) for _ in [0])
            if same_row or stacked:
                g.append(tk)
                break
        else:
            groups.append([tk])
    for g in groups:
        q = _question_for_options(sh, [o[0] for o in g], min(o[2][1] for o in g))
        gid = f"{get_column_letter(g[0][2][1])}{g[0][2][0]}"
        for (r, c, b, word, full) in g:
            slots[_coord(b)] = {"label": f"{q} -> {word}" if q else word, "kind": "tick", "row": r,
                                "span": b, "group": gid, "option": _clean_label(full, 80), "question": q}
            taken.add((b[0], b[1]))

    # ☐ option lists: the option cell itself is the slot
    opts = sorted((r, c) for (r, c), cell in sh.values.items()
                  if sh.text(r, c)[:1] in CHECKBOX_CHARS and (r, c) not in taken)
    groups = []
    for (r, c) in opts:
        for g in groups:
            if g[-1][1] == c and r - g[-1][0] <= 2 or g[-1][0] == r:
                g.append((r, c))
                break
        else:
            groups.append([(r, c)])
    for g in groups:
        q = _question_for_options(sh, [o[0] for o in g], g[0][1])
        gid = f"{get_column_letter(g[0][1])}{g[0][0]}"
        for (r, c) in g:
            b = sh.box(r, c)
            option = _clean_label(sh.text(r, c).lstrip(CHECKBOX_CHARS + " "), 80)
            slots[_coord(b)] = {"label": f"{q} -> {option}" if q else option, "kind": "choice", "row": r,
                                "span": b, "group": gid, "option": option, "question": q,
                                "original": str(sh.values[(r, c)].value)}
            taken.add((r, c))


# ───────────────────────── label -> answer box (free layout) ─────────────────────────

def _header_above(sh: _Sheet, b, top_limit: int):
    """Short text above box b that starts in the same column (a column heading such as 'FY 2024-25').
    Returns (text, start column) or None."""
    for r in range(b[0] - 1, max(0, top_limit), -1):
        for hb in sh.row_boxes(r):
            if sh.is_empty(hb):
                continue
            if hb[1] <= b[3] and hb[3] >= b[1]:
                t = sh.text(hb[0], hb[1])
                overlap = min(hb[3], b[3]) - max(hb[1], b[1]) + 1
                if t and len(t) <= 50 and not _is_sep(t) and overlap >= 1 and hb[1] == b[1]:
                    return t
    return None


def _analyze_free(sh: _Sheet, slots: dict, owned_rows: set, taken: set):
    last_label_for_row = {}
    for r in range(1, sh.max_r + 1):
        if r in owned_rows:
            continue
        boxes = sh.row_boxes(r)
        if not boxes:
            continue
        texts = [b for b in boxes if not sh.is_empty(b) and (b[0], b[1]) not in taken]
        if not texts:
            continue
        # walk left to right: each label claims the answer box(es) after it
        i = 0
        while i < len(boxes):
            b = boxes[i]
            t = sh.text(b[0], b[1]) if not sh.is_empty(b) else ""
            if not t or _is_sep(t) or _is_serial(t) or (b[0], b[1]) in taken or t[:1] in CHECKBOX_CHARS \
                    or YES_NO_RE.match(t) and len(t) < 25:
                i += 1
                continue
            # boxes up to the next real text
            j = i + 1
            gap, saw_sep = [], False
            while j < len(boxes):
                nb = boxes[j]
                nt = sh.text(nb[0], nb[1]) if not sh.is_empty(nb) else ""
                if nt and not _is_sep(nt):
                    break
                if nt:
                    saw_sep = True
                else:
                    gap.append((nb, saw_sep))
                j += 1
            cands = [g for g, _ in gap if sh.answer_like(g) and (g[0], g[1]) not in taken]
            if j < len(boxes) and not saw_sep and cands and all(g[3] == g[1] and g[2] == g[0] for g in cands):
                cands = []                   # "Project Name | <value given by the client>"
            after_sep = [g for g, s in gap if s and (g[0], g[1]) not in taken and sh.is_empty(g)]
            label = _clean_label(t.lstrip(":- "))
            if t.lstrip().startswith(":") and r in last_label_for_row:
                label = f"{last_label_for_row[r]} - {label}"      # "for office purposes : location"
            if label.startswith("(") and label.endswith(")"):
                # a note under a label ("(if different from above)"): name the field it belongs to
                for rr in (r - 1, r - 2):
                    above = [sh.text(rr, x[1]) for x in sh.covering_boxes(rr)
                             if not sh.is_empty(x) and x[1] <= b[3] and x[3] >= b[1]] if rr >= 1 else []
                    above = [a for a in above if a and not _is_sep(a) and not _is_serial(a)]
                    if above:
                        label = f"{_clean_label(above[0])} {label}"
                        break
            if len(label) > 300 or sum(ch.isalpha() for ch in label) < 2:
                i = j
                continue
            # matrix row: several answer boxes, each under its own column heading
            headed = []
            matrix_cands = [g for g in cands if g[3] > g[1] or sum(1 for v in sh.borders(g).values() if v) >= 3]
            if len(matrix_cands) >= 2 and sum(ch.isalpha() for ch in label) >= 3:
                for g in matrix_cands:
                    h = _header_above(sh, g, r - 10)
                    if h:
                        headed.append((g, h))
                # every box must sit exactly under its own heading, or this is not a matrix row
                if len(headed) != len(matrix_cands) or len({h for _, h in headed}) != len(headed):
                    headed = []
            if len(headed) >= 2:
                for g, h in headed:
                    slots.setdefault(_coord(g), {"label": f"{label} / {_clean_label(h)}", "kind": "text", "row": r, "span": g})
            else:
                pick = None
                heading = sh.bold(b) and not saw_sep and not t.rstrip().endswith(":") and \
                    len([x for x in boxes if not sh.is_empty(x) and not _is_serial(sh.text(x[0], x[1]))]) == 1
                if heading:
                    cands = [g for g in cands if sum(1 for v in sh.borders(g).values() if v) >= 3]
                if after_sep:
                    pick = next((g for g in after_sep if sh.answer_like(g)), after_sep[0])
                elif cands:
                    # without a ":" the box must look like a field: merged, wide, or fully boxed
                    fieldish = [g for g in cands if g[3] > g[1] or g[2] > g[0] or sh.width_chars(g) >= 10
                                or sum(1 for v in sh.borders(g).values() if v) >= 3]
                    if fieldish:
                        pick = max(fieldish, key=lambda g: (sh.width_chars(g), -g[1]))
                if pick is not None:
                    slots.setdefault(_coord(pick), {"label": label, "kind": "text", "row": r, "span": pick})
            if r not in last_label_for_row:
                last_label_for_row[r] = label
            i = j


# ───────────────────────── public API ─────────────────────────

def analyze_sheet_layout(ws) -> Dict[str, dict]:
    """{"N16": {"label", "kind", "row", "span": (r1, c1, r2, c2), ...}} for one worksheet."""
    if getattr(ws, "sheet_state", "visible") != "visible":
        return {}
    sh = _Sheet(ws)
    if not sh.values:
        return {}
    slots: Dict[str, dict] = {}
    owned_rows: set = set()
    taken: set = set()
    _analyze_options(sh, slots, taken)
    for s in slots.values():
        owned_rows.discard(s["row"])
    _analyze_tables(sh, slots, owned_rows)
    for s in slots.values():
        if s["kind"] in ("tick", "choice"):
            owned_rows.add(s["row"])
    _analyze_free(sh, slots, owned_rows, taken)
    # never two slots inside one merged box, never a slot on a cell with text
    seen = set()
    for k in sorted(slots, key=lambda k: (slots[k]["row"], slots[k]["span"][1])):
        sp = slots[k]["span"]
        key = (sp[0], sp[1])
        if key in seen or (slots[k]["kind"] != "choice" and key in sh.values):
            slots.pop(k)
        else:
            seen.add(key)
    return slots


_CACHE: Dict[str, Dict[str, Dict[str, dict]]] = {}


def analyze_workbook_layout(file_bytes: bytes) -> Dict[str, Dict[str, dict]]:
    """analyze_sheet_layout for every visible sheet, cached per file content."""
    import openpyxl
    key = hashlib.sha1(file_bytes).hexdigest()
    if key in _CACHE:
        return _CACHE[key]
    wb = openpyxl.load_workbook(io.BytesIO(file_bytes))
    out = {}
    for ws in wb.worksheets:
        try:
            out[ws.title] = analyze_sheet_layout(ws)
        except Exception as e:                      # never break processing over layout hints
            print(f"[Layout] '{ws.title}': analysis failed ({e}); using the generic cell map")
            out[ws.title] = {}
    if len(_CACHE) > 20:
        _CACHE.clear()
    _CACHE[key] = out
    return out


def slot_hint_block(slots: Dict[str, dict], limit: int = 400) -> str:
    """Text appended to a sheet's cell map for the AI: where each answer goes."""
    if not slots:
        return ""
    lines = ["", "ANSWER SLOTS (from the form's own layout -- write each answer ONLY in its slot cell; "
                 "a cell not listed here must stay empty):"]
    ordered = sorted(slots.items(), key=lambda kv: (kv[1]["row"], kv[1]["span"][1]))
    tick_groups = {}
    for coord, s in ordered[:limit]:
        if s["kind"] == "tick":
            lines.append(f"  {coord} :: TICK BOX for '{s['option']}' (question: {s.get('question') or '?'}) -- "
                         f"return \"✓\" in exactly ONE tick box of group {s['group']}, leave the other empty")
        elif s["kind"] == "choice":
            lines.append(f"  {coord} :: OPTION '{s['option']}' (question: {s.get('question') or '?'}) -- "
                         f"to select it return \"☑\" for this cell; select at most ONE option of group {s['group']}")
        elif s["kind"] == "doc":
            lines.append(f"  {coord} :: {s['label']} -- documents column: \"Attached\" only if this question asks for a document")
        elif s["kind"] == "grid":
            lines.append(f"  {coord} :: table column '{s['label']}' (row {s['row']}) -- fill only from real project records")
        else:
            lines.append(f"  {coord} :: {s['label']}")
    if len(ordered) > limit:
        lines.append(f"  ... {len(ordered) - limit} more slots")
    return "\n".join(lines)


def is_tick_value(v) -> bool:
    s = str(v or "").strip().lower()
    return s in {"✓", "✔", "☑", "☒", "x", "tick", "true", "1", "selected", "checked"} or s[:1] in CHECKED_CHARS


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def option_target(slots: Dict[str, dict], coord: str, value) -> Optional[str]:
    """Which option box of coord's group a value selects, or None.

    A tick mark on an option box selects that option; a word ("Yes", "No", "Public") selects the
    option whose text it matches, wherever in the group it was aimed -- so "No" typed against
    the "Yes" box still ticks "No"."""
    s = slots.get(coord)
    if not s or s["kind"] not in ("tick", "choice"):
        return None
    group = [k for k, v in slots.items() if v.get("group") == s["group"]]
    if is_tick_value(value):
        return coord
    v = _norm(value)
    if not v:
        return None
    exact = [k for k in group if _norm(slots[k]["option"]) == v]
    if exact:
        return exact[0]
    word = v.split()[0]
    starts = [k for k in group if _norm(slots[k]["option"]).split()[:1] == [word]]
    if len(starts) == 1 and word in ("yes", "no", "na", "n"):
        return starts[0]
    contains = [k for k in group if v in _norm(slots[k]["option"]) or _norm(slots[k]["option"]) in v]
    return contains[0] if len(contains) == 1 else None


def option_groups(slots: Dict[str, dict]) -> Dict[str, dict]:
    """{group id: {"cells": [...], "question", "options": [...], "kind"}} for tick / choice groups."""
    out: Dict[str, dict] = {}
    for k, v in sorted(slots.items(), key=lambda kv: (kv[1]["row"], kv[1]["span"][1])):
        if v["kind"] not in ("tick", "choice"):
            continue
        g = out.setdefault(v["group"], {"cells": [], "question": v.get("question") or "", "options": [], "kind": v["kind"]})
        g["cells"].append(k)
        g["options"].append(v["option"])
    return out


def mark_value(slot: dict) -> str:
    if slot["kind"] == "tick":
        return "✓"
    orig = slot.get("original") or f"☐ {slot['option']}"
    return re.sub(f"^[\\s{CHECKBOX_CHARS}]*", "☑ ", orig, count=1)


DOC_VALUE_RE = re.compile(r"\b(attach|enclos|provided|submitted|yes|available)", re.I)


def normalize_fills_to_slots(sheet_name: str, fills: Dict[str, str], slots: Dict[str, dict],
                             keep: Optional[set] = None, strict: bool = True) -> Dict[str, str]:
    """Put every value on its answer slot, or drop it.

    - a value aimed inside a slot's merged box goes to the slot's top-left cell
    - a value on no slot is dropped (strict) -- it would land in a label, a criteria column or
      the margin
    - only one value per box; tick / choice groups get exactly one mark (✓ / ☑ in place), and a
      group with conflicting answers is left for the user
    - a "documents attached" slot only takes "Attached"
    keep: cells passed through untouched (project-table cells filled by their own logic).
    """
    if not slots:
        return fills
    keep = keep or set()
    by_cell = {}
    for coord, s in slots.items():
        r1, c1, r2, c2 = s["span"]
        for r in range(r1, r2 + 1):
            for c in range(c1, c2 + 1):
                by_cell[f"{get_column_letter(c)}{r}"] = coord
    out: Dict[str, str] = {}
    marks: Dict[str, set] = {}
    for addr, value in fills.items():
        if addr in keep and addr not in by_cell:
            out[addr] = value
            continue
        coord = by_cell.get(addr)
        if not coord:
            if strict:
                print(f"[Layout] '{sheet_name}'!{addr} is not an answer slot -> dropped ({str(value)[:40]!r})")
                continue
            out[addr] = value
            continue
        s = slots[coord]
        if s["kind"] in ("tick", "choice"):
            target = option_target(slots, coord, value)
            if target:
                marks.setdefault(s["group"], set()).add(target)
            continue
        if coord in out:
            print(f"[Layout] '{sheet_name}'!{addr} would overlap {coord} (already filled) -> dropped")
            continue
        if s["kind"] == "doc":
            if not DOC_VALUE_RE.search(str(value or "")):
                print(f"[Layout] '{sheet_name}'!{coord} is a documents column -> {str(value)[:30]!r} dropped")
                continue
            value = "Attached"
        out[coord] = value
    for gid, targets in marks.items():
        if len(targets) != 1:
            print(f"[Layout] '{sheet_name}' option group {gid}: {len(targets)} options marked -> left for review")
            continue
        t = next(iter(targets))
        out[t] = mark_value(slots[t])
    return details_and_documents(sheet_name, out, slots)


def details_and_documents(sheet_name: str, fills: Dict[str, str], slots: Dict[str, dict]) -> Dict[str, str]:
    """Answer columns hold the information asked for; "Attached" goes where a document is asked for.

    - a row's answer cell holding only "Attached" for a question that asks for information is
      wrong: the "Attached" moves to the row's documents column (if the question wants a document)
      and the answer cell is left for the company data / the user
    - a detail answer to a question that also wants a document marks the row's documents column
      "Attached", or -- with no documents column -- gets " (copy attached)" after the detail
    """
    out = dict(fills)
    doc_by_row = {}
    for k, s in slots.items():
        if s["kind"] == "doc":
            doc_by_row.setdefault((s["row"], s.get("header_row")), k)
    for coord, s in slots.items():
        if s["kind"] != "text" or coord not in out:
            continue
        detail, doc = question_wants(s["label"])
        doc_cell = doc_by_row.get((s["row"], s.get("header_row")))
        v = out[coord]
        if is_attached_value(v):
            if doc and not detail and doc_cell:
                out.setdefault(doc_cell, "Attached")      # a document-only row: mark its documents column too
            if detail:
                if doc and doc_cell:
                    out.setdefault(doc_cell, "Attached")
                if doc_cell or not doc:
                    print(f"[Docs] '{sheet_name}'!{coord} asks for information, not only a document -> 'Attached' removed")
                    del out[coord]
            continue
        if doc:
            if doc_cell:
                out.setdefault(doc_cell, "Attached")
            elif not re.search(r"\battach", str(v), re.I):
                out[coord] = f"{v} (copy attached)"
    return out
