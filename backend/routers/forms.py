from auth import require_user
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException, Form, BackgroundTasks
from typing import List, Optional
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from models.database import get_db, FilledForm
from openai import OpenAI
import openpyxl, io, os, json, re, base64, tempfile, subprocess, shutil
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from routers.project_files import read_excel_preview
from services.pq_rules import Facts, resolve_by_rules, contained_alias_match, turnover_for_year
from services.doc_attachments import asks_for_document
from services.form_layout import (analyze_sheet_layout, analyze_workbook_layout, slot_hint_block,
                                  normalize_fills_to_slots, option_target, mark_value, question_wants)

router = APIRouter()
UPLOAD_DIR = "uploads/forms"
OUTPUT_DIR = "uploads/outputs"
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)

openai_client = OpenAI(
    api_key=os.getenv("OPENAI_API_KEY"),
    # FIX (live bug -- every single AI call was 404ing): GitHub Models (the
    # original free provider this app was built on) was fully retired by
    # GitHub on 2026-07-30 -- not just moved, permanently shut down. Switched
    # to Google's Gemini API via its OpenAI-compatible endpoint instead: same
    # `openai` SDK calling convention (so none of the prompt/parsing code
    # needed to change), a genuinely free tier (no card required), and a much
    # higher free quota (1,500 req/day vs GitHub Models' old 50/day).
    base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
    timeout=120.0,  # 2 min per API call
)
VISION_MODEL = "gemini-3.5-flash"
MINI_MODEL = "gemini-3.5-flash-lite"  # cheaper/faster text-only model for classification-style calls

# â”€â”€ Prompts â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

FILL_SYSTEM_PROMPT = """You are an expert form filler working for HTL Aircon Pvt Ltd, a MEP contractor.

You are filling ONE SPECIFIC SHEET from a multi-sheet Excel Pre-Qualification form. Stay focused only on this sheet — do not invent data for sheets you cannot see.

You will receive:
1. An image of this one Excel sheet (exactly as a human would see it)
2. A cell map for THIS SHEET ONLY — every cell shown as [COORD]='value', [COORD]=EMPTY, or [COORD]='--- Section: <Name> ---'
3. HTL Aircon's company data (Structured as a JSON object grouped by categories like "General", "Financials", etc.)

Your task — act like a human filling this one tab:
- Look at the image and the '--- Section: ... ---' markers in the cell map to understand which section you are in (e.g. Financial Info, General Info).
- Use this section context to navigate the structured JSON COMPANY DATA. For example, if you are in a "Financial" section, prioritize looking inside the "Financials" category of the JSON and match the correct Fiscal Year.
- Information first: whenever a question asks for any information (a name, address, number, year, figure, details, yes/no), fill that information from the company data -- even if the sheet's title or a column heading mentions documents.
- Output only "Attached" when the question asks for nothing but a document (e.g. 'HSE Policy', 'Organisation chart', 'Attach ISO certificate'). If it asks for both (e.g. 'PAN No. (enclose photo copy)'), give the information; the document is attached automatically.
- In a "documents attached" column write "Attached" only for a question that asks for a document.
- Use the cell map to find the EXACT coordinates of each empty answer cell ON THIS SHEET
- Match each empty answer cell to what it's asking using visual context. Pay close attention to headings followed by sub-headings/sub-rows — each sub-row is usually a distinct field that needs its own value (e.g. a "Annual Turnover" heading with sub-rows "FY 2022-23", "FY 2023-24", "FY 2024-25" each need their own figure; a "Contact Details" heading with sub-rows "Name", "Designation", "Phone" each need a different value).
- Fill each matched cell with the correct value from company data

Return ONLY a JSON object: {"D6": "HTL Aircon Pvt Ltd", "D8": "1996", ...}

ANSWER SLOTS: when the cell map ends with an "ANSWER SLOTS" list, it was read from the form's own
layout (answer columns, underlined / boxed answer lines, column headings, tick boxes). It is the
complete list of cells you may write to, each with the question it answers:
- Write each answer ONLY into its listed slot cell. Any other cell must stay empty -- a value
  anywhere else is discarded.
- One value per slot. For "<question> / <column heading>" slots (years, equipment columns), give
  each column its own value.
- TICK BOX slots: return "✓" in exactly one box of the group (e.g. the "Yes" box), nothing in the others.
- OPTION slots (☐ lists): return "☑" for the single option that applies.
- "documents attached" slots: only "Attached", and only when that document is being provided.
- Table-column slots belong to project tables; leave them empty unless the cell map says otherwise.

Rules:
- Cell addresses must be exact (e.g. "D6") — get them from the cell map, not the image
- Be smart about matching: "Name of the firm" = Company Name, "GST No" = GSTIN, etc.
- For sub-rows under a heading, fill each sub-row's own adjacent cell — never repeat the same value into every sub-row unless they're genuinely asking for the same thing
- Cells belonging to a repeating list of DIFFERENT past projects or DIFFERENT past clients (e.g. "Client Reference -1", "-2", "-3" or a numbered project history table) are handled by a separate picker UI, not by you. If the cell map marks such rows as "(Reserved for project/reference picker)" leave them alone — do not guess a value for them, and never repeat one single company fact (like our own contact person) across what are clearly slots for several different external clients/projects.
- Skip cells where you have no matching data for THIS sheet — do not guess or fabricate
- Do NOT fill section headers, serial numbers, or label cells
- Do NOT fill cells that are clearly informational text, instructions, or declarations with no blank to answer
- Return ONLY the JSON, no markdown, no explanation"""

# FIX (P1 -- 50 req/day quota risk): this used to be three separate GPT-4o-mini
# calls per sheet (classify, column-policy, table-detect). GitHub Models' free
# tier caps at 50 requests/day, so a single multi-sheet form (e.g. 13 tabs)
# could burn the *entire* daily quota on classification alone, before a single
# vision-fill call ever ran. Combining all three questions into one call per
# sheet cuts that to a flat 1 call/sheet regardless of how many of the three
# questions are actually relevant.
SHEET_ANALYSIS_PROMPT = """You are analyzing ONE sheet/tab from a multi-sheet Excel Pre-Qualification form for HTL Aircon Pvt Ltd, a MEP contractor.

The sheet name is: "{sheet_name}"

Below is the cell map for JUST this sheet:
{cell_map}

Answer THREE questions about this sheet and return a single JSON object.

1. "classification": either
   - "FILLABLE" — it has labelled fields/questions (with or without sub-headings) that need
     company data filled into adjacent/nearby empty cells. This includes a heading followed
     by sub-fields (e.g. "Annual Turnover" as heading, then "2022-23", "2023-24" as sub-rows
     each needing a value).
   - "INFO_ONLY" — pure instructional text, a cover letter, declaration, index/table of
     contents, terms & conditions, or auto-calculated/summary sheet with no genuine blank
     answer cells belonging to HTL.

2. "columns": some forms reserve specific columns for the client's internal use only (e.g.
   "remarks by evaluator", "docs verified", "internal use only") versus columns meant for us
   (the vendor) to fill. Look at the header rows (usually row 1 to 5). If there's no clear
   distinction, or all columns seem fillable, return empty lists for both:
   {{"fillable_columns": ["B", "D"], "reserved_columns": ["E", "F", "G"]}}

3. "project_tables": does this sheet contain one OR MORE repeating tables where each row represents ONE
   PROJECT (a list of client engagements/jobs)? Two distinct kinds:
   - TYPE "project_reference": each row asks for CLIENT CONTACT/REFERENCE details tied to a
     past project — client name, contact person, designation, phone, email — used so a
     reviewer can call a past client for a reference.
   - TYPE "project_details": each row asks for PROJECT-level facts — project name, location,
     client name, area, contract value/amount, start/completion dates, scope of work. If the
     table asks for project value, scope, duration, or area, classify as "project_details"
     even if it ALSO asks for a client contact person.
   The form might use different terminology instead of "Projects" or "References" — look for
   headers or preceding text like "Major work done", "Ongoing projects", "Projects completed",
   "Past performance", "Experience Record". If it asks for "Project Cost", "Duration of
   Project", "Scope of Work", "Location", "Client Name", treat it as a project table
   regardless of the exact heading. A genuine project table has MULTIPLE distinct value
   columns/fields per row (e.g. project name AND client AND value AND date together) that
   repeat identically across rows. A consecutive numbered column (e.g. [A6]='1', [A7]='2') is
   NOT on its own evidence of a project table — a plain numbered list of unrelated single-fact
   questions (like a "GENERAL INFORMATION" section numbering "1. Name of the firm", "2.
   Registration No.", "3. Year of Establishment") uses the exact same numbering pattern but is
   NOT a project table; each such row asks a different, unrelated single question with exactly
   ONE answer cell, not a repeating set of project fields. Only classify as a project table when
   the numbered rows also share the same repeating column structure asking for the same kind of
   project/client facts. Also scan nearby text for an explicit max row count instruction (e.g.
   "list only 10 projects at max", "top 5 projects", "maximum 3 references") — extract that
   number if present, else null. A sheet often stacks SEVERAL project tables one under another, each with its own heading
   (e.g. "Details of Work completed ... in the last five years" followed further down by
   "Details of Current Work in Progress"). Return ONE object per table, in top-to-bottom order,
   each with its own heading, start_row and mapping. For each table also return:
   - "status_filter": "Completed" if the heading is about completed / past / last-N-years work,
     "Ongoing" if it is about current / in-progress / ongoing work, else null.
   - "sector_hint": the project category the heading asks for (e.g. "Hospitality", "Hospital",
     "Data Centre", "Residential", "Industrial") or null when it asks for all kinds of project.
   - "scope_hint": the work scope the heading asks for (e.g. "MEP", "HVAC", "Electrical") or null.
   - "years_back": the number N when the heading limits work to "the last N years", else null.
   - "amount_unit": the unit the contract value column asks for: "cr" (INR Crore), "lakh", "inr"
     (plain rupees) or "million" - read it from that column's header; null if unclear.
   If the sheet has no project table return an empty list.

Return ONLY this JSON object, no markdown, no explanation:
{{
  "classification": "FILLABLE",
  "columns": {{"fillable_columns": [], "reserved_columns": []}},
  "project_tables": [{{
    "is_project_table": true,
    "table_type": "project_details",
    "subheading": "The exact heading text found (e.g. 'Major work done'), or null",
    "status_filter": "Completed",
    "sector_hint": null,
    "scope_hint": "MEP",
    "years_back": 5,
    "amount_unit": "cr",
    "start_row": 7,
    "max_rows": 10,
    "mapping": {{
      "project_name": "D", "client_name": "E", "project_type": "F", "location": "G",
      "main_contractor": "H", "scope_of_work": "I", "area_sqft": "J",
      "amount": "K", "start_date": "L", "completion_date": "M", "contact_name": "N",
      "contact_designation": "O", "contact_phone": "P", "contact_email": "Q"
    }}
  }}]
}}
Only include mapping keys for columns that actually exist as headers in this sheet — do not
invent columns. Map any column asking for "Scope of Work" to the "scope_of_work" key, "Type of Project" (hotel, residential, commercial...) to "project_type", and "Main Contractor" to "main_contractor". A "Client" column maps to "client_name".

CELL MAP:
{cell_map}
"""


def _clean(val) -> str:
    if val is None: return ""
    s = str(val).strip().replace('\n', ' ').replace('\t', ' ')
    return re.sub(r'\s+', ' ', s)[:100]


def _merge_continuation_cells(ws) -> set:
    """
    Returns the set of (row, col) tuples that are NON-ANCHOR continuations of a merged
    cell range (e.g. for a B8:C8 merge, this returns {(8, 3)} for C8, but not B8).

    FIX (P0 -- silent label corruption): these cells must never be treated as a real,
    independent, fillable cell. openpyxl reports their .value as always None, which
    previously made build_sheet_cell_map mark them "[COORD]=EMPTY" -- a completely
    reasonable-looking fill target to both Pass 1 (fuzzy alias match) and GPT-4o
    vision. But write_filled_excel_multi's merge-handling logic redirects any write
    aimed at one of these cells to the merge's TOP-LEFT ANCHOR -- which is exactly
    where the field's own label text lives. The result: filling what looks like a
    normal blank answer cell silently overwrites and destroys the form's own label
    (e.g. writing "1996" into what looked like an empty cell next to "Year of
    Establishment" actually replaced the words "Year of Establishment" with "1996").
    Excluding these coordinates from the cell map entirely means neither Pass 1 nor
    vision will ever propose filling them in the first place.
    """
    continuations = set()
    for merged_range in ws.merged_cells.ranges:
        min_col, min_row, max_col, max_row = merged_range.bounds
        for r in range(min_row, max_row + 1):
            for c in range(min_col, max_col + 1):
                if (r, c) != (min_row, min_col):
                    continuations.add((r, c))
    return continuations


def _print_area_bounds(ws):
    """
    Returns (min_row, min_col, max_row, max_col) for the sheet's own defined
    print area, or None if it has none / it can't be parsed.

    FIX (P0 -- duplicate answers written into cells that were never meant to
    hold one): a form template can have stray extra blank columns sitting
    right next to the real answer column (e.g. a leftover draft column, or
    padding) that the template's own author explicitly excluded from
    print_area when they set it up. Pass 1 (deterministic matching) usually
    lands correctly in the real answer column since it's the FIRST empty
    cell found scanning outward, but GPT-4o vision looks at the rendered
    image and cell map together and, seeing another nearby EMPTY cell for
    the same visible field, would reasonably (if wrongly) fill that one too
    -- producing two slightly different values for what's really one
    answer. The template's own print_area is a strong, unambiguous signal
    for "this is the real submitted content" that was already sitting in
    the file, unused. Cells outside it are excluded from being offered as
    fillable at all.
    """
    from openpyxl.utils.cell import range_boundaries
    pa = getattr(ws, "print_area", None)
    if not pa:
        return None
    try:
        first_range = str(pa).split(',')[0].strip()
        if '!' in first_range:
            first_range = first_range.split('!', 1)[1]
        first_range = first_range.replace('$', '')
        min_col, min_row, max_col, max_row = range_boundaries(first_range)
        if None in (min_col, min_row, max_col, max_row):
            return None
        return (min_row, min_col, max_row, max_col)
    except Exception:
        return None


def _serial_number_columns(filled_cells: dict) -> set:
    """
    Detects columns that are pure sequential serial-number/index columns
    (e.g. column A holding 1, 2, 3, 4, 5... to mark numbered sections) so
    their EMPTY cells never get offered up as fillable answer slots.

    FIX (P0 -- real data written into an index column): the row-context
    matching used for Pass 1 doesn't care which column an empty cell sits
    in -- it just sees "this row's text says Mobile No." and fuzzy-matches
    that against any empty cell in the row, including the index/serial
    column itself if that happens to be blank on this particular sub-row.
    That silently overwrote what should stay a plain row number with real
    company data (e.g. a phone number landing in the "Sr. No." column).
    """
    by_col: dict = {}
    for (r, c), val in filled_cells.items():
        by_col.setdefault(c, []).append((r, val))

    serial_cols = set()
    for c, entries in by_col.items():
        if len(entries) < 3:
            continue
        entries.sort()
        nums = []
        ok = True
        for r, val in entries:
            if re.fullmatch(r'\d{1,3}', val.strip()):
                nums.append(int(val))
            else:
                ok = False
                break
        if ok and nums == sorted(nums) and len(set(nums)) == len(nums) and (nums[-1] - nums[0]) < len(nums) * 3:
            serial_cols.add(c)
    return serial_cols


# ──── Response-column guard ────
# Many forms are a table with a header row such as
#   "Sr. No. | Company Name | Criteria | Bidder's Response"
# where the client leaves some cells of the label columns blank (e.g. "Criteria" is empty for
# the first section). Those blanks sit right next to the question, so they looked like answer
# slots and values landed in "Criteria" instead of "Bidder's Response". When a header row names
# exactly one response-style column, every blank cell under the other headed columns of that
# table is left alone, and anything aimed at one is moved to the response cell of the same row.
_RESPONSE_HEADER_RE = re.compile(
    r"respon|repl(?:y|ies)|answer|complian|confirm|remark|comment|"
    r"to be (?:filled|furnished|provided|submitted)|(?:filled|furnished|provided|submitted) by|"
    r"bidder|tenderer|(?:vendor|contractor|supplier)'?s?\s*(?:input|detail|data|info)|your (?:input|detail|data|info)",
    re.I,
)


def response_column_regions(ws) -> list[dict]:
    """Tables on the sheet whose header row names one response column.

    Returns [{"header_row", "end_row", "response_col", "response_span", "blocked"}], where
    `blocked` is the set of (row, col) blank cells left of the response column.
    A table runs from its header row down to the next row that looks like another table's
    header (three or more short labels), or to the end of the sheet.
    """
    spans = {}
    continuation = set()
    for mr in ws.merged_cells.ranges:
        min_col, min_row, max_col, max_row = mr.bounds
        spans[(min_row, min_col)] = (min_col, max_col)
        for r in range(min_row, max_row + 1):
            for c in range(min_col, max_col + 1):
                if (r, c) != (min_row, min_col):
                    continuation.add((r, c))

    rows = {}
    for row in ws.iter_rows():
        for cell in row:
            if cell.value is not None and str(cell.value).strip():
                rows.setdefault(cell.row, []).append((cell.column, str(cell.value).strip()))
    if not rows:
        return []

    def short_labels(r):
        return [(c, t) for c, t in rows.get(r, [])
                if len(t) <= 60 and not re.fullmatch(r"[\d.\s]+", t)]

    def header_info(r):
        cells = rows.get(r, [])
        short = short_labels(r)
        if len(short) < 2 or len(short) != len(cells):
            return None
        resp = [(c, t) for c, t in short if _RESPONSE_HEADER_RE.search(t)]
        if len(resp) != 1:
            return None
        rc = resp[0][0]
        if not any(c < rc for c, _ in short):          # the response column sits right of the labels
            return None
        return rc, short

    last_row = max(rows)
    regions = []
    sorted_rows = sorted(rows)
    i = 0
    while i < len(sorted_rows):
        r = sorted_rows[i]
        info = header_info(r)
        if not info:
            i += 1
            continue
        rc, short = info
        rspan = spans.get((r, rc), (rc, rc))
        # Everything left of the response column is the client's label area (serial no., item,
        # criteria ...), headed or not.
        label_cols = set(range(1, rspan[0]))
        header_bottom = r
        for mr in ws.merged_cells.ranges:                 # header cells merged down (e.g. B3:B4)
            _, m_top, _, m_bottom = mr.bounds
            if m_top == r and m_bottom > header_bottom:
                header_bottom = m_bottom

        end = last_row
        j = i + 1
        while j < len(sorted_rows):
            nr = sorted_rows[j]
            if nr > header_bottom and (header_info(nr) or len(short_labels(nr)) >= 3 and len(short_labels(nr)) == len(rows[nr])):
                end = nr - 1
                break
            j += 1
        blocked = set()
        for rr in range(header_bottom + 1, end + 1):
            for c in label_cols:
                if (rr, c) in continuation:
                    continue
                v = ws.cell(rr, c).value
                if v is None or str(v).strip() == "":
                    blocked.add((rr, c))
        regions.append({"header_row": r, "end_row": end, "response_col": rspan[0],
                        "response_span": rspan, "blocked": blocked})
        i = j
    return regions


def remap_to_response_column(ws, fills: dict, regions: list | None = None, moves: list | None = None) -> dict:
    """Move values aimed at a blocked label-column cell to the response cell of the same row.

    `fills` is {"D5": value}. A value is moved only when the response cell is blank in the form
    and not already being filled; otherwise it is dropped, so a label column stays as the
    client left it.
    """
    from openpyxl.utils import get_column_letter, column_index_from_string
    regions = response_column_regions(ws) if regions is None else regions
    if not regions:
        return fills
    blocked = {}
    for reg in regions:
        for rc in reg["blocked"]:
            blocked[rc] = reg["response_col"]
    out = {}
    moved = []
    for addr, value in fills.items():
        m = re.match(r"^([A-Z]{1,3})(\d+)$", addr)
        if not m:
            out[addr] = value
            continue
        r, c = int(m.group(2)), column_index_from_string(m.group(1))
        if (r, c) not in blocked:
            out[addr] = value
            continue
        target = f"{get_column_letter(blocked[(r, c)])}{r}"
        moved.append((addr, target))
    for addr, target in moved:
        tv = ws[target].value
        if target in out or target in fills or (tv is not None and str(tv).strip()):
            print(f"[ColumnGuard] '{ws.title}'!{addr} is a label column -> dropped (response cell {target} already has a value)")
            continue
        out[target] = fills[addr]
        if moves is not None:
            moves.append((addr, target))
        print(f"[ColumnGuard] '{ws.title}'!{addr} is a label column -> moved to response cell {target}")
    return out


_SEPARATOR_RE = re.compile(r"^\s*[:：]+\s*$")  # a cell holding only ":" between a question and its answer
_SERIAL_MARK_RE = re.compile(r"^\s*(\d+(\.\d+)*\.?|[A-Za-z][.)]?|\(?[ivxIVX]+[.)]?|\([a-zA-Z0-9]+\))\s*$")


def build_sheet_cell_map(ws, ws_formulas=None) -> tuple[str, set[str]]:
    """Build a compact cell map for a single worksheet, only including cells with values and adjacent empty cells.
    Returns (cell_map_str, protected_cells_set)."""
    filled_cells = {}
    protected_cells = set()
    real_max_r = 0
    real_max_c = 0
    merge_continuations = _merge_continuation_cells(ws)
    print_bounds = _print_area_bounds(ws)

    if ws_formulas:
        for v_row, f_row in zip(ws.iter_rows(), ws_formulas.iter_rows()):
            for v_cell, f_cell in zip(v_row, f_row):
                if f_cell.data_type == 'f':
                    protected_cells.add(v_cell.coordinate)
                if v_cell.value is not None:
                    real_max_r = max(real_max_r, v_cell.row)
                    real_max_c = max(real_max_c, v_cell.column)
                    filled_cells[(v_cell.row, v_cell.column)] = _clean(v_cell.value)
    else:
        for row in ws.iter_rows():
            for cell in row:
                if cell.value is not None:
                    real_max_r = max(real_max_r, cell.row)
                    real_max_c = max(real_max_c, cell.column)
                    filled_cells[(cell.row, cell.column)] = _clean(cell.value)
                
    if not filled_cells:
        return "", protected_cells
        
    if ws.max_row > real_max_r or ws.max_column > real_max_c:
        print(f"[TRIM] '{ws.title}': reported {ws.max_row}x{ws.max_column}, using real {real_max_r}x{real_max_c}")
        
    max_r = min(ws.max_row, real_max_r + 2)
    max_c = min(ws.max_column, real_max_c + 2)

    serial_cols = _serial_number_columns(filled_cells)
    # The form's own layout decides which blank cells are answer boxes (services/form_layout.py).
    # When it finds them, ONLY those are shown as EMPTY -- not every blank cell near some text,
    # which on fine-grid forms offered 5-40 cells per question and let answers land in labels,
    # criteria columns or the margin. Sheets it can't read keep the neighbourhood rule below.
    try:
        layout_slots = analyze_sheet_layout(ws)
    except Exception as e:
        print(f"[WARN] Layout analysis failed for '{ws.title}': {e}")
        layout_slots = {}
    try:
        label_col_blanks = set().union(*[reg["blocked"] for reg in response_column_regions(ws)])
    except Exception as e:
        print(f"[WARN] Response-column detection failed for '{ws.title}': {e}")
        label_col_blanks = set()

    # Detect horizontal merged cells as potential section headers
    section_headers = {}
    for merged_range in ws.merged_cells.ranges:
        min_col, min_row, max_col, max_row = merged_range.bounds
        if max_col > min_col and max_row == min_row: # Horizontal merge
            if (min_row, min_col) in filled_cells:
                text_val = filled_cells[(min_row, min_col)]
                if len(text_val) < 150:
                    section_headers[(min_row, min_col)] = text_val

    # Rows laid out as  question | ":" | answer  (e.g. C16 "Full Company Name", M16 ":", N16:BC16 the
    # answer box): the answer goes only in the first blank cell after each ":". The blank cells under the
    # question's own text (D16..L16) or before it (B16) are not answer boxes; treating them as such filled
    # every answer twice and asked for the same question again on the Review step.
    separator_rows = {}
    for (r, c), text in filled_cells.items():
        if _SEPARATOR_RE.match(text or ""):
            separator_rows.setdefault(r, []).append(c)
    answer_after_separator = set()
    for r, seps in separator_rows.items():
        for c in seps:
            nc = c + 1
            while nc <= max_c and (r, nc) in merge_continuations:
                nc += 1
            if nc <= max_c and (r, nc) not in filled_cells:
                answer_after_separator.add((r, nc))

    # In such a ":" form, a row holding only a serial marker and a heading ("1." "Administrative
    # Information", "A" "General Information") is a heading: the blanks next to it are not answer boxes.
    heading_rows = set()
    if len(separator_rows) >= 5:
        texts_by_row = {}
        for (r, c), text in filled_cells.items():
            texts_by_row.setdefault(r, []).append((c, text))
        for r, texts in texts_by_row.items():
            if r in separator_rows or len(texts) != 2:
                continue
            (_, first), (_, second) = sorted(texts)
            if _SERIAL_MARK_RE.match(first or "") and len(re.sub(r"[^A-Za-z]", "", second or "")) >= 3:
                heading_rows.add(r)

    relevant_empty = set()
    if layout_slots:
        for s in layout_slots.values():
            if s["kind"] in ("text", "doc", "grid", "tick"):
                relevant_empty.add((s["span"][0], s["span"][1]))
    for (r, c) in ([] if layout_slots else filled_cells.keys()):
        for dr in range(-2, 3):
            for dc in range(-2, 3):
                nr, nc = r + dr, c + dc
                if 1 <= nr <= max_r and 1 <= nc <= max_c:
                    # FIX: never surface a merge-continuation cell, a cell
                    # outside the sheet's own print area, or a cell in a
                    # detected serial-number column as "EMPTY" -- see the
                    # docstrings on _merge_continuation_cells,
                    # _print_area_bounds, and _serial_number_columns above.
                    if (nr, nc) in filled_cells or (nr, nc) in merge_continuations:
                        continue
                    if print_bounds and not (print_bounds[0] <= nr <= print_bounds[2] and print_bounds[1] <= nc <= print_bounds[3]):
                        continue
                    if nc in serial_cols:
                        continue
                    if (nr, nc) in label_col_blanks:     # blank on purpose: see response_column_regions
                        continue
                    if nr in separator_rows and (nr, nc) not in answer_after_separator:
                        continue                         # question | ":" | answer row: see above
                    if nr in heading_rows:
                        continue                         # a numbered heading row: see above
                    relevant_empty.add((nr, nc))
    # The answer box after a ":" can sit further right than the two-cell neighbourhood above reaches.
    for (nr, nc) in ([] if layout_slots else answer_after_separator):
        if print_bounds and not (print_bounds[0] <= nr <= print_bounds[2] and print_bounds[1] <= nc <= print_bounds[3]):
            continue
        relevant_empty.add((nr, nc))
                        
    rows_to_output = set(r for r, c in filled_cells.keys()) | set(r for r, c in relevant_empty)
    
    lines = []
    for r in sorted(list(rows_to_output)):
        cols_in_row = set(c for r_f, c in filled_cells.keys() if r_f == r) | \
                      set(c for r_e, c in relevant_empty if r_e == r)
        if not cols_in_row:
            continue
            
        parts = []
        for c in sorted(list(cols_in_row)):
            cell = ws.cell(row=r, column=c)
            coord = cell.coordinate
            if (r, c) in section_headers:
                parts.append(f"[{coord}]='--- Section: {section_headers[(r, c)]} ---'")
            elif (r, c) in filled_cells:
                parts.append(f"[{coord}]='{filled_cells[(r, c)]}'")
            else:
                parts.append(f"[{coord}]=EMPTY")
        lines.append(" ".join(parts))
        
    return "\n".join(lines), protected_cells


# ──── Deterministic vertical-block repeating-table detector (no AI call needed) ────

FIELD_KEYWORDS = {
    "client_name": ["client name", "client referance", "client reference", "client/pmc", "customer name", "end user", "client"],
    "project_name": ["project name", "name of project"],
    "location": ["location"],
    "area_sqft": ["area (sqft)", "area sqft", "area", "size", "sq. ft", "sqft", "sq.ft", "built-up", "built up"],
    "amount": ["project cost", "contract price", "contract sum", "contract value", "project value", "value in lacs", "value"],
    "duration": ["duration"],
    "scope_of_work": ["scope of work", "scope of works", "scope"],
    "contact_name": ["contact person name", "concern person", "contact person"],
    "contact_designation": ["designation"],
    "contact_phone": ["contact details", "contact no", "phone", "mobile"],
    "contact_email": ["email"],
    "start_date": ["start date", "period from", "commencement", "date of start"],
    "completion_date": ["completion date", "end date", "proposed end", "period to", "date of completion"],
    "project_type": ["type of project", "project type"],
    "main_contractor": ["main contractor", "contractor"],
}


def _guess_field_key(sub_label: str):
    low = sub_label.lower()
    for key, kws in FIELD_KEYWORDS.items():
        for kw in kws:
            if kw in low:
                return key
    return None


def find_field_value_in_record(rec_data: dict, field_key: str, column_labels: dict | None = None) -> str | None:
    """
    Given one imported project-data row (rec_data: {normalized_column_key: value})
    find the value for a canonical field like "contact_name" or "project_name",
    even when the source spreadsheet's own column header uses completely
    different wording (real imports are inconsistent -- "Client" vs "Client
    Name" vs "NAME OF CLIENT" vs "Party Name", or a single merged column like
    "Contact reference (Name / Organisation / Email ID / Phone Number)").

    FIX (P0 -- project-detail table cells silently staying blank): the
    previous version matched a short hardcoded keyword list as a plain
    substring against the normalized snake_case column KEY (e.g. "client" in
    "client_name"), and for several fields -- client_name, project_name,
    contact_name, contact_designation, contact_phone, contact_email -- there
    was no keyword list at all, so it fell back to literally requiring the
    key to contain the field name itself (e.g. "client_name" in "client_name")
    -- which only matches a source column already named almost exactly that.
    Any other real-world header ("Client", "Customer", "NAME OF CLIENT")
    silently produced no value, even though a project WAS selected and DID
    have the data. This scores every column's REAL display label (via
    `column_labels`, sourced from ProjectDataColumn -- falls back to a
    prettified version of the key if not available) against the field's known
    phrasings (FIELD_KEYWORDS) with the same fuzzy matcher used everywhere
    else in this codebase, instead of requiring an exact substring hit.
    """
    try:
        from rapidfuzz import fuzz
    except ImportError:
        fuzz = None

    if field_key.startswith("col:"):
        keywords = [field_key[4:]]                  # a form column title ("Type of Facility")
    else:
        keywords = FIELD_KEYWORDS.get(field_key, [field_key.replace("_", " ")])

    def norm(s):
        return re.sub(r'[^a-z0-9]+', ' ', str(s or '').lower()).strip()

    normalized_keywords = [norm(kw) for kw in keywords]

    # FIX (P0 -- wrong data written to a real cell): a merged source column
    # like "Location/Area (sq.ft)" fuzzy-matches the "location" keyword
    # perfectly well (it literally contains the word "Location"), but its
    # actual value is a bare number ("900.0") -- an area figure, not a place
    # name. Text-shaped fields should never accept a purely numeric value;
    # if this is the only candidate, better to leave the cell blank (or fall
    # through to the duration-from-dates fallback below) than silently write
    # a square-footage number into a "Location" cell.
    TEXT_ONLY_FIELDS = {"location", "client_name", "project_name", "scope_of_work", "contact_name", "contact_designation"}
    NUMERIC_RE = re.compile(r'^[\s\d.,]+$')

    def is_purely_numeric(v: str) -> bool:
        return bool(NUMERIC_RE.match(v.strip())) and any(c.isdigit() for c in v)

    best_value, best_score, second_best_score = None, 0, 0
    for col_key, value in (rec_data or {}).items():
        if not value or not isinstance(value, str) or not value.strip():
            continue
        if field_key in TEXT_ONLY_FIELDS and is_purely_numeric(value):
            continue
        label = (column_labels or {}).get(col_key) or col_key.replace('_', ' ')
        candidate = norm(label)
        if not candidate:
            continue

        if fuzz:
            score = max(fuzz.token_set_ratio(kw, candidate) for kw in normalized_keywords)
        else:
            score = 100 if any(kw in candidate or candidate in kw for kw in normalized_keywords) else 0

        # Length-aware guard (same pattern as _match_company_context_value):
        # short candidate labels (<=2 tokens, e.g. "Project Name") are exactly
        # where token_set_ratio breaks down -- a keyword phrase sharing just
        # ONE generic word ("project value" vs "project name" scores 80) can
        # still clear a flat threshold, so short candidates require a
        # near-exact match instead of a merely-similar one.
        candidate_tokens = candidate.split()
        required = 92 if len(candidate_tokens) <= 2 else 82

        if score >= required:
            value_clean = value.strip()
            if score > best_score:
                second_best_score = best_score
                best_score = score
                best_value = value_clean
            elif score > second_best_score and value_clean != best_value:
                second_best_score = score

    # Ambiguity guard: if a second, different column scored nearly as well as
    # the winner, this is a coin flip -- refuse to guess rather than risk
    # filling the wrong data into the form.
    if best_value is not None and (best_score - second_best_score) < 8:
        return None

    if best_value:
        return best_value

    # FIX: many real project trackers record Start Date / End Date but never
    # a separate "Duration" figure -- rather than leave it blank when those
    # two dates ARE present and parseable, compute it.
    if field_key == "duration":
        return _compute_duration_from_dates(rec_data, column_labels)

    return None


def _compute_duration_from_dates(rec_data: dict, column_labels: dict | None = None) -> str | None:
    """Fallback for a missing "duration" column: derive it from whichever
    columns best match start_date/completion_date instead. Returns e.g.
    "13 months" or "18 days", or None if either date is missing/unparsable."""
    start_val = find_field_value_in_record(rec_data, "start_date", column_labels)
    end_val = find_field_value_in_record(rec_data, "completion_date", column_labels)
    if not start_val or not end_val:
        return None

    def parse(s):
        s = str(s).strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y"):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
        return None

    start_dt, end_dt = parse(start_val), parse(end_val)
    if not start_dt or not end_dt or end_dt < start_dt:
        return None

    days = (end_dt - start_dt).days
    months = round(days / 30.44)
    if months >= 1:
        return f"{months} month{'s' if months != 1 else ''}"
    return f"{days} day{'s' if days != 1 else ''}"


def _col_letter(idx: int) -> str:
    name = ""
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        name = chr(65 + rem) + name
    return name


def detect_vertical_repeating_blocks(ws) -> list[dict]:
    label_merges = []
    for mr in ws.merged_cells.ranges:
        min_col, min_row, max_col, max_row = mr.bounds
        if max_row > min_row:
            anchor = ws.cell(row=min_row, column=min_col)
            if anchor.value:
                label_merges.append({
                    "min_row": min_row, "max_row": max_row,
                    "min_col": min_col, "max_col": max_col,
                    "text": str(anchor.value).strip()
                })

    def strip_trailing_number(s: str) -> str:
        return re.sub(r'[\s\-\u2013_:]*\d+\s*$', '', s).strip().lower()

    groups: dict = {}
    for lm in label_merges:
        key = strip_trailing_number(lm["text"])
        if key:
            groups.setdefault(key, []).append(lm)

    detected = []
    for key, members in groups.items():
        if len(members) < 2: continue
        members.sort(key=lambda m: m["min_row"])
        rows_per_block = members[0]["max_row"] - members[0]["min_row"] + 1
        sub_label_col = members[0]["max_col"] + 1
        sub_labels = {}
        for offset in range(rows_per_block):
            r = members[0]["min_row"] + offset
            cell = ws.cell(row=r, column=sub_label_col)
            if cell.value:
                sub_labels[offset] = str(cell.value).strip()

        field_row_offsets = {}
        for offset, sub_label in sub_labels.items():
            fk = _guess_field_key(sub_label)
            if fk and fk not in field_row_offsets:
                field_row_offsets[fk] = offset
        
        answer_col_idx = sub_label_col + 1
        contact_ish = {"contact_name", "contact_phone", "contact_email", "contact_designation"}
        project_ish = {"amount", "scope_of_work", "project_name", "duration", "area_sqft", "location"}
        
        if any(k in field_row_offsets for k in project_ish):
            table_type = "project_details"
        else:
            table_type = "project_reference"

        detected.append({
            "subheading": members[0]["text"],
            "table_type": table_type,
            "layout": "vertical",
            "block_start_rows": [m["min_row"] for m in members],
            "rows_per_block": rows_per_block,
            "answer_column": _col_letter(answer_col_idx),
            "field_row_offsets": field_row_offsets,
        })
    return detected


_NUMBERED_LABEL_RE = re.compile(r"^(.*?[A-Za-z][^0-9]*?)[\s\-_#:.]*(\d{1,2})\s*$")


def _status_from_heading(text: str):
    t = str(text or "").lower()
    if re.search(r"in progress|ongoing|on-going|current work|current project|running", t):
        return "Ongoing"
    if re.search(r"completed|past|previous|executed|last \d+ years|last (three|five|ten) years", t):
        return "Completed"
    return None


def detect_numbered_sublabel_blocks(ws) -> list[dict]:
    """Project blocks stacked down one answer column, numbered in the sub-label column:

        Please list all     | PROJECT-1                    | <answer>
        ONGOING PROJECTS    | SIZE (sq. ft.)               | <answer>
        (merged)            | Value of the Project in INR  | <answer>
                            | Location                     | <answer>
                            | Client / PMC Reference       | <answer>
                            | PROJECT-2                    | ...

    A label ending in an increasing number ("PROJECT-1", "PROJECT-2", ...) with the same sub-labels
    under each one is a repeating project block. Returns entries shaped like
    detect_vertical_repeating_blocks, so the project picker fills them the same way.
    """
    try:
        from services.form_layout import analyze_sheet_layout
        slots = analyze_sheet_layout(ws)
    except Exception:
        slots = {}
    slot_col_by_row = {}
    for s in slots.values():
        if s["kind"] in ("text", "grid"):
            slot_col_by_row.setdefault(s["row"], s["span"][1])

    cells = getattr(ws, "_cells", {})
    by_col: dict = {}
    for (r, c), cell in cells.items():
        v = cell.value
        if v is None or not str(v).strip() or type(cell).__name__ == "MergedCell":
            continue
        by_col.setdefault(c, {})[r] = re.sub(r"\s+", " ", str(v)).strip()

    def norm(t):
        return re.sub(r"[^a-z]+", " ", str(t or "").lower()).strip()

    detected = []
    for col, texts in by_col.items():
        numbered = []
        for r in sorted(texts):
            m = _NUMBERED_LABEL_RE.match(texts[r])
            if m and len(texts[r]) <= 40:
                numbered.append((r, norm(m.group(1)), int(m.group(2))))
        # runs of the same stem counting 1, 2, 3 ...
        runs, cur = [], []
        for item in numbered:
            if cur and item[1] == cur[-1][1] and item[2] == cur[-1][2] + 1:
                cur.append(item)
            else:
                if len(cur) >= 2:
                    runs.append(cur)
                cur = [item] if item[2] == 1 else []
        if len(cur) >= 2:
            runs.append(cur)
        for run in runs:
            starts = [x[0] for x in run]
            steps = {b - a for a, b in zip(starts, starts[1:])}
            if len(steps) != 1:
                continue
            k = steps.pop()
            if k < 2 or k > 15:
                continue
            seqs = [[norm(texts.get(s + o, "")) for o in range(1, k)] for s in starts]
            if any(sq != seqs[0] for sq in seqs[1:]) or not any(seqs[0]):
                continue
            answer_col = slot_col_by_row.get(starts[0]) or (col + 1)
            # the heading: a merged box to the left covering the first block, else the text above
            if re.search(r"contact|person|director|partner|owner|signator|proprietor", run[0][1]):
                continue                                      # company contacts are not project blocks
            heading = ""
            for mr in ws.merged_cells.ranges:
                c1, r1, c2, r2 = mr.bounds
                if c2 < col and r1 <= starts[0] <= r2 and ws.cell(r1, c1).value:
                    t = str(ws.cell(r1, c1).value).strip()
                    if sum(ch.isalpha() for ch in t) > sum(ch.isalpha() for ch in heading):
                        heading = t                           # the merged label, not its serial number
            if not heading:
                for rr in range(starts[0] - 1, max(0, starts[0] - 4), -1):
                    above = [str(ws.cell(rr, cc).value).strip() for cc in range(1, col + 1) if ws.cell(rr, cc).value]
                    if above:
                        heading = max(above, key=len)
                        break
            offsets = {"project_name": 0}
            for o in range(1, k):
                fk = _guess_field_key(texts.get(starts[0] + o, ""))
                if fk and fk not in offsets:
                    offsets[fk] = o
            if len(offsets) < 3:
                continue                                      # needs at least two real project fields
            project_ish = {"amount", "scope_of_work", "duration", "area_sqft", "location", "start_date", "completion_date"}
            detected.append({
                "subheading": re.sub(r"\s+", " ", heading).strip() or texts[starts[0]],
                "table_type": "project_details" if any(fk in project_ish for fk in offsets) else "project_reference",
                "layout": "vertical",
                "block_start_rows": starts,
                "rows_per_block": k,
                "answer_column": _col_letter(answer_col),
                "field_row_offsets": offsets,
                "status_filter": _status_from_heading(heading),
            })
    return detected


def grid_project_tables(ws, slots: dict) -> list[dict]:
    """Project tables from the blank grids the layout analyser found (one project per row, one
    column per field) -- so a project list on its own sheet ("Form G1 - five largest projects")
    reaches the project picker even when the AI's table detection misses it."""
    by_header: dict = {}
    for coord, s in slots.items():
        if s["kind"] == "grid":
            by_header.setdefault(s.get("header_row"), []).append((coord, s))
    tables = []
    for header_row, cells in by_header.items():
        cols, rows = {}, set()
        for coord, s in cells:
            col = re.match(r"[A-Z]+", coord).group(0)
            cols.setdefault(col, s["label"])
            rows.add(s["row"])
        mapping = {}
        for col, label in sorted(cols.items(), key=lambda kv: (len(kv[0]), kv[0])):
            fk = _guess_field_key(label)
            if fk and fk not in mapping:
                mapping[fk] = col
        if len(mapping) < 2 or not ({"project_name", "client_name"} & set(mapping)):
            continue
        # the table's heading: the nearest line above the header that talks about projects/work
        above = []
        for rr in range((header_row or 1) - 1, max(0, (header_row or 1) - 8), -1):
            cells = [c for c in ws[rr] if c.value is not None and sum(ch.isalpha() for ch in str(c.value)) >= 6]
            if cells:
                c = max(cells, key=lambda x: len(str(x.value)))
                styled = bool((c.font and c.font.bold) or (c.fill and c.fill.fill_type == "solid"))
                above.append((str(c.value).strip(), styled))
        # titles are bold / shaded; instructions usually aren't
        above = [t for t, s in above if s] + [t for t, s in above if not s]
        # nearest line that says which projects (ongoing / completed), then one about projects at all
        heading = next((t for t in above if _status_from_heading(t)), None) \
            or next((t for t in above if re.search(r"project|work|experience|contract|reference", t, re.I)), None) \
            or (above[0] if above else ws.title)
        project_ish = {"amount", "scope_of_work", "duration", "area_sqft", "location", "start_date", "completion_date"}
        tables.append({
            "sheet_name": ws.title,
            "table_type": "project_details" if project_ish & set(mapping) else "project_reference",
            "subheading": re.sub(r"\s+", " ", heading)[:200],
            "start_row": min(rows),
            "mapping": mapping,
            "rows": sorted(rows),
            "status_filter": _status_from_heading(heading),
        })
    return tables


def excel_to_all_sheet_maps(file_bytes: bytes) -> tuple[dict, dict, dict, dict]:
    wb_values = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    wb_formulas = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=False)
    maps = {}
    protected = {}
    states = {}
    vertical_blocks = {}
    for sheet_name in wb_values.sheetnames:
        ws = wb_values[sheet_name]
        ws_formulas = wb_formulas[sheet_name] if sheet_name in wb_formulas.sheetnames else None
        m, p = build_sheet_cell_map(ws, ws_formulas)
        maps[sheet_name] = m
        protected[sheet_name] = p
        states[sheet_name] = ws.sheet_state
        try:
            vblocks = detect_vertical_repeating_blocks(ws)
            # numbered sub-label blocks ("PROJECT-1 / SIZE / Value / Location / Client" x 3)
            taken_rows = {bs + o for vb in vblocks for bs in vb["block_start_rows"] for o in range(vb["rows_per_block"])}
            for nb in detect_numbered_sublabel_blocks(ws):
                rows = {bs + o for bs in nb["block_start_rows"] for o in range(nb["rows_per_block"])}
                if not rows & taken_rows:
                    vblocks.append(nb)
                    taken_rows |= rows
            regions = response_column_regions(ws)
            if regions:
                from openpyxl.utils import column_index_from_string
                for vb in vblocks:
                    ac = column_index_from_string(vb["answer_column"])
                    for reg in regions:
                        if any((r, ac) in reg["blocked"] for r in vb["block_start_rows"]):
                            vb["answer_column"] = _col_letter(reg["response_col"])
                            break
            vertical_blocks[sheet_name] = vblocks
        except Exception as e:
            print(f"[WARN] Vertical-block detection failed for '{sheet_name}': {e}")
            vertical_blocks[sheet_name] = []
    return maps, protected, states, vertical_blocks


# Keep old name working for anything else that imports it (single-sheet, first sheet)
def excel_to_cell_map(file_bytes: bytes) -> tuple[str, str]:
    wb_values = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    wb_formulas = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=False)
    ws = wb_values.active
    ws_formulas = wb_formulas.active
    m, _ = build_sheet_cell_map(ws, ws_formulas)
    return ws.title, m



SECTION_KEYWORDS = {
    "General Information": (
        "general information", "company information", "basic information", "company profile",
        "organization details", "organisation details", "contact details", "statutory details",
        "vendor details", "supplier details", "contractor details"
    ),
    "Financial Info": (
        "financial", "finance", "turnover", "annual turnover", "balance sheet", "p&l",
        "profit", "loss", "net worth", "assets", "liabilities", "working capital",
        "solvency", "banker", "income tax", "itr", "revenue"
    ),
    "Customer References": (
        "customer reference", "customer references", "client reference", "client references",
        "reference details", "client contact", "contact person"
    ),
    "Major Work Done / Projects Done": (
        "major work done", "major works done", "major projects", "projects done",
        "project details", "project history", "past projects", "completed projects",
        "ongoing projects", "past performance", "experience record", "work done",
        "scope of work", "project cost", "contract value"
    ),
    "Certificates / Licenses / Attachments": (
        "certificate", "certificates", "license", "licenses", "licence", "licences",
        "attachment", "attachments", "documents", "document list", "enclosure",
        "annexure", "upload", "attached"
    ),
}


def infer_company_section(text: str, default: str = "General Information") -> str:
    low = (text or "").lower()
    for section, keywords in SECTION_KEYWORDS.items():
        if any(keyword in low for keyword in keywords):
            return section
    return default


def build_workbook_form_json(file_bytes: bytes, sheet_maps: dict | None = None) -> dict:
    """
    Build a real JSON structure from the uploaded Excel workbook. This complements
    the compact text cell map: it keeps the sheet/section/field nesting so both
    deterministic matching and GPT can search the right company-data section first.
    """
    if sheet_maps is None:
        sheet_maps, _, _, _ = excel_to_all_sheet_maps(file_bytes)

    workbook = {
        "format": "preque_openpyxl_form_structure_v1",
        "lookup_order": [
            "Use the field's section first",
            "If missing, search every other company-data section before leaving blank",
        ],
        "sheets": {},
    }

    for sheet_name, cell_map in sheet_maps.items():
        sections = {}
        current_section = "General Information"
        row_tokens = {}
        for coord, val in re.findall(r"\[([A-Z]+\d+)\]=(EMPTY|'[^']*')", cell_map):
            row = int(re.search(r"\d+", coord).group(0))
            if val.startswith("'") and val.endswith("'"):
                val = val[1:-1]
            row_tokens.setdefault(row, []).append({"cell": coord, "value": val})

        candidates = {}
        try:
            from services.field_matcher import extract_candidates_from_map
            candidates = extract_candidates_from_map(cell_map)
        except Exception:
            candidates = {}

        for row in sorted(row_tokens):
            tokens = row_tokens[row]
            filled_texts = [t["value"] for t in tokens if t["value"] and t["value"] != "EMPTY"]
            row_text = " ".join(filled_texts)
            detected_section = infer_company_section(row_text, current_section)
            if detected_section != current_section and filled_texts:
                current_section = detected_section

            section_obj = sections.setdefault(current_section, {
                "name": current_section,
                "rows": [],
                "fillable_fields": [],
            })
            section_obj["rows"].append({
                "row": row,
                "text": row_text,
                "cells": tokens[:],
            })

            for token in tokens:
                if token["value"] != "EMPTY":
                    continue
                labels = candidates.get(token["cell"], [])
                local_text = " ".join(labels + filled_texts)
                field_section = infer_company_section(local_text, current_section)
                sections.setdefault(field_section, {
                    "name": field_section,
                    "rows": [],
                    "fillable_fields": [],
                })["fillable_fields"].append({
                    "cell": token["cell"],
                    "labels": labels,
                    "row_context": row_text,
                    "section": field_section,
                })

        workbook["sheets"][sheet_name] = {
            "sheet_name": sheet_name,
            "sections": list(sections.values()),
        }

    return workbook


def _form_fields_by_cell(sheet_form_json: dict | None) -> dict:
    fields = {}
    if not sheet_form_json:
        return fields
    for section in sheet_form_json.get("sections", []):
        for field in section.get("fillable_fields", []):
            cell = field.get("cell")
            if cell:
                fields[cell] = field
    return fields


def _is_attachment_only_request(labels: list[str], section: str = "") -> bool:
    text = " ".join([section] + [str(label) for label in labels if label]).lower()
    if not text:
        return False
    asks_for_attachment = any(token in text for token in [
        "attach", "attachment", "attached", "enclosed", "enclosure", "upload",
        "submit", "provide copy", "copy of", "supporting document"
    ])
    mentions_document = any(token in text for token in [
        "certificate", "license", "licence", "registration", "document", "annexure"
    ])
    asks_for_identifier = any(token in text for token in [
        "number", "no.", "no ", "date", "valid", "expiry", "issued", "authority",
        "name of", "details of", "gst no", "pan no",
        # FIX (P0): "No. of X" / "Number of X" / "How many" rows ask for a COUNT,
        # not a document -- e.g. "No. of projects where bonus is received" was
        # getting misfired into "Attached" because it mentions neither "number"
        # verbatim in a way the old check caught, nor did it get excluded properly.
        "no of", "number of", "how many", "count of",
    ])
    return (asks_for_attachment or mentions_document) and not asks_for_identifier


# FIX (P0 -- wrong financial metric / wrong year): deterministic keyword groups.
# The previous version scored every FinancialRecord with fuzz.token_set_ratio plus
# a chain of "if/elif" keyword special-cases, so if the *correct* record (e.g. the
# one whose metric_label actually contains "profit") had a lower base fuzzy score
# than expected, or its value happened to be stored differently than assumed, an
# unrelated metric (e.g. "Fixed Assets") could still out-score it once the +35
# year-match bonus was added on top of a merely-average base score. That's exactly
# how "Profit of firm" ended up filled with Fixed Assets figures. This replaces all
# of that with plain substring containment against explicit keyword groups -- no
# fuzzy score, no bonus stacking, no possibility of a Fixed-Assets record ever
# satisfying a "profit" query. The fiscal year requirement is now mandatory (not a
# scoring bonus): if the label mentions a year and no record for that exact metric
# and year exists, the cell is left blank rather than filled from the wrong year.
FINANCIAL_METRIC_KEYWORD_GROUPS = [
    ["turnover", "turn over", "revenue"],
    ["net profit", "profit after tax", "profit"],
    ["net worth", "networth", "shareholders fund", "shareholder fund"],
    ["total assets", "fixed assets", "current assets", "assets"],
    ["total liabilities", "current liabilities", "liabilities"],
    ["working capital"],
]


def _match_financial_record(labels: list[str], section: str, db: Session) -> str | None:
    from models.database import FinancialRecord

    text = " ".join([section] + [str(label) for label in labels if label]).lower()
    if not text:
        return None

    def norm(s: str) -> str:
        return re.sub(r'[^a-z0-9]+', ' ', str(s or '').lower()).strip()

    norm_text = norm(text)

    financial_hint = infer_company_section(text) == "Financial Info"
    financial_hint = financial_hint or any(
        kw in norm_text for group in FINANCIAL_METRIC_KEYWORD_GROUPS for kw in group
    )
    if not financial_hint:
        return None

    # Which keyword group is this label actually asking about? First group that has
    # any keyword present in the label wins -- groups are ordered most-specific-first
    # ("net profit" before generic "assets") to avoid a generic word claiming a more
    # specific field.
    target_group = None
    for group in FINANCIAL_METRIC_KEYWORD_GROUPS:
        if any(kw in norm_text for kw in group):
            target_group = group
            break
    if not target_group:
        return None

    def record_matches_metric(record) -> bool:
        metric_text = norm(record.metric_label or record.metric_key or "")
        return any(kw in metric_text for kw in target_group)

    all_records = db.query(FinancialRecord).all()
    candidates = [r for r in all_records if r.value and record_matches_metric(r)]
    if not candidates:
        return None

    has_year_hint = bool(re.search(r'\b(?:fy\s*)?\d{2,4}\s*[-/]\s*\d{2,4}\b', text, re.IGNORECASE))

    if has_year_hint:
        # A year was mentioned -- ONLY accept a record for that exact fiscal year.
        # Never fall back to a different year's figure for a year-specific cell.
        for record in candidates:
            for variant in _fiscal_year_variants(record.fiscal_year or ""):
                if norm(variant) and norm(variant) in norm_text:
                    unit_str = f" {record.unit}" if record.unit else ""
                    return f"{record.value}{unit_str}"
        return None

    # No year mentioned -- only safe to answer if there's exactly one candidate for
    # this metric across the whole company; otherwise it's genuinely ambiguous.
    if len(candidates) == 1:
        record = candidates[0]
        unit_str = f" {record.unit}" if record.unit else ""
        return f"{record.value}{unit_str}"
    return None


def _match_company_context_value(labels: list[str], section: str, company_context: dict) -> str | None:
    """
    FIX (P0 -- "DIN everywhere" bug): the previous version fuzzy-matched
    `section_name + " " + label` against `section_name + " " + leaf_key` for every
    candidate. Because every field in the same section shares those section-name
    tokens on both sides, token_set_ratio scores were dominated by the shared
    boilerplate rather than the actual field text -- a short, generic leaf like
    "DIN" ends up looking MORE similar to almost any query in its section than the
    actually-correct field does (empirically: DIN scored 90.5 vs. Company Name's
    85.7 for the query "name of the firm"). The fix: never blend the section name
    into the scored strings. Section is used only to decide which section's fields
    to search FIRST (an ordering hint), never as text that inflates the score. A
    length-aware threshold also guards against short candidate strings (like "DIN",
    "PAN", "GST") winning on fuzzy noise alone -- short candidates now require a
    near-exact match, not just a generically "similar-length" one.
    """
    try:
        from rapidfuzz import fuzz
    except Exception:
        fuzz = None

    def norm(text: str) -> str:
        return re.sub(r'[^a-z0-9]+', ' ', str(text or '').lower()).strip()

    # Query is built ONLY from the actual label text -- never include the section name here.
    query = norm(" ".join([str(label) for label in labels if label]))
    if not query:
        return None

    def iter_leaves(value, key_path: str = ""):
        """Yields (leaf_key_text, leaf_value) pairs. key_path tracks only the
        immediate leaf key (e.g. 'DIN'), never accumulates the section name, so the
        candidate string fuzzy-matched against `query` is just the field's own label."""
        if isinstance(value, dict):
            for key, nested in value.items():
                yield from iter_leaves(nested, key)
        elif isinstance(value, list):
            for item in value:
                yield from iter_leaves(item, key_path)
        else:
            leaf_value = str(value or "").strip()
            if leaf_value:
                yield key_path, leaf_value

    best_value = None
    best_score = 0
    second_best_score = 0
    section_order = []
    if section and section in company_context:
        section_order.append(section)
    section_order.extend([name for name in company_context.keys() if name not in section_order and name != "Lookup Guidance"])

    for section_name in section_order:
        section_data = company_context.get(section_name)
        for leaf_key, leaf_value in iter_leaves(section_data, ""):
            candidate = norm(leaf_key)
            if not candidate:
                continue
            score = fuzz.token_set_ratio(query, candidate) if fuzz else (100 if candidate in query or query in candidate else 0)

            # Length-aware guard: short candidate strings (<=2 tokens after
            # normalization, e.g. "din", "pan no", "gst") are exactly where fuzzy
            # scoring breaks down -- require them to be near-exact, not just
            # superficially similar in length/shared words.
            candidate_tokens = candidate.split()
            required = 92 if len(candidate_tokens) <= 2 else 84

            if score >= required:
                if score > best_score:
                    second_best_score = best_score
                    best_score = score
                    best_value = leaf_value
                elif score > second_best_score and leaf_value != best_value:
                    second_best_score = score

        # If we already found a strong match in the section the field actually
        # belongs to, don't let a later section's coincidental match override it.
        if section_name == section and best_value is not None:
            break

    # FIX (P1 -- ambiguous generic queries like bare "Name"): if a second, DIFFERENT
    # candidate scored nearly as well as the winner, this query is genuinely
    # ambiguous (e.g. "Name" alone could mean "Company Name" or "Contact Person
    # Name") -- refuse to guess. Leaving it blank for GPT-4o vision (which has
    # visual/positional context this deterministic layer doesn't) is safer than
    # confidently answering with a coin-flip.
    if best_value is not None and (best_score - second_best_score) < 8:
        return None

    return best_value

def _find_libreoffice() -> str:
    import shutil as _shutil, platform, glob
    lo = _shutil.which("libreoffice") or _shutil.which("soffice")
    if lo: return lo
    if platform.system() == "Windows":
        candidates = glob.glob(r"C:\Program Files\LibreOffice*\program\soffice.exe") + \
                     glob.glob(r"C:\Program Files (x86)\LibreOffice*\program\soffice.exe")
        for p in candidates:
            if os.path.exists(p): return p
    elif platform.system() == "Darwin":
        for p in ["/Applications/LibreOffice.app/Contents/MacOS/soffice",
                  "/opt/homebrew/bin/libreoffice"]:
            if os.path.exists(p): return p
    raise RuntimeError(
        "LibreOffice not found. Install from https://libreoffice.org\n"
        "Or set LIBREOFFICE_PATH in your .env file."
    )


def excel_to_images_per_sheet(file_bytes: bytes, filename: str) -> tuple[dict, str]:
    """
    Render each sheet of the Excel workbook to its own PNG image(s) via LibreOffice + pdf2image.
    Returns ({sheet_name: [image_paths]}, tmpdir)

    Strategy: split the workbook into one temp .xlsx per sheet (openpyxl copy),
    convert each to PDF individually so page-to-sheet mapping is exact, then rasterize.
    """
    import platform
    lo_path = os.getenv("LIBREOFFICE_PATH") or _find_libreoffice()
    tmpdir = tempfile.mkdtemp()

    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=False)
    sheet_names = wb.sheetnames

    lo_profile = os.path.join(tmpdir, "lo_profile")
    os.makedirs(lo_profile, exist_ok=True)
    profile_uri = "file:///" + lo_profile.replace("\\", "/")

    env = os.environ.copy()
    if platform.system() == "Windows":
        env["PATH"] = os.path.dirname(lo_path) + os.pathsep + env.get("PATH", "")

    images_by_sheet = {}

    for sheet_name in sheet_names:
        # Build a single-sheet workbook copy so LibreOffice renders exactly this tab.
        single_wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=False)
        for other in list(single_wb.sheetnames):
            if other != sheet_name:
                del single_wb[other]

        # Ensure the sheet is visible before saving, as a workbook cannot have only hidden sheets
        single_wb[sheet_name].sheet_state = 'visible'

        safe_sheet = re.sub(r'[^\w\-]', '_', sheet_name)
        xlsx_path = os.path.join(tmpdir, f"{safe_sheet}.xlsx")
        single_wb.save(xlsx_path)
        single_wb.close()

        sheet_outdir = os.path.join(tmpdir, safe_sheet)
        os.makedirs(sheet_outdir, exist_ok=True)

        result = subprocess.run(
            [lo_path, "--headless", "--norestore", "--nofirststartwizard",
             f"-env:UserInstallation={profile_uri}",
             "--convert-to", "pdf", "--outdir", sheet_outdir, xlsx_path],
            capture_output=True, text=True, timeout=120, env=env
        )
        if result.returncode != 0:
            print(f"[WARN] LibreOffice failed for sheet '{sheet_name}': {result.stderr or result.stdout}")
            images_by_sheet[sheet_name] = []
            continue

        pdfs = [f for f in os.listdir(sheet_outdir) if f.endswith(".pdf")]
        paths = []
        if pdfs:
            try:
                # pdf2image needs Poppler; POPPLER_PATH in .env points to its bin folder on Windows.
                from pdf2image import convert_from_path
                pages = convert_from_path(os.path.join(sheet_outdir, pdfs[0]), dpi=150,
                                          poppler_path=os.getenv("POPPLER_PATH") or None)
                for i, page in enumerate(pages):
                    p = os.path.join(sheet_outdir, f"page_{i}.png")
                    page.save(p, "PNG")
                    paths.append(p)
            except Exception as e:
                print(f"[WARN] pdf2image failed for '{sheet_name}' ({e}); falling back to LibreOffice PNG export")

        if not paths:
            # Fallback without Poppler: LibreOffice renders the sheet straight to PNG (first page only).
            png_outdir = os.path.join(sheet_outdir, "png")
            os.makedirs(png_outdir, exist_ok=True)
            try:
                subprocess.run(
                    [lo_path, "--headless", "--norestore", "--nofirststartwizard",
                     f"-env:UserInstallation={profile_uri}",
                     "--convert-to", "png", "--outdir", png_outdir, xlsx_path],
                    capture_output=True, text=True, timeout=120, env=env
                )
                paths = [os.path.join(png_outdir, f) for f in sorted(os.listdir(png_outdir)) if f.endswith(".png")]
            except Exception as e:
                print(f"[WARN] LibreOffice PNG export failed for '{sheet_name}': {e}")
        images_by_sheet[sheet_name] = paths

    wb.close()
    return images_by_sheet, tmpdir


def _default_sheet_analysis() -> dict:
    return {
        "classification": "FILLABLE",
        "fillable_columns": [],
        "reserved_columns": [],
        "table_info": [],
    }


def _compact_cell_map(cell_map: str, limit: int = 24000) -> str:
    """Shrink a cell map for the sheet-analysis prompt.

    A wide form (merged cells spread over 50 columns) lists dozens of `[X12]=EMPTY` tokens per
    row, so the project tables near the bottom used to sit past the prompt's character cap and
    were never seen. Here rows keep only their non-empty cells; runs of fully empty rows
    collapse to one `rows A-B: blank` line, which still tells the model where blank table rows are.
    """
    out, blank_start, blank_end = [], None, None

    def flush():
        nonlocal blank_start, blank_end
        if blank_start is not None:
            out.append(f"rows {blank_start}-{blank_end}: blank" if blank_end != blank_start else f"row {blank_start}: blank")
            blank_start = blank_end = None

    for line in cell_map.splitlines():
        m = re.match(r'\[[A-Z]+(\d+)\]', line)
        if not m:
            flush(); out.append(line); continue
        row = int(m.group(1))
        kept = " ".join(t for t in re.findall(r"\[[A-Z]+\d+\]=(?:'[^']*'|\"[^\"]*\"|[^\s\[]+)", line) if not t.endswith("=EMPTY"))
        if not kept:
            if blank_start is None:
                blank_start = row
            blank_end = row
        else:
            flush(); out.append(kept)
    flush()
    return "\n".join(out)[:limit]


def free_table_rows(cmap: str, mapping: dict, start_row: int, limit: int = 60) -> list:
    """Consecutive rows from start_row where every mapped column is still blank.

    A row the cell map doesn't list at all (no border/format, so openpyxl never created the
    cell) counts as blank. The run stops at the first row where any mapped column holds
    content: a filled row, or whatever heading follows the table.
    """
    cols = list(dict.fromkeys(mapping.values()))
    rows = []
    for r in range(start_row, start_row + limit):
        if any(re.search(rf"\[{c}{r}\]=(?!EMPTY)", cmap) for c in cols):
            break
        rows.append(r)
    return rows


def table_row_capacity(file_bytes: bytes, cmap: str, sheet_name: str, mapping: dict, start_row: int) -> list:
    """Rows that belong to the table's grid, from start_row down.

    Takes the blank rows (see free_table_rows) and, when the form draws the table with cell
    borders, keeps only the bordered ones, so the spacing between this table and the next
    heading is not mistaken for table rows. Borderless forms keep all the blank rows.
    """
    free = free_table_rows(cmap, mapping, start_row)
    if not free or not mapping:
        return free
    try:
        from openpyxl.utils import column_index_from_string
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes))
        ws = wb[sheet_name]
        col = column_index_from_string(next(iter(mapping.values())))
        mcols = sorted({column_index_from_string(c) for c in mapping.values()})
        span = (mcols[-1] - mcols[0] + 1) if mcols else 1

        def band(r):
            """A blank strip merged across the table (between the header and the rows)."""
            for m in ws.merged_cells.ranges:
                if m.min_row <= r <= m.max_row and sum(1 for c in mcols if m.min_col <= c <= m.max_col) >= 2 \
                        and (m.max_col - m.min_col + 1) >= 0.8 * span:
                    return True
            return False

        while len(free) > 1 and band(free[0]):
            free = free[1:]
        bordered = []
        for r in free:
            b = ws.cell(r, col).border
            if any(getattr(b, side) is not None and getattr(b, side).style for side in ("left", "right", "top", "bottom")):
                bordered.append(r)
            else:
                break
        return bordered or free
    except Exception:
        return free


def table_columns(file_bytes: bytes, sheet_name: str, rows: list) -> dict:
    """{column letter: the form's heading} for every column of the table whose rows are `rows`,
    read from the form's layout (blank-grid answer boxes)."""
    try:
        from services.form_layout import analyze_sheet_layout
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes))
        slots = analyze_sheet_layout(wb[sheet_name])
    except Exception as e:
        print(f"[WARN] Table columns not read for '{sheet_name}': {e}")
        return {}
    wanted = set(rows or [])
    cols = {}
    for coord, s in sorted(slots.items(), key=lambda kv: kv[1]["span"][1]):
        if s["kind"] == "grid" and s["row"] in wanted:
            cols.setdefault(re.match(r"[A-Z]+", coord).group(0), s["label"])
    return cols


TABLE_COLUMNS_PROMPT = """You fill rows of a project table in a client's pre-qualification (PQ) form for the
contractor. Each row is one project; each column has the form's own heading.

For every project, fill the listed columns using ONLY that project's record:
- Put each value under the right heading. Use the unit, format and wording the heading asks for:
  "In lacs" -> convert crores x100 when the record is in crores; "(M2)" / "sq m" -> convert square
  feet / 10.764 and round; "(mm/yy)" -> month/year; a "%" heading -> a percentage.
- A heading may be answered from a differently named field when it plainly means the same
  (e.g. "Type of Facility" from the project's sector or type, "Contract Value - HVAC" from an
  HVAC value, "Name & Repres. Contact" from the client representative).
- "Contract Role of your company" / "Type of Contract" / "% of Work" etc.: only when the record
  states or clearly implies it (e.g. scope says "MEP contractor").
- If the record does not hold the answer, return "" for that column. Never guess or invent.

Return ONLY JSON: {"rows": [{"row": <row number>, "values": {"<column letter>": "<value>"}}]}"""


def ai_fill_table_columns(sheet_name: str, columns: dict, row_records: list, table_fills: dict) -> int:
    """Fill the still-blank cells of a project table from each picked project's full record.

    columns: {column letter: heading}; row_records: [(row number, {field: value})].
    Adds to table_fills ("Sheet!C13" -> value) and returns how many cells it filled.
    """
    todo = []
    for row, rec in row_records:
        missing = [c for c in columns if f"{sheet_name}!{c}{row}" not in table_fills]
        record = {str(k): str(v) for k, v in (rec or {}).items() if v not in (None, "") and str(v).strip()}
        if missing and record:
            todo.append({"row": row, "columns_to_fill": missing,
                         "record": dict(list(record.items())[:80])})
    if not todo:
        return 0
    payload = {"column_headings": columns, "projects": todo}
    try:
        response = openai_client.chat.completions.create(
            model=MINI_MODEL,
            max_tokens=6000,
            messages=[{"role": "user", "content": TABLE_COLUMNS_PROMPT + "\n\n" + json.dumps(payload, default=str)}],
        )
        text = response.choices[0].message.content or ""
        data = json.loads(text[text.find("{"): text.rfind("}") + 1])
    except Exception as e:
        print(f"[WARN] AI table-column fill skipped for '{sheet_name}': {e}")
        return 0
    allowed = {t["row"]: set(t["columns_to_fill"]) for t in todo}
    n = 0
    for item in data.get("rows") or []:
        try:
            row = int(item.get("row"))
        except (TypeError, ValueError):
            continue
        for col, val in (item.get("values") or {}).items():
            v = str(val or "").strip()
            if col in allowed.get(row, set()) and v and v.lower() not in ("n/a", "na", "-", "unknown", "not available"):
                table_fills[f"{sheet_name}!{col}{row}"] = v
                n += 1
    print(f"  [Table Mode] '{sheet_name}': AI filled {n} more table cells from the picked projects' records")
    return n


def _as_table_list(data: dict) -> list:
    """The analysis may return `project_tables` (list) or the older single `project_table`."""
    tables = data.get("project_tables")
    if tables is None and data.get("project_table"):
        tables = [data["project_table"]]
    return [t for t in (tables or []) if isinstance(t, dict) and t.get("is_project_table")]


def analyze_sheet(sheet_name: str, cell_map: str) -> dict:
    """
    Single GPT-4o-mini call answering all three per-sheet questions that used to
    be three separate round trips (classification, column policy, project-table
    detection) -- see the FIX note above SHEET_ANALYSIS_PROMPT. Returns:
    {"classification": "FILLABLE"|"INFO_ONLY", "fillable_columns": [...],
     "reserved_columns": [...], "table_info": {...}}
    On any failure, falls back to the same safe defaults the three separate
    functions used to return individually (FILLABLE, no column restriction,
    not a project table) so a flaky call degrades gracefully instead of
    silently dropping a sheet.
    """
    if not cell_map.strip():
        return {**_default_sheet_analysis(), "classification": "INFO_ONLY"}
    try:
        response = openai_client.chat.completions.create(
            model=MINI_MODEL,
            # Gemini 3.x models can't have internal "thinking" disabled and
            # spend part of the token budget on it before emitting the
            # visible JSON -- reasoning_effort="low" keeps that spend down for
            # what's a mechanical classification task, and max_tokens is
            # generous so a bigger-than-expected reasoning pass still leaves
            # room for the actual JSON instead of truncating it mid-string.
            max_tokens=8000,
            reasoning_effort="low",
            response_format={"type": "json_object"},
            messages=[{
                "role": "user",
                "content": SHEET_ANALYSIS_PROMPT.format(
                    sheet_name=sheet_name,
                    cell_map=_compact_cell_map(cell_map)  # plain truncation cut off project tables low on wide sheets
                )
            }]
        )
        raw = response.choices[0].message.content.strip()
        data = json.loads(raw)
        classification = str(data.get("classification", "FILLABLE")).strip().upper()
        columns = data.get("columns") or {}
        return {
            "classification": "FILLABLE" if classification != "INFO_ONLY" else "INFO_ONLY",
            "fillable_columns": columns.get("fillable_columns", []),
            "reserved_columns": columns.get("reserved_columns", []),
            "table_info": _as_table_list(data),
        }
    except Exception as e:
        print(f"[WARN] Sheet analysis failed for '{sheet_name}': {e} — defaulting to FILLABLE / no column restriction / no project table")
        return _default_sheet_analysis()



PROJECT_TABLE_FIELDS = {
    "project_name", "client_name", "location", "area_sqft", "amount",
    "start_date", "completion_date", "duration", "scope_of_work",
    "contact_name", "contact_designation", "contact_phone", "contact_email",
    "project_type", "main_contractor"
}


def normalize_detected_table_info(table_info: dict, cell_map: str) -> dict:
    if not table_info or not table_info.get("is_project_table"):
        return table_info or {"is_project_table": False}

    mapping = table_info.get("mapping") or {}
    normalized = {}
    for key, value in mapping.items():
        key_s = str(key or "").strip()
        val_s = str(value or "").strip()
        if re.match(r'^[A-Z]{1,3}$', key_s) and val_s:
            guessed = _guess_field_key(val_s)
            if guessed:
                normalized[guessed] = key_s
        elif key_s in PROJECT_TABLE_FIELDS and re.match(r'^[A-Z]{1,3}$', val_s):
            normalized[key_s] = val_s

    if normalized:
        table_info["mapping"] = normalized

    subheading_text = str(table_info.get("subheading") or "").lower()
    mapped_keys = set((table_info.get("mapping") or {}).keys())
    project_markers = SECTION_KEYWORDS["Major Work Done / Projects Done"]
    reference_markers = SECTION_KEYWORDS["Customer References"]
    project_keys = {"project_name", "location", "area_sqft", "amount", "duration", "scope_of_work", "start_date", "completion_date"}
    contact_keys = {"contact_name", "contact_designation", "contact_phone", "contact_email"}

    # "Details of Current Work in Progress" / "Details of Work completed ..." headings
    # decide which projects belong in the table even if the AI left status_filter blank.
    if not table_info.get("status_filter"):
        if re.search(r'in progress|ongoing|on-going|current work|current project', subheading_text):
            table_info["status_filter"] = "Ongoing"
        elif re.search(r'completed|past|previous|last \d+ years|last (three|five|ten) years', subheading_text):
            table_info["status_filter"] = "Completed"
    if str(table_info.get("status_filter") or "").lower() not in ("completed", "ongoing"):
        table_info["status_filter"] = None
    else:
        table_info["status_filter"] = str(table_info["status_filter"]).capitalize()
    if table_info.get("amount_unit") not in ("cr", "lakh", "inr", "million"):
        table_info["amount_unit"] = None

    if any(marker in subheading_text for marker in project_markers):
        table_info["table_type"] = "project_details"
    elif any(marker in subheading_text for marker in reference_markers):
        table_info["table_type"] = "project_reference"
    elif len(mapped_keys & project_keys) >= len(mapped_keys & contact_keys):
        table_info["table_type"] = "project_details"

    return table_info

def ai_fill_sheet(
    sheet_name: str,
    b64_images: list[str],
    cell_map: str,
    company_context: dict,
    protected_cells: set[str] = None,
    reserved_cols: list[str] = None,
    fillable_cols: list[str] = None,
    sheet_form_json: dict | None = None
) -> dict:
    """Fill ONE sheet using its own image(s) + its own cell map. Returns {cell_address: value}."""
    if not cell_map.strip():
        return {}

    all_fills = {}
    seen_cells = set()

    # No rendered image (e.g. LibreOffice not installed): one text-only pass on the cell map.
    for i, b64 in enumerate(b64_images or [None]):
        content = ([
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{b64}", "detail": "high"}
            }] if b64 else []) + [
            {
                "type": "text",
                "text": (
                    f"SHEET NAME: {sheet_name}\n\n"
                    f"CELL MAP (exact coordinates for every cell on THIS SHEET):\n"
                    f"{cell_map}\n\n"
                    f"OPENPYXL FORM STRUCTURE JSON (sections and fillable cells for THIS SHEET):\n"
                    f"{json.dumps(sheet_form_json or {}, indent=2)}\n\n"
                    f"COMPANY DATA JSON (already grouped by section):\n{json.dumps(company_context, indent=2)}\n\n"
                    + ("Look at the image to understand this sheet visually. " if b64 else
                       "No image of this sheet is available; infer its layout from the cell map. ")
                    + "Use the cell map to get exact cell coordinates for THIS SHEET ONLY. "
                    "Return JSON mapping cell addresses to values for ALL fillable fields on this sheet."
                )
            }
        ]
        try:
            response = openai_client.chat.completions.create(
                model=VISION_MODEL,
                # A real sheet's prompt (image + full cell map + full company
                # context JSON) triggers much heavier internal reasoning than
                # a simple test call did -- 6000 wasn't enough and truncated
                # mid-JSON (json.loads failing with "Unterminated string").
                # reasoning_effort="low" keeps that reasoning pass from
                # ballooning further, and max_tokens has real headroom so an
                # underestimate doesn't silently cut the response off again.
                max_tokens=24000,
                reasoning_effort="low",
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": FILL_SYSTEM_PROMPT},
                    {"role": "user", "content": content}
                ]
            )
            raw = response.choices[0].message.content.strip()
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()

            page_fills = json.loads(raw)
            new_fills = {}
            for k, v in page_fills.items():
                k = k.strip()
                if not re.match(r'^[A-Z]{1,3}\d+$', k) or not v or k in seen_cells:
                    continue
                if protected_cells and k in protected_cells:
                    continue
                
                col_letter = re.match(r'^([A-Z]+)', k).group(1)
                if reserved_cols and col_letter in reserved_cols:
                    continue
                # (fillable-column whitelist deliberately not applied; see is_allowed_col)
                    
                new_fills[k] = str(v)
                
            seen_cells.update(new_fills.keys())
            all_fills.update(new_fills)
            print(f"  [GPT-4o] Sheet '{sheet_name}' page {i+1}: filled {len(new_fills)} cells")

        except json.JSONDecodeError as e:
            print(f"  [GPT-4o] Sheet '{sheet_name}' page {i+1}: JSON parse error — {e}")
        except Exception as e:
            print(f"  [GPT-4o] Sheet '{sheet_name}' page {i+1}: Error — {e}")

    return all_fills


_UNIT_HINT_RE = re.compile(r"\(\s*(?:in\s+|rs\.?\s*in\s+|inr\s+in\s+)?(lacs?|lakhs?|crores?|cr\.?)\s*\)", re.I)


def fix_units(cell_map: str, fills: dict) -> dict:
    """Convert plain-rupee amounts to the unit the question asks for.

    The company database holds rupees, but forms often ask "Annual Turn over (Lacs)" or
    "(Cr.)". A whole-rupee figure written under such a label is off by a factor of 100,000
    (or 10 million). The unit comes from the nearest label to the left, in the same row or just above.
    """
    texts = {}
    for m in re.finditer(r"\[([A-Z]+)(\d+)\]='([^']*)'", cell_map):
        texts[(m.group(1), int(m.group(2)))] = m.group(3)

    def col_index(c):
        n = 0
        for ch in c:
            n = n * 26 + ord(ch) - 64
        return n

    out = {}
    for coord, value in fills.items():
        out[coord] = value
        raw = str(value).replace(",", "").strip()
        given = re.fullmatch(r"(\d+(?:\.\d+)?)\s*₹?\s*(cr|crore|crores|lakh|lakhs|lac|lacs)\.?", raw, re.I)
        if given:
            # "201.39 ₹ Cr" from the financial records: restate in the unit the question asks for.
            amount = float(given.group(1)) * (1e7 if given.group(2).lower().startswith("cr") else 1e5)
            raw = str(amount)
        elif not re.fullmatch(r"\d{7,}(\.\d+)?", raw):
            continue
        m = re.match(r"([A-Z]+)(\d+)", coord)
        col, row = m.group(1), int(m.group(2))
        unit = None
        for r in range(row, max(row - 7, 0), -1):
            hits = [t for (c, rr), t in texts.items() if rr == r and col_index(c) < col_index(col)]
            for t in hits:
                u = _UNIT_HINT_RE.search(t)
                if u:
                    unit = u.group(1).lower()
                    break
            if unit:
                break
        if not unit:
            if given:
                out[coord] = f"₹ {given.group(1)} Cr" if given.group(2).lower().startswith("cr") else f"₹ {given.group(1)} Lakh"
            continue
        divisor = 1e5 if unit.startswith(("lac", "lakh")) else 1e7
        out[coord] = f"{float(raw) / divisor:.2f}".rstrip("0").rstrip(".")
    return out


_YEAR_ONLY_RE = re.compile(r"^(fy\s*)?\d{4}\s*[-/]\s*\d{2,4}$", re.I)


def _cell_texts(cell_map: str) -> dict:
    return {(m.group(1), int(m.group(2))): m.group(3)
            for m in re.finditer(r"\[([A-Z]+)(\d+)\]='([^']*)'", cell_map)}


def _group_question(texts: dict, coord: str, exclude=()):
    """Nearest question text above (or beside) a sub-row cell, e.g. the 'Profit of firm (Lacs)' over its year rows."""
    def idx(c):
        n = 0
        for ch in c:
            n = n * 26 + ord(ch) - 64
        return n
    m = re.match(r"([A-Z]+)(\d+)", coord)
    col, row = idx(m.group(1)), int(m.group(2))
    for r in range(row, max(row - 8, 0), -1):
        for (c, rr), t in sorted(texts.items(), key=lambda kv: idx(kv[0][0])):
            t = t.strip()
            if rr == r and idx(c) < col and len(t) > 3 and t not in exclude and not _YEAR_ONLY_RE.match(t) and not t.startswith("--- Section:")                     and not re.fullmatch(r"\d+[.)]?", t):
                return t
    return None


# Sub-row labels that only make sense under a heading ("Contact Person 2" -> Name / Mobile / Email).
_GENERIC_SUBLABEL_RE = re.compile(
    r"^(name|full name|name of (the )?person|designation|mobile|mobile no|mob no|mobile number|phone|"
    r"phone no|phone number|tel|tel no|telephone|contact no|contact number|cell|cell no|email|e mail|"
    r"email id|e mail id|email address|fax|fax no)$")


def _headings_over_cell(texts: dict, empty: set, coord: str, max_up: int = 8) -> list:
    """Headings a cell sits under, for forms laid out as

        Contact Person 2            <- heading
        Name     | [cell]           <- generic sub-rows
        Mobile   | [cell]

    or with one column per person (`| Contact Person 1 | Contact Person 2 |` over the rows).
    When the cell's own label is a generic sub-label, walks up past the other generic sub-rows
    to the first real heading. Also returns the nearest text above in the cell's own column.
    """
    def idx(c):
        n = 0
        for ch in c:
            n = n * 26 + ord(ch) - 64
        return n

    def norm(t):
        return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", t.lower())).strip()

    m = re.match(r"([A-Z]+)(\d+)", coord)
    col, row = m.group(1), int(m.group(2))
    ci = idx(col)

    def row_labels(r):
        return [t.strip() for (c, rr), t in sorted(texts.items(), key=lambda kv: idx(kv[0][0]))
                if rr == r and idx(c) < ci and t.strip()]

    found = []
    own = row_labels(row)
    if not own or all(_GENERIC_SUBLABEL_RE.match(norm(t)) for t in own):
        for r in range(row - 1, max(row - max_up, 0), -1):
            labels = row_labels(r)
            if not labels:
                continue
            if all(_GENERIC_SUBLABEL_RE.match(norm(t)) for t in labels):
                continue
            found.extend(labels)
            break
    for r in range(row - 1, max(row - max_up, 0), -1):
        t = texts.get((col, r), "").strip()
        if t:
            found.append(t)
            break
    return found

def ai_fill_workbook(
    file_bytes: bytes,
    filename: str,
    company_context: dict,
    db: Session,
    workbook_form_json: dict | None = None,
    contact_scope: str | None = None,
    client_memory=None,
) -> tuple[dict, dict, str, dict, dict, list]:
    """client_memory: the client's past PQs (services/client_memory.py), a hidden knowledge base. Cells the
    company data leaves empty are answered from it when a past PQ asked the same question."""
    from services.field_matcher import FieldMatcher, extract_candidates_from_map
    from services.contacts import scoped_company_fields, asks_for_contact_person_2
    from models.database import CompanyField
    try:
        matcher = FieldMatcher(db, fields=scoped_company_fields(db.query(CompanyField).all(), contact_scope))
    except Exception as e:
        print("Could not load matcher:", e)
        matcher = None

    sheet_maps, protected_cells_by_sheet, sheet_states, vertical_blocks_by_sheet = excel_to_all_sheet_maps(file_bytes)
    try:
        layout_by_sheet = analyze_workbook_layout(file_bytes)   # answer slots per sheet (cached)
    except Exception as e:
        print(f"[WARN] Layout analysis failed: {e}")
        layout_by_sheet = {}
    if workbook_form_json is None:
        workbook_form_json = build_workbook_form_json(file_bytes, sheet_maps)

    sheet_status = {}
    sheet_column_policies = {}
    sheet_table_info = {}

    sheets_to_analyze = []
    for sheet_name, cmap in sheet_maps.items():
        state = sheet_states.get(sheet_name, 'visible')
        if state in ('hidden', 'veryHidden'):
            sheet_status[sheet_name] = 'INFO_ONLY'
            print(f"[Classify] '{sheet_name}' is {state} -> skipping classification, marking INFO_ONLY")
        else:
            sheets_to_analyze.append((sheet_name, cmap))

    # FIX (P1 -- request-timeout / slow-UX risk): these per-sheet analysis calls
    # are independent of each other and touch no shared DB/session state, so run
    # them concurrently instead of one-by-one -- for a multi-tab form this turns
    # N sequential round trips into roughly one round trip's worth of wall time.
    if sheets_to_analyze:
        with ThreadPoolExecutor(max_workers=min(8, len(sheets_to_analyze))) as executor:
            future_to_sheet = {
                executor.submit(analyze_sheet, sheet_name, cmap): sheet_name
                for sheet_name, cmap in sheets_to_analyze
            }
            for future in as_completed(future_to_sheet):
                sheet_name = future_to_sheet[future]
                analysis = future.result()
                status = analysis["classification"]
                slots = layout_by_sheet.get(sheet_name) or {}
                answer_boxes = sum(1 for s in slots.values() if s["kind"] in ("text", "grid", "tick", "choice"))
                if status != "FILLABLE" and answer_boxes >= 3:
                    # The form's own layout has answer boxes on this sheet: never skip it as "info only"
                    # (a misjudged sheet came out of the final Excel completely blank).
                    print(f"[Classify] '{sheet_name}' was {status} but has {answer_boxes} answer boxes -> FILLABLE")
                    status = "FILLABLE"
                sheet_status[sheet_name] = status
                print(f"[Classify] '{sheet_name}' -> {status}")
                if status == "FILLABLE":
                    sheet_column_policies[sheet_name] = {
                        "fillable": analysis["fillable_columns"],
                        "reserved": analysis["reserved_columns"],
                    }
                    sheet_table_info[sheet_name] = analysis["table_info"]
                    print(f"[Classify Columns] '{sheet_name}' -> fillable: {analysis['fillable_columns']}, reserved: {analysis['reserved_columns']}")

    # Preserve original workbook sheet order (thread completion order is
    # nondeterministic) for all downstream processing.
    fillable_sheets = [sn for sn in sheet_maps if sheet_status.get(sn) == "FILLABLE"]

    if not fillable_sheets:
        return {}, sheet_status, "", {}, {}, []

    try:
        images_by_sheet, tmpdir = excel_to_images_per_sheet(file_bytes, filename)
    except Exception as e:
        # LibreOffice/Poppler missing or broken: carry on without sheet images rather than failing the form.
        print(f"[WARN] Sheet images unavailable, filling from the cell map only: {e}")
        images_by_sheet, tmpdir = {}, tempfile.mkdtemp()

    layout_wb = None                 # opened only if a sheet has grids to turn into project tables
    all_fills = {}
    fill_sources = {}
    match_summary = {"alias_matched": 0, "ai_guessed": 0, "sheets_skipped_vision_call": []}
    pending_project_tables = []

    try:
        for sheet_name in fillable_sheets:
            cmap = sheet_maps[sheet_name]
            resolved_cells = {}
            policy = sheet_column_policies.get(sheet_name, {})
            reserved_cols = policy.get("reserved", [])
            fillable_cols = policy.get("fillable", [])
            sheet_form_json = (workbook_form_json or {}).get("sheets", {}).get(sheet_name, {})
            fields_by_cell = _form_fields_by_cell(sheet_form_json)
            
            def is_allowed_col(coord):
                col_letter = re.match(r'^([A-Z]+)', coord).group(1)
                if reserved_cols and col_letter in reserved_cols:
                    return False
                # Only the columns the model marks as the client's own (reserved) are skipped. A whitelist
                # of "fillable" columns used to apply too, but the model's list changes from run to run
                # and sometimes names the label columns and omits the answer column, which then
                # filled almost nothing.
                return True

            if sheet_name not in protected_cells_by_sheet:
                protected_cells_by_sheet[sheet_name] = set()

            vblocks = vertical_blocks_by_sheet.get(sheet_name, [])
            for vb in vblocks:
                print(f"  [Vertical Table Mode] '{sheet_name}' section '{vb['subheading']}' -> "
                      f"{len(vb['block_start_rows'])} repeating blocks detected deterministically "
                      f"(type={vb['table_type']})")
                pending_project_tables.append({
                    "sheet_name": sheet_name,
                    "table_type": vb["table_type"],
                    "subheading": vb["subheading"],
                    "layout": "vertical",
                    "answer_column": vb["answer_column"],
                    "block_start_rows": vb["block_start_rows"],
                    "rows_per_block": vb["rows_per_block"],
                    "field_row_offsets": vb["field_row_offsets"],
                    "available_row_count": len(vb["block_start_rows"]),
                    "max_rows": None,
                    "status_filter": vb.get("status_filter") or _status_from_heading(vb.get("subheading")),
                })
                for block_start in vb["block_start_rows"]:
                    for offset in range(vb["rows_per_block"]):
                        protected_cells_by_sheet[sheet_name].add(f"{vb['answer_column']}{block_start + offset}")

            vblock_rows = {bs + o for vb in vblocks for bs in vb["block_start_rows"] for o in range(vb["rows_per_block"])}
            if True:
                # Other tables on the sheet still count; only ones over the vertical blocks are skipped.
                # Reuse the project-table detection already produced by the
                # combined analyze_sheet() call above -- no second AI call needed.
                for table_info in sheet_table_info.get(sheet_name, []) or []:
                    table_info = normalize_detected_table_info(table_info, cmap)
                    if not table_info.get("is_project_table"):
                        continue
                    print(f"  [Table Mode] '{sheet_name}' has a Project Table ('{table_info.get('subheading')}'). Adding to pending_project_tables.")
                    start_row = table_info.get("start_row", 1)
                    mapping = table_info.get("mapping", {})

                    first_col = next(iter(mapping.values())) if mapping else None
                    if first_col:
                        # The model often reports the header row itself as start_row; the first
                        # data row is the first row under it whose cells are blank.
                        for _ in range(4):
                            if f"[{first_col}{start_row}]=EMPTY" in cmap or not re.search(rf"\[{first_col}{start_row}\]=", cmap):
                                break
                            start_row += 1
                    available_rows = table_row_capacity(file_bytes, cmap, sheet_name, mapping, start_row) if mapping else []
                    if vblock_rows and (start_row in vblock_rows or set(available_rows) & vblock_rows):
                        print(f"  [Table Mode] '{sheet_name}' table '{table_info.get('subheading')}' is the vertical "
                              f"block table already found -> not added twice")
                        continue

                    pending_project_tables.append({
                        "sheet_name": sheet_name,
                        "table_type": table_info.get("table_type", "project_details"),
                        "subheading": table_info.get("subheading"),
                        "start_row": start_row,
                        "mapping": mapping,
                        "available_row_count": len(available_rows),
                        "max_rows": table_info.get("max_rows"),
                        "status_filter": table_info.get("status_filter"),
                        "sector_hint": table_info.get("sector_hint"),
                        "scope_hint": table_info.get("scope_hint"),
                        "years_back": table_info.get("years_back"),
                        "amount_unit": table_info.get("amount_unit"),
                    })

                    for r in available_rows:
                        for c_letter in mapping.values():
                            protected_cells_by_sheet[sheet_name].add(f"{c_letter}{r}")

            # Grids the layout found that no detected table covers become project tables too.
            try:
                sheet_slots = layout_by_sheet.get(sheet_name) or {}
                if any(s["kind"] == "grid" for s in sheet_slots.values()):
                    if layout_wb is None:
                        layout_wb = openpyxl.load_workbook(io.BytesIO(file_bytes))
                    covered = set()
                    for pt in pending_project_tables:
                        if pt.get("sheet_name") != sheet_name:
                            continue
                        if pt.get("layout") == "vertical":
                            covered |= {bs + o for bs in pt["block_start_rows"] for o in range(pt["rows_per_block"])}
                        else:
                            covered |= set(range(pt.get("start_row") or 0, (pt.get("start_row") or 0) + max(1, pt.get("available_row_count") or 0)))
                    for gt in grid_project_tables(layout_wb[sheet_name], sheet_slots):
                        if set(gt["rows"]) & covered:
                            continue
                        print(f"  [Table Mode] '{sheet_name}' grid '{gt['subheading'][:50]}' -> project table "
                              f"({len(gt['rows'])} rows, fields {list(gt['mapping'])})")
                        pending_project_tables.append({
                            "sheet_name": sheet_name, "table_type": gt["table_type"], "subheading": gt["subheading"],
                            "start_row": gt["start_row"], "mapping": gt["mapping"],
                            "available_row_count": len(gt["rows"]), "max_rows": None,
                            "status_filter": gt["status_filter"], "sector_hint": None, "scope_hint": None,
                            "years_back": None, "amount_unit": None,
                        })
                        for r in gt["rows"]:
                            for c_letter in gt["mapping"].values():
                                protected_cells_by_sheet[sheet_name].add(f"{c_letter}{r}")
            except Exception as e:
                print(f"[WARN] Grid tables on '{sheet_name}' not added: {e}")

            if matcher:
                sheet_texts = _cell_texts(cmap)
                pq_facts = Facts(matcher.fields)
                candidates = extract_candidates_from_map(cmap)
                layout_slots = layout_by_sheet.get(sheet_name) or {}
                if layout_slots:
                    # Each answer slot already knows its question; nearby-cell guessing can pick
                    # up a ":" or a neighbouring label instead.
                    candidates = {coord: [s["label"]] for coord, s in layout_slots.items()
                                  if s["kind"] in ("text", "doc") and s["label"]}
                for coord, labels in candidates.items():
                    if coord in protected_cells_by_sheet.get(sheet_name, set()):
                        continue
                    if not is_allowed_col(coord):
                        continue
                    field_context = fields_by_cell.get(coord, {})

                    # FIX (P0 -- "DIN everywhere" bug, path 2): the section name used
                    # to be smuggled into context_labels itself (not just passed as
                    # the separate `section` arg), which re-contaminates the fuzzy
                    # query even after _match_company_context_value stopped
                    # concatenating `section` internally. Also strip any residual
                    # "--- Section: ... ---" banner text that can leak in via
                    # row_context when a fillable cell shares a row with a header.
                    def _clean_context_text(v):
                        s = str(v or "").strip()
                        if not s or (s.startswith("--- Section:") and s.endswith("---")):
                            return ""
                        return s

                    raw_context_labels = (
                        labels +
                        field_context.get("labels", []) +
                        [field_context.get("row_context", "")]
                        # NOTE: field_context["section"] is deliberately NOT included
                        # here -- it's passed separately as `section` below, used only
                        # for search ordering, never blended into the matched text.
                    )
                    context_labels = list(dict.fromkeys(
                        cleaned for cleaned in (_clean_context_text(l) for l in raw_context_labels) if cleaned
                    ))
                    section = field_context.get("section", "")

                    # A sub-row that is only a year ("2022-2023") belongs to the question above it
                    # ("Annual Turn over (Lacs)" vs "Profit of firm (Lacs)"). Without that question the
                    # same year label matched whichever figure was found first, so the profit rows were
                    # filled with turnover. Put the group question in front of the year.
                    year_only_cell = False
                    group_text = ""
                    if any(_YEAR_ONLY_RE.match(l.strip()) for l in context_labels):
                        group = _group_question(sheet_texts, coord)
                        if group:
                            year_only_cell = True
                            group_text = group
                            context_labels = [f"{group} {l}" if _YEAR_ONLY_RE.match(l.strip()) else l for l in context_labels]
                            section = group

                    # Details first. "Attached" alone only when the question asks for nothing but a
                    # document -- judged from the question's own words, never the sheet title or a column
                    # heading (a "Document Checklist" title turned every answer into "Attached").
                    slot = layout_slots.get(coord) if layout_slots else None
                    question_only = (slot.get("question") or slot["label"]) if slot else " ".join(context_labels)
                    wants_detail, wants_doc = question_wants(question_only)
                    if slot is not None and slot["kind"] == "doc":
                        if wants_doc:
                            resolved_cells[coord] = "Attached"
                            fill_sources[f"{sheet_name}!{coord}"] = "attachment_default"
                            match_summary["alias_matched"] += 1
                        continue
                    if wants_doc and not wants_detail:
                        resolved_cells[coord] = "Attached"
                        fill_sources[f"{sheet_name}!{coord}"] = "attachment_default"
                        match_summary["alias_matched"] += 1
                        continue

                    financial_value = _match_financial_record(context_labels, section, db)
                    if financial_value:
                        resolved_cells[coord] = financial_value
                        fill_sources[f"{sheet_name}!{coord}"] = "financial_match"
                        match_summary["alias_matched"] += 1
                        continue

                    # Deterministic rules for common questions (no AI involved).
                    rule_group = group_text or (_group_question(sheet_texts, coord, exclude=set(l.strip() for l in context_labels)) or "")
                    rule_value = resolve_by_rules(context_labels, rule_group, section, pq_facts)
                    if rule_value:
                        resolved_cells[coord] = rule_value
                        fill_sources[f"{sheet_name}!{coord}"] = "rule_match"
                        match_summary["alias_matched"] += 1
                        continue

                    if year_only_cell:
                        # A bare year can only be answered from the financial records for that exact
                        # year. A loose text match on the year alone returns whatever figure was once
                        # saved under it (it filled "Profit" with turnover), so leave it blank instead.
                        # The one exception is turnover: the company data keeps it under each year's label.
                        if re.search(r"turn ?over|sales|revenue", group_text, re.I):
                            year_label = next((m.group(0) for m in (re.search(r"(?:fy\s*)?\d{4}\s*[-/]\s*\d{2,4}", l, re.I) for l in context_labels) if m), "")
                            turnover = turnover_for_year(year_label, pq_facts)
                            if turnover:
                                resolved_cells[coord] = turnover
                                fill_sources[f"{sheet_name}!{coord}"] = "rule_match"
                                match_summary["alias_matched"] += 1
                        continue

                    context_value = _match_company_context_value(context_labels, section, company_context)
                    if context_value:
                        resolved_cells[coord] = context_value
                        fill_sources[f"{sheet_name}!{coord}"] = "context_match"
                        match_summary["alias_matched"] += 1
                        continue

                    best_match = None
                    for label in context_labels:
                        m = matcher.match(label, threshold=88)
                        if m and (not best_match or m.score > best_match.score):
                            best_match = m
                    if best_match:
                        resolved_cells[coord] = best_match.value
                        fill_sources[f"{sheet_name}!{coord}"] = "alias_match"
                        match_summary["alias_matched"] += 1
                        continue

                    # Fallbacks that still need no AI: a stored label/alias that appears in the question,
                    # then "Attached" when the question asks for a document.
                    alias_value = contained_alias_match(context_labels, pq_facts)
                    if alias_value:
                        resolved_cells[coord] = alias_value
                        fill_sources[f"{sheet_name}!{coord}"] = "alias_contained"
                        match_summary["alias_matched"] += 1
                        continue
                    # no detail in the company data: "Attached" if the question also wants a document
                    if wants_doc and (asks_for_document(question_only) or asks_for_document(" ".join(context_labels))
                                      or question_wants(question_only)[1]):
                        resolved_cells[coord] = "Attached"
                        fill_sources[f"{sheet_name}!{coord}"] = "attachment_default"
                        match_summary["alias_matched"] += 1

            # Past PQs of the same client: only cells the company data left empty, and only where a past PQ
            # asked the same question (services/client_memory.py decides; when in doubt it answers nothing).
            if client_memory is not None and client_memory.forms:
                labels_by_cell = extract_candidates_from_map(cmap)
                for coord, s in (layout_by_sheet.get(sheet_name) or {}).items():
                    if s.get("label") and s["kind"] in ("text", "doc"):
                        labels_by_cell[coord] = [s["label"]]
                protected_now = protected_cells_by_sheet.get(sheet_name, set())
                for m_empty in re.finditer(r"\[([A-Z]+\d+)\]=EMPTY", cmap):
                    coord = m_empty.group(1)
                    if coord in resolved_cells or coord in protected_now or not is_allowed_col(coord):
                        continue
                    ctx = fields_by_cell.get(coord, {})
                    labels = [str(l).strip() for l in list(labels_by_cell.get(coord, [])) + list(ctx.get("labels", []))]
                    labels = list(dict.fromkeys(l for l in labels if l and not l.startswith("--- Section:")))
                    context = " ".join(x for x in (ctx.get("row_context", ""), ctx.get("section", "")) if x)
                    earlier = client_memory.answer(sheet_name, coord, labels, context)
                    if earlier:
                        resolved_cells[coord] = earlier
                        fill_sources[f"{sheet_name}!{coord}"] = "previous_pq"

            protected_set = protected_cells_by_sheet.get(sheet_name, set())
            filtered_cmap_lines = []
            for line in cmap.split('\n'):
                for coord in resolved_cells.keys():
                    line = re.sub(fr'\[{coord}\]=EMPTY', f"[{coord}]='(Already Answered)'", line)
                
                def remove_reserved(m):
                    coord = m.group(1)
                    if not is_allowed_col(coord):
                        return ""
                    if coord in protected_set:
                        return "[" + coord + "]='(Reserved for project/reference picker)'"
                    return m.group(0)
                line = re.sub(r'\[([A-Z]+\d+)\]=EMPTY', remove_reserved, line)
                line = re.sub(r'\s+', ' ', line).strip()
                
                if line:
                    filtered_cmap_lines.append(line)
            filtered_cmap = "\n".join(filtered_cmap_lines)

            if "EMPTY" not in filtered_cmap:
                print(f"[Pass1] Sheet '{sheet_name}' fully resolved without vision call")
                match_summary["sheets_skipped_vision_call"].append(sheet_name)
                all_fills[sheet_name] = resolved_cells
                continue

            layout_slots = layout_by_sheet.get(sheet_name) or {}
            if layout_slots:
                open_slots = {k: v for k, v in layout_slots.items()
                              if k not in resolved_cells and k not in protected_set}
                filtered_cmap = filtered_cmap + "\n" + slot_hint_block(open_slots)

            b64_images = []
            for path in images_by_sheet.get(sheet_name, []):
                with open(path, "rb") as f:
                    b64_images.append(base64.standard_b64encode(f.read()).decode("utf-8"))
            
            ai_fills = ai_fill_sheet(
                sheet_name, b64_images, filtered_cmap, company_context,
                protected_cells=protected_cells_by_sheet.get(sheet_name, set()),
                reserved_cols=reserved_cols,
                fillable_cols=fillable_cols,
                sheet_form_json=sheet_form_json
            )
            
            for k in ai_fills.keys():
                fill_sources[f"{sheet_name}!{k}"] = "gpt4o_vision"
            match_summary["ai_guessed"] += len(ai_fills)

            all_fills[sheet_name] = {**resolved_cells, **ai_fills}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    # Every value onto its answer slot (services/form_layout.py): values aimed at labels, criteria
    # columns or the margin are dropped, one value per box, one mark per Yes/No or option group.
    for sn in list(all_fills):
        slots = layout_by_sheet.get(sn) or {}
        if not slots:
            continue
        before = dict(all_fills[sn])
        all_fills[sn] = normalize_fills_to_slots(sn, before, slots, keep=protected_cells_by_sheet.get(sn, set()))
        for k in before:
            if k not in all_fills[sn]:
                src = fill_sources.pop(f"{sn}!{k}", None)
                for nk in all_fills[sn]:
                    if nk not in before and f"{sn}!{nk}" not in fill_sources:
                        fill_sources[f"{sn}!{nk}"] = src or "layout_moved"
                        break

    # Keep answers in the response column: nothing goes into a label column the form left blank.
    try:
        wb_guard = openpyxl.load_workbook(io.BytesIO(file_bytes))
        for sn in list(all_fills):
            if sn in wb_guard.sheetnames:
                before = dict(all_fills[sn])
                moves = []
                all_fills[sn] = remap_to_response_column(wb_guard[sn], before, moves=moves)
                for k in before:
                    if k not in all_fills[sn]:
                        src = fill_sources.pop(f"{sn}!{k}", None)
                        for old, new in moves:
                            if old == k and src:
                                fill_sources[f"{sn}!{new}"] = src
    except Exception as e:
        print(f"[WARN] Response-column guard skipped: {e}")

    for sn in list(all_fills):
        all_fills[sn] = {k: v for k, v in fix_units(sheet_maps[sn], all_fills[sn]).items() if str(v).strip() != ""}

    # Contact Person-2 is typed in by hand on every form: whatever filled those cells (a rule, a
    # fuzzy match or the AI copying Contact Person-1) is removed so they reach the Review step blank.
    for sn in list(all_fills):
        texts = _cell_texts(sheet_maps[sn])
        candidates = extract_candidates_from_map(sheet_maps[sn])
        by_cell = _form_fields_by_cell((workbook_form_json or {}).get("sheets", {}).get(sn, {}))
        empty = {(m.group(1), int(m.group(2))) for m in re.finditer(r"\[([A-Z]+)(\d+)\]=EMPTY", sheet_maps[sn])}
        for coord in list(all_fills[sn]):
            ctx = by_cell.get(coord, {})
            labels = list(candidates.get(coord, [])) + list(ctx.get("labels", [])) + [ctx.get("row_context", "")]
            labels += _headings_over_cell(texts, empty, coord)
            if asks_for_contact_person_2(labels):
                del all_fills[sn][coord]
                fill_sources.pop(f"{sn}!{coord}", None)
                print(f"[Contact] '{sn}'!{coord} is Contact Person-2 -> left blank for typing")

    # Fixed rules (TIN -> GST, postal address, turnover / profit-loss by year, and the balance-sheet
    # figures that are always left for the person): last, so nothing above overrides them.
    try:
        wb_rules = openpyxl.load_workbook(io.BytesIO(file_bytes))
        for sn in list(all_fills):
            slots = layout_by_sheet.get(sn) or {}
            if slots:
                ws_r = wb_rules[sn] if sn in wb_rules.sheetnames else None
                left = apply_fixed_pq_rules(sn, all_fills[sn], slots, ws_r, db, fill_sources,
                                            protected=protected_cells_by_sheet.get(sn, set()))
                got = apply_company_data_matches(sn, all_fills[sn], slots, db, fill_sources,
                                                 protected=protected_cells_by_sheet.get(sn, set()), skip=left, ws=ws_r)
                if got:
                    print(f"  [Company Data] '{sn}': {got} answers taken straight from Company Data")
    except Exception as e:
        print(f"[WARN] Fixed PQ rules skipped: {e}")

    combined_map = "\n".join(
        f"--- SHEET: {sn} ---\n{sheet_maps[sn]}" for sn in fillable_sheets
    )
    return all_fills, sheet_status, combined_map, match_summary, fill_sources, pending_project_tables


# ── Fixed PQ rules (applied last, after the AI and every matcher) ──────────────────────────────
# 1. "TIN No."                      -> the company's GST number
# 2. Total / current assets, total / current liabilities, profit before / after tax
#                                   -> never filled automatically (any year): left for the person
# 3. Turnover, Profit / Loss        -> from the financial records, for the year the form asks
# 4. Postal / correspondence address -> the company address
# 5. Legal entity name / registered name / legal name -> the registered name (they are the same)
# 6. GST / PAN (and CIN when asked with them) -> always filled from the company data, one or several
#    in one box ("GST and PAN details" -> "GSTIN: ..., PAN: ...")
# 7. Years in operation / business / since establishment -> counted from 1996 (HTL was established in
#    1996); "Year of establishment" / "Established in" -> 1996. Registration / incorporation years are
#    not touched (the company was incorporated later; those come from Company Data).
# 8. Fax (Fax No. / Fax Nos. / Fax Nbr/s / Fax #) -> the company fax number; "Telephone & Fax" ->
#    both. Only in the company's own boxes: a project table's "Telephone # & Fax #" column is the
#    client's contact and is left to the project data.
# 9. Any address (Address, Legal / Office / Registered address, Registered Office ...) -> the
#    registered address; "Business Address" and a city's address (Pune / Delhi ...) use their own
#    Company Data fields. Not e-mail / web / bank / site / client / person addresses.
# 10. Every other question that clearly is a Company Data field gets that field's value
#    (apply_company_data_matches, after the rules).
MANUAL_FINANCIAL_RE = re.compile(
    r"\b(total|current)\s+(assets?|liabilit(y|ies))\b|\bprofits?\s+(before|after)\s+tax(es|ation)?\b|"
    r"\bp\s*b\s*t\b|\bp\s*a\s*t\b", re.I)
TIN_RE = re.compile(r"\btin\b", re.I)
GST_RE = re.compile(r"\bgstin\b|\bgst\b|goods\s+and\s+services\s+tax", re.I)
GST_NOT_ID_RE = re.compile(r"\bgst\b[^.\n]{0,15}(%|rate|percent|amount|charge|value|extra|inclusive|exclusive)|"
                           r"(inclusive|exclusive|excluding|including|plus|without|with)\s+(of\s+)?gst", re.I)
PAN_RE = re.compile(r"\bpan\b(?!\s*-?\s*india)|permanent\s+account\s+number", re.I)
CIN_RE = re.compile(r"\bcin\b|corporate\s+identi(ty|fication)\s+number", re.I)
ADDRESS_RE = re.compile(r"\badd?res+(es)?\b|\b(registered|head|corporate|regd\.?)\s+office\b", re.I)
ADDRESS_NOT_COMPANY_RE = re.compile(
    r"e-?\s*mail|\bweb|\burl\b|\bip\b|\bbank|\bbranch|\bsite\b|project|client|delivery|consultant|architect|"
    r"\bpmc\b|contact\s+person|\bperson|proprietor|director|owner|referee|reference|employer|supplier|vendor'?s?\s+bank|"
    r"permanent|residential\s+address|correspondent\s+bank", re.I)
FAX_RE = re.compile(r"\bfax\b|\bfacsimile\b", re.I)
PHONE_RE = re.compile(r"\b(tel|telephone|phone|landline)\b", re.I)
ESTABLISHED_YEAR = 1996
YEARS_COUNT_RE = re.compile(
    r"\b(no\.?|number)\s+of\s+years\b|\byears\s+(of|in)\s+(operation|operations|existence|business|establishment|service)\b|"
    r"\bhow\s+many\s+years\b|\byears\s+since\s+(establishment|inception|incorporation)\b|"
    r"\bage\s+of\s+(the\s+)?(company|firm|organi[sz]ation|business)\b|\byears\s+in\s+the\s+(industry|field|market)\b|"
    r"\b(company|firm|organi[sz]ation)'?s?\s+(experience|existence)\b", re.I)
YEARS_PERSON_RE = re.compile(r"engineer|manager|staff|personnel|supervisor|employee|person|team|member|key\s+people|cv", re.I)
EST_YEAR_RE = re.compile(r"\byear\s+of\s+(establishment|founding|foundation|inception)\b|\bestablishment\s+(year|date)\b|"
                         r"\bestablished\s+(in|on|year|since)\b|\bdate\s+of\s+(establishment|inception)\b|"
                         r"\bfounded\s+(in|on|year)\b|\byear\s+established\b|^\s*established\s*$", re.I)
LEGAL_NAME_RE = re.compile(r"\blegal\s+(entity\s+)?name\b|\bname\s+of\s+(the\s+)?legal\s+entity\b|"
                           r"\bregistered\s+(company\s+|firm\s+)?name\b", re.I)
POSTAL_RE = re.compile(r"\b(postal|mailing|correspondence|communication)\s+address\b|address\s+for\s+(correspondence|communication)", re.I)
TURNOVER_RE = re.compile(r"\bturn\s*-?\s*over\b|\brevenue\b|\bsales\b", re.I)
PROFIT_LOSS_RE = re.compile(r"\bprofit\s*(/|or|&|and)?\s*loss\b|\bnet\s+profit\b|\bp\s*&\s*l\b", re.I)
_FY_RE = re.compile(r"(?:fy\s*)?((?:19|20)\d{2})\s*[-/–]\s*((?:19|20)?\d{2})\b", re.I)


def _fy_start(text: str):
    """First financial year written in the text, as its start year: "FY 2024-2025", "2022-23",
    "FY 2022 - 2023" -> 2024 / 2022 / 2022."""
    for m in _FY_RE.finditer(str(text or "")):
        a, b = int(m.group(1)), m.group(2)
        b = int(b) if len(b) == 4 else (a // 100) * 100 + int(b)
        if b == a + 1:
            return a
    return None


def _record_fy_start(fy: str):
    t = str(fy or "")
    m = re.search(r"(\d{2,4})\s*[-/]\s*(\d{2,4})", t)
    if not m:
        return None
    a = int(m.group(1))
    return a + 2000 if a < 100 else a


def _block_heading(ws, coord: str):
    """For an answer box whose label is only a year ("2022-23 INR"), the heading of its block:
    the first text above the label in the label's column ("Company Turnover", "Profit/Loss ...")."""
    from openpyxl.utils import column_index_from_string
    m = re.match(r"([A-Z]+)(\d+)$", coord)
    if not m:
        return ""
    col, row = column_index_from_string(m.group(1)), int(m.group(2))
    label_col = None
    for cc in range(col - 1, 0, -1):
        v = ws.cell(row, cc).value
        if isinstance(v, str) and v.strip() and v.strip() not in (":", "-"):
            label_col = cc
            break
    if not label_col:
        return ""
    for rr in range(row - 1, max(0, row - 8), -1):
        v = ws.cell(rr, label_col).value
        if isinstance(v, str) and v.strip() and v.strip() not in (":", "-"):
            if _fy_start(v) is not None and len(v.strip()) < 25:
                continue                     # another year row of the same block
            return v.strip()
    return ""


def _money(value_cr: float, unit_text: str) -> str:
    """A crore figure written in the unit the form asks for."""
    t = (unit_text or "").lower()
    if re.search(r"'?000s?\b|thousand", t):
        return f"{value_cr * 10000:,.0f}"
    if re.search(r"\blakh|\blac\b|\blacs\b", t):
        return f"{value_cr * 100:,.2f}"
    if re.search(r"\bcr\b|crore", t):
        return f"{value_cr:,.2f}"
    return f"INR {value_cr:,.2f} Cr"


_MATCH_STOP = {"the", "of", "your", "our", "company", "company's", "companys", "firm", "organisation", "organization",
               "please", "provide", "mention", "give", "details", "detail", "in", "for", "a", "an", "and", "is", "are",
               "if", "any", "applicable", "enter", "state", "to", "be", "by", "with", "on", "as", "per"}
_MATCH_SYNONYMS = [(r"\bnumber\b|\bnbr\b|\bnum\b|#", " no "), (r"\bregistration\b|\bregn\b|\bregd\b", " reg "),
                   (r"\btele(phone)?\b|\bphone\b|\bph\b", " tel "), (r"\be-?mail\b", " email "),
                   (r"\bwebsite\b|\bweb\s*site\b|\burl\b", " website "), (r"\byrs?\b", " years "),
                   (r"\bestd\b|\bestablished\b|\bestablishment\b", " establishment "),
                   (r"\bbusiness\b|\bbuniness\b|\bbussiness\b", " business ")]


def _match_words(text: str) -> list:
    t = str(text or "").lower()
    t = re.sub(r"^\s*(\(?[a-z0-9]{1,3}[.)]\s*)+(?=[a-z])", " ", t)        # "5.", "1.1", "a)" numbering
    t = re.sub(r"\(.*?\)", " ", t)                                       # "(Also, pl enclose photo copy)"
    for rx, rep_ in _MATCH_SYNONYMS:
        t = re.sub(rx, rep_, t)
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return [w for w in t.split() if w and w not in _MATCH_STOP]


PERSON_HEADING_RE = re.compile(r"contact|person|director|owner|partner|proprietor|secondary|primary|personnel|"
                               r"representative|signatory|key\s+position|principal|in-?charge|manager|engineer", re.I)
GENERIC_PERSON_FIELD_RE = re.compile(r"^\s*(name|designation|e-?\s*mail(\s+id)?|mobile(\s+no\.?)?|tel(ephone)?(\s+no\.?)?|"
                                     r"phone(\s+no\.?)?|contact(\s+no\.?)?|add?res+)\s*[:.]?\s*$", re.I)


COMPANY_ONLY_RE = re.compile(r"\bfax\b|website|\bgst|\bpan\b|\bcin\b|registration|regn|add?res+|establish|turnover|"
                             r"incorporat|\bpf\b|\besi\b|nature\s+of", re.I)


def _in_person_block(ws, coord: str) -> bool:
    """A box labelled just "E-mail" / "Mobile" / "Designation" / "Address" that sits under a person's
    heading ("Contact Person", "Principal owner/Director", "Secondary Contact") is that person's, not
    the company's. Looks up the label column until a blank row ends the block."""
    if ws is None:
        return False
    from openpyxl.utils import column_index_from_string
    m = re.match(r"([A-Z]+)(\d+)$", coord)
    if not m:
        return False
    col, row = column_index_from_string(m.group(1)), int(m.group(2))
    texts_left = lambda r: [str(ws.cell(r, cc).value) for cc in range(1, col) if str(ws.cell(r, cc).value or "").strip()]
    under_person = False
    for rr in range(row - 1, max(0, row - 7), -1):
        t = texts_left(rr)
        if not t:
            break                               # blank row: the block ended
        if any(PERSON_HEADING_RE.search(x) for x in t) and not any(GENERIC_PERSON_FIELD_RE.match(x) for x in t):
            under_person = True
            break
    if not under_person:
        return False
    # ...unless the list carries on with company-only items (WOLP: "Contact Person & Title",
    # Telephone, Email, Fax, Website, GST Number): then it is the company's list
    for rr in range(row + 1, row + 9):
        t = texts_left(rr)
        if not t:
            break
        if any(COMPANY_ONLY_RE.search(x) for x in t):
            return False
    return True


def apply_company_data_matches(sn, fills, slots, db, fill_sources, protected=(), skip=(), ws=None):
    """Rule 10: a PQ question that clearly is one of the Company Data fields gets that field's value.

    Strong match (same words once numbering, punctuation and synonyms like Regn/Registration, No./
    Number, Tel/Phone are evened out): the Company Data value is used even over the AI's answer.
    Close match (all the field's words are in a short question): used only where the box is empty.
    Contact persons (chosen per scope), turnover tables (rule 3), the rules above and anything
    left for the person on purpose are not touched. Learned entries named after a cell ("MEP!N50")
    are ignored.
    """
    from models.database import CompanyField
    from rapidfuzz import fuzz
    fields = []
    for f in db.query(CompanyField).all():
        v = (f.value or "").strip()
        if not v or re.match(r"^[^!]+![a-z]{1,3}\d+$", f.field_key or "", re.I):
            continue
        cat = (f.category or "").lower()
        if "contact person" in cat or cat.startswith("financials turnover"):
            continue
        labels = [f.field_label or ""] + [a for a in (f.aliases or []) if isinstance(a, str)]
        for lab in labels:
            w = _match_words(lab)
            if w:
                fields.append((w, v, f.field_key))
    if not fields:
        return 0
    n = 0
    for coord, slot in slots.items():
        if slot.get("kind") != "text" or coord in protected or coord in skip:
            continue
        key = f"{sn}!{coord}"
        if str(fill_sources.get(key, "")).startswith("rule_"):
            continue
        own = " ".join(str(x) for x in (slot.get("label"), slot.get("question")) if x)
        q = _match_words(own)
        if not q or len(q) > 14:
            continue
        if GENERIC_PERSON_FIELD_RE.match(slot.get("label") or "") and _in_person_block(ws, coord):
            continue                            # a contact person's e-mail / mobile, not the company's
        best, best_score, strong = None, 0, False
        for w, v, fk in fields:
            a, b = " ".join(q), " ".join(w)
            if a == b:
                score, is_strong = 101, True
            else:
                score = fuzz.token_sort_ratio(a, b)
                is_strong = score >= 95 and min(len(a), len(b)) >= 6
                if not is_strong:
                    # every word of the field in a short question ("ESI Reg No of the firm")
                    if len(w) >= 2 and set(w) <= set(q) and len(q) <= len(w) + 3:
                        score = 90
                    elif score < 92 or min(len(a), len(b)) < 6:
                        continue
            if score > best_score:
                best, best_score, strong = (v, fk), score, is_strong
        if not best:
            continue
        if strong or not str(fills.get(coord) or "").strip():
            if fills.get(coord) != best[0]:
                fills[coord] = best[0]
                fill_sources[key] = f"company_data:{best[1]}"
                n += 1
    return n


def apply_fixed_pq_rules(sn, fills, slots, ws, db, fill_sources, protected=()):
    """The four rules above, on one sheet's fills. Returns the cells left blank on purpose
    (rule 2, and 3 when the year has no figure) so they show up as "Needs your input"."""
    from models.database import CompanyField, FinancialRecord
    fields = {f.field_key: (f.value or "").strip() for f in db.query(CompanyField).all()}
    gst = next((fields[k] for k in ("gstin", "gst_regn_no.", "gst_number", "gst_no", "gst") if fields.get(k)), "")
    address = next((fields[k] for k in ("registered_address", "address", "business_address", "office_address") if fields.get(k)), "")
    legal_name = next((fields[k] for k in ("registered_name", "legal_entity_name", "legal_name", "company_name") if fields.get(k)), "")
    pan = next((fields[k] for k in ("pan", "pan_no", "pan_number", "pan_no.") if fields.get(k)), "") or \
        next((v for k, v in fields.items() if k.startswith("pan_no") and v), "")
    cin = next((fields[k] for k in ("cin", "cin_no", "cin_number") if fields.get(k)), "")
    fax = next((fields[k] for k in ("fax", "fax_no", "fax_no.", "fax_number") if fields.get(k)), "") or \
        next((v for k, v in fields.items() if k.startswith("fax") and v), "")
    phone = next((fields[k] for k in ("telephone", "telephone_no", "telephone_no.", "phone", "phone_no") if fields.get(k)), "")
    business_address = fields.get("business_address") or ""
    city_addresses = {k[:-len("_address")]: v for k, v in fields.items()
                      if k.endswith("_address") and v and k not in ("registered_address", "business_address", "branch_address", "office_address")}
    years_in_business = next((fields[k] for k in ("years_in_business", "years_in_buniness", "no_of_years_in_business") if fields.get(k)), "")
    established = next((fields[k] for k in ("establishment_year", "year_of_establishment") if fields.get(k)), "")
    fin = {}                                   # "turnover" / "profit" -> {start year: crores or None}
    for r in db.query(FinancialRecord).all():
        label = (r.metric_label or r.metric_key or "").lower()
        kind = "turnover" if re.search(r"turn\s*over|revenue", label) else \
               "profit" if re.search(r"net\s+profit", label) else None
        y = _record_fy_start(r.fiscal_year)
        if not kind or y is None:
            continue
        try:
            v = float(str(r.value).replace(",", "").strip())
            unit = (r.unit or "").lower()
            if "lakh" in unit or "lac" in unit:
                v = v / 100
        except (TypeError, ValueError):
            v = None
        fin.setdefault(kind, {})[y] = v

    manual, undated = set(), []
    for coord, slot in sorted(slots.items(), key=lambda kv: (kv[1]["row"], kv[1]["span"][1])):
        if slot.get("kind") not in ("text", "grid") or coord in protected:
            continue
        own = " ".join(str(x) for x in (slot.get("label"), slot.get("question")) if x)
        key = f"{sn}!{coord}"

        def put(value, why):
            fills[coord] = value
            fill_sources[key] = why

        def blank():
            if coord in fills:
                fills.pop(coord, None)
                fill_sources.pop(key, None)
            manual.add(coord)

        if MANUAL_FINANCIAL_RE.search(own):
            blank()
            continue
        if slot.get("kind") == "text" and fax and FAX_RE.search(own) and not re.search(r"e-?mail", own, re.I):
            put(f"Tel: {phone}, Fax: {fax}" if PHONE_RE.search(own) and phone else fax, "rule_fax")
            continue
        if slot.get("kind") == "text" and not re.search(r"regist|incorporat", own, re.I):
            if YEARS_COUNT_RE.search(own) and not YEARS_PERSON_RE.search(own):
                # Company Data's "Years in Business"; counted from 1996 if that field is empty
                put(years_in_business or f"{datetime.now().year - ESTABLISHED_YEAR} Years", "rule_years_in_business")
                continue
            if EST_YEAR_RE.search(own):
                put(established or str(ESTABLISHED_YEAR), "rule_established_1996")
                continue
        if LEGAL_NAME_RE.search(own) and legal_name and slot.get("kind") == "text":
            put(legal_name, "rule_legal_name")
            continue
        if slot.get("kind") == "text":
            wants = [(name, val) for name, rx, val in (("GSTIN", GST_RE, gst), ("PAN", PAN_RE, pan), ("CIN", CIN_RE, cin))
                     if rx.search(own) and not (name == "GSTIN" and GST_NOT_ID_RE.search(own))]
            ids = [(n, v) for n, v in wants if v]
            if ids and (len(wants) > 1 or wants[0][0] != "CIN"):      # CIN alone is left to the matchers
                put(ids[0][1] if len(wants) == 1 else ", ".join(f"{n}: {v}" for n, v in ids), "rule_gst_pan")
                continue
        if TIN_RE.search(own) and gst:
            put(gst, "rule_tin_gst")
            continue
        if POSTAL_RE.search(own) and address:
            put("Same as above" if re.search(r"if\s+different", own, re.I) else address, "rule_postal_address")
            continue
        if slot.get("kind") == "text" and address and ADDRESS_RE.search(own) and not ADDRESS_NOT_COMPANY_RE.search(own) \
                and not (GENERIC_PERSON_FIELD_RE.match(slot.get("label") or "") and _in_person_block(ws, coord)):
            city = next((c for c in city_addresses if re.search(rf"\b{re.escape(c.replace('_', ' '))}\b", own, re.I)), None)
            if re.search(r"if\s+different|other\s+than\s+(the\s+)?(above|registered)", own, re.I):
                put("Same as above", "rule_address")
            elif city:
                put(city_addresses[city], "rule_address_city")
            elif re.search(r"\bbusiness\s+address", own, re.I) and business_address:
                put(business_address, "rule_address_business")
            else:
                put(address, "rule_address_registered")
            continue
        heading = ""
        kind = "turnover" if TURNOVER_RE.search(own) else "profit" if PROFIT_LOSS_RE.search(own) else None
        if kind is None and _fy_start(own) is not None:
            heading = _block_heading(ws, coord) if ws is not None else ""
            if MANUAL_FINANCIAL_RE.search(heading):
                blank()
                continue
            kind = "turnover" if TURNOVER_RE.search(heading) else "profit" if PROFIT_LOSS_RE.search(heading) else None
        if kind is None:
            continue
        year = _fy_start(own)
        if year is None:
            undated.append((coord, kind, own))
            continue
        v = (fin.get(kind) or {}).get(year)
        if v is None:
            blank()                            # no figure for that year: the person types it
        else:
            put(_money(v, own + " " + heading), f"rule_{kind}_fy{year}")

    # "Turnover (last 3 audited years)" over three rows: the latest years with figures, newest first
    groups = {}
    for coord, kind, own in undated:
        groups.setdefault((kind, own), []).append(coord)
    for (kind, own), cells in groups.items():
        years = sorted((y for y, v in (fin.get(kind) or {}).items() if v is not None), reverse=True)
        for i, coord in enumerate(cells):
            if i < len(years):
                y = years[i]
                fills[coord] = f"FY {y}-{str(y + 1)[-2:]}: {_money(fin[kind][y], own)}"
                fill_sources[f"{sn}!{coord}"] = f"rule_{kind}_fy{y}"
            else:
                fills.pop(coord, None)
                fill_sources.pop(f"{sn}!{coord}", None)
                manual.add(coord)
    return manual


# FIX (P0 -- formula injection / CWE-1236): the values written into output
# cells here come from a mix of AI guesses, human-typed "learned answers"
# (routers/agent.py save_learned_answer, no validation on the text), and
# picked project-database records -- none of it fully trusted -- and the
# resulting .xlsx is sent to real external clients to open. If any of those
# values happened to start with =, +, -, or @, Excel treats the cell as a
# live formula when opened (e.g. "=HYPERLINK(...)" or a DDE/webquery
# payload), not literal text. A leading apostrophe is the standard,
# file-format-level way to force Excel to store it as text instead --
# Excel's own UI convention is that a value typed with a leading `'` is
# treated as text with the quote itself hidden from display.
FORMULA_INJECTION_PREFIXES = ('=', '+', '-', '@', '\t', '\r')


def _excel_safe(value):
    # Only text starting with "=" becomes a formula in an .xlsx written by openpyxl ("+91 98450...",
    # "-" or "@" stay text); _write_text keeps "=" text as text by marking the cell as text,
    # instead of adding an apostrophe that would show in the cell.
    return value


def _write_text(cell, value):
    cell.value = value
    if isinstance(value, str) and value.lstrip().startswith("="):
        cell.data_type = "s"
        cell.quotePrefix = True


def insert_rows_keeping_format(ws, after_row: int, count: int, template_row: int | None = None):
    """Insert `count` blank rows below `after_row`, giving each the look of `template_row`.

    openpyxl's insert_rows() moves cell values and styles but leaves merged ranges and row
    heights where they were, which would scramble a form with merged cells; and unmerging
    drops the borders held by a merged range's hidden cells. So: every cell's style is saved,
    merged ranges below the insertion point are moved (spanning ones stretched), row heights
    are shifted, the new rows copy the template row's styles, height and merged cells, and the
    saved styles are put back on the shifted cells.
    """
    from openpyxl.worksheet.cell_range import CellRange
    template_row = template_row or after_row
    merges = [CellRange(r.coord) for r in ws.merged_cells.ranges]
    saved = {}
    for r in merges:
        for row in range(r.min_row, r.max_row + 1):
            for col in range(r.min_col, r.max_col + 1):
                saved[(row, col)] = copy_style(ws.cell(row, col)._style)
    for r in merges:
        ws.unmerge_cells(r.coord)
    heights = {i: d.height for i, d in ws.row_dimensions.items() if d.height is not None}

    ws.insert_rows(after_row + 1, count)

    last_row = max([ws.max_row] + list(heights)) + count
    for i in range(after_row + 1, last_row + 1):
        ws.row_dimensions[i].height = (heights.get(template_row) if i <= after_row + count
                                       else heights.get(i - count))

    new_merges, template_merges = [], []
    for r in merges:
        if r.min_row == r.max_row == template_row:
            template_merges.append((r.min_col, r.max_col))
        if r.min_row > after_row:                       # entirely below: move down
            r.shift(row_shift=count)
        elif r.max_row > after_row:                     # spans the insertion point: stretch
            r.expand(down=count)
        new_merges.append(r.coord)
    for k in range(1, count + 1):                       # repeat the template row's merges
        for c1, c2 in template_merges:
            new_merges.append(f"{openpyxl.utils.get_column_letter(c1)}{after_row + k}:{openpyxl.utils.get_column_letter(c2)}{after_row + k}")
    for coord in dict.fromkeys(new_merges):
        ws.merge_cells(coord)

    for (row, col), st in saved.items():                # saved styles back onto the (shifted) cells
        ws.cell(row + count if row > after_row else row, col)._style = copy_style(st)
    for k in range(1, count + 1):                       # new rows look like the template row
        for col in range(1, ws.max_column + 1):
            src_style = saved.get((template_row, col))
            if src_style is None:
                src = ws.cell(template_row, col)
                src_style = src._style if src.has_style else None
            if src_style is not None:
                ws.cell(after_row + k, col)._style = copy_style(src_style)


def copy_style(style):
    import copy
    return copy.copy(style)


def normalize_table_rows(ws, rows, texts=None, cols=None):
    """Give every row we are about to write the same cell layout as a well-formed table row.

    Real forms are often irregular: some blank table rows have merged cells (e.g. C:E, F:K, L:P ...)
    and others, further down, are plain unmerged cells, so values written in the same columns
    land misaligned. The reference row is the closest well-formed row among the one just above the
    first target row and the targets themselves; its single-row merges and cell styles are applied
    to the target rows, and a row's height grows when wrapped text needs more lines.

    "Well-formed" means it keeps the table's columns apart. A blank band merged across the whole
    table (Form G1's row 12) used to win as the "most merged" row: every project row was then
    merged into one wide cell, only the project name survived, centred, and every other value of
    the row was lost.
    """
    from openpyxl.worksheet.cell_range import CellRange
    from openpyxl.utils import get_column_letter as L, column_index_from_string
    import math
    if not rows:
        return
    rows = sorted(rows)
    texts = texts or {}
    col_idx = sorted({column_index_from_string(c) for c in (cols or [])} |
                     {column_index_from_string(c) for r in texts.values() for c in (r or {})})

    def row_merges(r):
        return [CellRange(m.coord) for m in ws.merged_cells.ranges if m.min_row == m.max_row == r]

    def swallows(r):
        return any(sum(1 for c in col_idx if m.min_col <= c <= m.max_col) >= 2 for m in row_merges(r))

    candidates = [r for r in [rows[0] - 1] + rows if r >= 1]
    valid = [r for r in candidates if not swallows(r)] if col_idx else candidates
    if not valid:
        return
    ref = max(valid, key=lambda r: (len(row_merges(r)), -candidates.index(r)))
    ref_merges = row_merges(ref)
    if ref_merges:
        lo = min(m.min_col for m in ref_merges)
        hi = max(m.max_col for m in ref_merges)
    elif col_idx:
        lo, hi = col_idx[0], col_idx[-1]
    else:
        return
    if col_idx:
        lo, hi = min(lo, col_idx[0]), max(hi, col_idx[-1])
    ref_styles = {c: copy_style(ws.cell(ref, c)._style) for c in range(lo, hi + 1)}

    for t in rows:
        if t == ref:
            continue
        for m in row_merges(t):
            if m.max_col >= lo and m.min_col <= hi:
                ws.unmerge_cells(m.coord)
        for m in ref_merges:
            ws.merge_cells(f"{L(m.min_col)}{t}:{L(m.max_col)}{t}")
        for c, st in ref_styles.items():
            ws.cell(t, c)._style = copy_style(st)

    from openpyxl.styles import Alignment
    boxes = [(m.min_col, m.max_col) for m in ref_merges]
    merged_cols = {c for a, b in boxes for c in range(a, b + 1)}
    boxes += [(c, c) for c in col_idx if c not in merged_cols]
    for t in rows:                                       # wrap text, and make the row tall enough
        row_texts = {column_index_from_string(c): str(v) for c, v in (texts.get(str(t)) or {}).items()}
        need = 1
        for a, b in boxes:
            cell = ws.cell(t, a)
            cell.alignment = Alignment(horizontal=cell.alignment.horizontal, vertical=cell.alignment.vertical or "center",
                                       wrap_text=True)
            width = sum((ws.column_dimensions[L(c)].width or 8.43) for c in range(a, b + 1))
            for col, text in row_texts.items():
                if a <= col <= b:
                    need = max(need, math.ceil(len(text) * 1.15 / max(width, 1)))
        have = ws.row_dimensions[t].height or 15
        ws.row_dimensions[t].height = max(have, 15 * need)


def apply_row_inserts(wb, inserts):
    """Apply, in the order recorded, the row insertions and row clean-ups made while filling tables."""
    for ins in inserts or []:
        if ins.get("sheet") not in wb.sheetnames:
            continue
        ws = wb[ins["sheet"]]
        if ins.get("op") == "normalize":
            normalize_table_rows(ws, ins.get("rows") or [], ins.get("texts"), ins.get("cols"))
        elif ins.get("count", 0) > 0:
            insert_rows_keeping_format(ws, ins["after_row"], ins["count"], ins.get("template_row"))


def _merged_range_of(ws, coord: str):
    for mr in ws.merged_cells.ranges:
        if coord in mr:
            return mr
    return None


def _fit_text(ws, cell, value, merged=None):
    """Keep a written answer inside its own box: wrap it, and make the row taller when the text
    needs more lines than the box has -- instead of spilling across the neighbouring cells."""
    from math import ceil
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter
    text = str(value or "")
    if not text:
        return
    if merged is not None:
        c1, r1, c2, r2 = merged.bounds
    else:
        c1 = c2 = cell.column
        r1 = r2 = cell.row
    from services.form_layout import box_width
    width = box_width(ws, c1, c2)
    size = (cell.font.sz if cell.font is not None and cell.font.sz else 11) or 11
    chars_per_line = max(1, int(width * 1.15 * 11 / size))
    lines = sum(max(1, ceil(len(part) / chars_per_line)) for part in text.split("\n"))
    if lines <= 1 and len(text) <= chars_per_line:
        return                                        # fits on one line: leave the cell as it is
    a = cell.alignment
    cell.alignment = Alignment(horizontal=a.horizontal, vertical=a.vertical or "top", wrap_text=True,
                               text_rotation=a.text_rotation, indent=a.indent, shrink_to_fit=False)
    line_h = 15.0 * size / 11
    have = sum((ws.row_dimensions[r].height or 15.0) for r in range(r1, r2 + 1))
    need = lines * line_h + 2
    if need > have:
        last = ws.row_dimensions[r2]
        last.height = min(409.0, (last.height or 15.0) + (need - have))


def _option_answers(fills: dict, slots: dict) -> dict:
    """Answers given on tick boxes / ☐ options (by the AI, or typed on the Review step as "Yes",
    "No" or an option name) become one ✓ or ☑ in the right box of the group."""
    if not slots:
        return fills
    out, marks = {}, {}
    for addr, value in fills.items():
        s = slots.get(addr)
        if not s or s["kind"] not in ("tick", "choice"):
            out[addr] = value
            continue
        target = option_target(slots, addr, value)
        if target:
            marks.setdefault(s["group"], set()).add(target)
    for gid, targets in marks.items():
        if len(targets) == 1:
            t = next(iter(targets))
            out[t] = mark_value(slots[t])
        else:
            print(f"[Layout] option group {gid}: conflicting answers -> left blank")
    return out


def write_filled_excel_multi(original_bytes: bytes, sheet_fills: dict, row_inserts: list | None = None) -> bytes:
    """
    Write filled values back to their correct sheets, preserving all formatting.
    sheet_fills: {sheet_name: {cell_addr: value}}

    Guards so nothing lands on top of anything else:
    - a cell (or merged box) that already holds the client's text is never overwritten
      (the only exception is ticking a "☐ option" in place, which keeps its text)
    - one value per merged box -- a second value aimed at the same box is dropped
    - tick boxes / ☐ options get one mark per group
    - long answers wrap inside their box and the row grows, instead of overflowing into the
      neighbouring cells
    """
    wb = openpyxl.load_workbook(io.BytesIO(original_bytes))
    apply_row_inserts(wb, row_inserts)
    for sheet_name, fills in sheet_fills.items():
        if sheet_name not in wb.sheetnames:
            print(f"[WARN] Sheet '{sheet_name}' not found in workbook — skipping")
            continue
        ws = wb[sheet_name]
        protected_cells = {c.coordinate for row in ws.iter_rows() for c in row if c.data_type == 'f'}
        try:
            fills = remap_to_response_column(ws, fills)
        except Exception as e:
            print(f"[WARN] Response-column guard skipped for '{sheet_name}': {e}")
        try:
            slots = analyze_sheet_layout(ws)
        except Exception as e:
            print(f"[WARN] Layout analysis skipped for '{sheet_name}': {e}")
            slots = {}
        fills = _option_answers(fills, slots)

        written = set()
        for addr, value in fills.items():
            if addr in protected_cells:
                print(f"[SKIP] {sheet_name}!{addr} is a formula cell, not overwriting")
                continue
            try:
                mr = _merged_range_of(ws, addr)
                target = ws[mr.coord.split(':')[0]] if mr is not None else ws[addr]
                if target.coordinate in written:
                    print(f"[SKIP] {sheet_name}!{addr} -> {target.coordinate} already has an answer; not overlapping it")
                    continue
                existing = target.value
                if existing is not None and str(existing).strip() != "":
                    slot = slots.get(target.coordinate)
                    is_option_tick = slot is not None and slot["kind"] == "choice" and str(value).startswith("☑")
                    if not is_option_tick:
                        print(f"[SKIP] {sheet_name}!{addr} holds the form's own text "
                              f"({str(existing)[:40]!r}) -- not overwriting it")
                        continue
                _write_text(target, value)
                written.add(target.coordinate)
                _fit_text(ws, target, value, mr)
            except Exception as e:
                print(f"[WARN] Could not write {sheet_name}!{addr}: {e}")
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def write_filled_excel(original_bytes: bytes, sheet_name: str, cell_fills: dict) -> bytes:
    wb = openpyxl.load_workbook(io.BytesIO(original_bytes))
    ws = wb[sheet_name] if sheet_name in wb.sheetnames else wb.active
    for addr, value in cell_fills.items():
        try:
            _write_text(ws[addr], value)
        except Exception as e:
            print(f"[WARN] Could not write {addr}: {e}")
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _fiscal_year_variants(fy: str) -> list[str]:
    variants = {fy}
    m = re.match(r'^FY\s*(\d{2})-(\d{2})$', fy.strip())
    if m:
        y1, y2 = m.groups()
        variants.add(f"20{y1}-20{y2}")
        variants.add(f"20{y1}-{y2}")
        variants.add(f"FY 20{y1}-{y2}")
        variants.add(f"{y1}-{y2}")
        variants.add(f"FY {y1}-{y2}")
    m2 = re.match(r'^(\d{4})-(\d{4})$', fy.strip())
    if m2:
        y1, y2 = m2.groups()
        variants.add(f"FY{y1[-2:]}-{y2[-2:]}")
        variants.add(f"FY {y1[-2:]}-{y2[-2:]}")
        variants.add(f"{y1[-2:]}-{y2[-2:]}")
    return list(variants)


def build_company_context(db, contact_scope: str | None = None) -> dict:
    from models.database import CompanyField, FinancialRecord, ProjectReference, ProjectFile
    from services.contacts import scoped_company_fields
    def _clean_dict_value(value):
        if value is None: return ""
        if isinstance(value, str): return value.strip()
        return value

    def _project_ref_payload(ref: ProjectReference) -> dict:
        return {
            "project_name": _clean_dict_value(ref.project_name),
            "client_name": _clean_dict_value(ref.client_name),
            "region": _clean_dict_value(ref.region),
            "location": _clean_dict_value(ref.location),
            "area_sqft": _clean_dict_value(ref.area_sqft),
            "consultant": _clean_dict_value(ref.consultant),
            "pmc": _clean_dict_value(ref.pmc),
            "project_sector": _clean_dict_value(ref.project_sector),
            "project_type": _clean_dict_value(ref.project_type),
            "project_value": _clean_dict_value(ref.project_value),
            "status": _clean_dict_value(ref.status),
            "start_date": _clean_dict_value(ref.start_date),
            "end_date": _clean_dict_value(ref.end_date),
            "client_rep_name": _clean_dict_value(ref.client_rep_name),
            "client_rep_designation": _clean_dict_value(ref.client_rep_designation),
            "client_rep_email": _clean_dict_value(ref.client_rep_email),
            "client_rep_phone": _clean_dict_value(ref.client_rep_phone),
            "certifications": _clean_dict_value(ref.certifications),
        }

    fields = scoped_company_fields(db.query(CompanyField).all(), contact_scope)
    financials = db.query(FinancialRecord).all()
    references = db.query(ProjectReference).all()
    documents = db.query(ProjectFile).filter(ProjectFile.source_module == "document").all()

    ctx = {
        "General Information": {},
        "Financial Info": {},
        "Customer References": [],
        "Major Work Done / Projects Done": [],
        "Certificates / Licenses / Attachments": [],
        "Lookup Guidance": "Search the named section first. If the answer is not there, search the full company data across every section before leaving the cell blank.",
    }

    for field in fields:
        if not field.value:
            continue
        section_name = "General Information"
        label = field.field_label or ""
        category = (field.category or "").lower()
        label_lower = label.lower()
        if "financial" in category or any(token in label_lower for token in ["turnover", "balance sheet", "profit", "loss", "assets", "liability", "ebitda", "income", "revenue"]):
            section_name = "Financial Info"
        elif any(token in label_lower for token in ["certificate", "license", "licence", "attachment", "document", "upload"]):
            section_name = "Certificates / Licenses / Attachments"
        if isinstance(ctx[section_name], list):
            ctx[section_name].append({
                "label": label,
                "value": field.value,
                "document_link": field.document_link or "",
                "category": field.category or "",
            })
        else:
            ctx[section_name][label] = field.value

    if financials:
        for f in financials:
            if not f.value:
                continue
            unit_str = f" {f.unit}" if f.unit else ""
            for variant_year in _fiscal_year_variants(f.fiscal_year):
                bucket = ctx["Financial Info"].setdefault(variant_year, {})
                if not isinstance(bucket, dict):
                    # FIX (live bug -- crashed every process-excel call): a
                    # CompanyField can carry a plain label that happens to
                    # collide with a fiscal-year variant string (e.g. an
                    # imported "Financials Turnover" table stored a field
                    # literally labeled "2023-2024"), which set
                    # ctx["Financial Info"]["2023-2024"] to a STRING a few
                    # lines above. setdefault() then returns that existing
                    # string instead of a fresh dict, and item-assignment
                    # into a string raises TypeError. Skip only this one
                    # colliding variant -- _fiscal_year_variants() always
                    # produces several variants per fiscal year, so the data
                    # still reaches the GPT prompt through the others.
                    continue
                bucket[f.metric_label] = f"{f.value}{unit_str}"
        ctx["Financials"] = ctx["Financial Info"]

    for ref in references:
        payload = _project_ref_payload(ref)
        contact_ready = any(payload.get(key) for key in ("client_rep_name", "client_rep_designation", "client_rep_email", "client_rep_phone"))
        project_ready = any(payload.get(key) for key in ("project_name", "client_name", "location", "area_sqft", "project_value", "start_date", "end_date"))

        if contact_ready:
            ctx["Customer References"].append(payload)
        if project_ready:
            ctx["Major Work Done / Projects Done"].append(payload)

    for doc in documents:
        ctx["Certificates / Licenses / Attachments"].append({
            "name": doc.name,
            "doc_type": doc.doc_type,
            "tags": doc.tags or [],
            "has_file": bool(doc.filename),
            "sharepoint_link": doc.sharepoint_link or "",
        })

    return ctx


def get_doc_checklist(text: str, db) -> list:
    from models.database import ProjectFile
    docs = db.query(ProjectFile).filter(ProjectFile.source_module == "document").all()
    # FIX (P1): removed the hardcoded client-specific LOA names ("Taj Hotel LOA",
    # "UBS LOA", "German Consulate LOA") that used to be blindly attached to every
    # single client's checklist whenever the word "completion" appeared anywhere in
    # the form -- nonsensical for any client other than the ones those LOAs actually
    # belong to. Those now map to the generic, reusable doc types instead. Added an
    # "msme" trigger (there was previously no way to ever surface this even though
    # many vendor forms explicitly ask for it), and a working "bank statement"
    # trigger so that DOC_TYPES's existing "Bank Statement" entry is reachable at
    # all (it previously had no trigger word pointing to it -- dead code).
    trigger_map = {
        "gst": ["GST Registration Certificate"],
        "pan": ["Company PAN Card"],
        "msme": ["MSME Registration Certificate"],
        "udyam": ["MSME Registration Certificate"],
        "incorporation": ["Certificate of Incorporation"],
        "iso": ["ISO 45001 Certificate"],
        "turnover": ["Balance Sheet FY 2023-24","Balance Sheet FY 2022-23","Balance Sheet FY 2021-22"],
        "balance": ["Balance Sheet FY 2023-24","Balance Sheet FY 2022-23"],
        "pf": ["PF Registration Certificate"],
        "esi": ["ESI Registration Certificate"],
        "insurance": ["Insurance Certificate"],
        "solvency": ["Solvency Certificate"],
        "quality": ["ISO 45001 Certificate","Quality Policy Document"],
        "organisation": ["Organisation Chart"],
        "organization": ["Organisation Chart"],
        "equipment": ["Plant & Equipment List"],
        "safety": ["EHS Safety Programme"],
        "ohsas": ["EHS Safety Programme"],
        "income tax": ["ITR Certificate"],
        "bank statement": ["Bank Statement"],
        "banker credit": ["Bank Statement"],
        "completion certificate": ["Project Completion Certificate"],
        "appreciation": ["Client Appreciation Letter"],
        "work order": ["Work Order / LOA"],
        "loa": ["Work Order / LOA"],
    }
    mentioned = {"GST Registration Certificate","Company PAN Card","Certificate of Incorporation"}
    tl = text.lower()
    for trigger, docs_list in trigger_map.items():
        if trigger in tl:
            mentioned.update(docs_list)
    checklist, seen = [], set()
    for doc in docs:
        if doc.name in mentioned and doc.name not in seen:
            seen.add(doc.name)
            checklist.append({
                "id": doc.id, "name": doc.name, "doc_type": doc.doc_type,
                "has_file": bool(doc.filename),
                "sharepoint_link": doc.sharepoint_link,
                "download_url": f"/api/documents/download/{doc.id}" if doc.filename else None
            })
    return checklist


# â”€â”€ Routes â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

@router.get("/history")
def get_form_history(db: Session = Depends(get_db)):
    forms = db.query(FilledForm).order_by(FilledForm.created_at.desc()).limit(50).all()
    return {"forms": [{k: v for k, v in f.__dict__.items() if not k.startswith("_")} for f in forms]}


@router.get("/{form_id}")
def get_form(form_id: int, db: Session = Depends(get_db)):
    form = db.query(FilledForm).filter(FilledForm.id == form_id).first()
    if not form: raise HTTPException(404, "Form not found")
    return {k: v for k, v in form.__dict__.items() if not k.startswith("_")}


@router.post("/{form_id}/save-answers")
def save_human_answers(form_id: int, answers: dict, db: Session = Depends(get_db)):
    form = db.query(FilledForm).filter(FilledForm.id == form_id).first()
    if not form: raise HTTPException(404, "Form not found")
    merged = dict(form.filled_data or {})
    merged.update(answers)
    form.filled_data = merged
    form.unknown_fields = [f for f in (form.unknown_fields or [])
                           if (f.get("cell") if isinstance(f, dict) else f) not in answers]
    db.commit()
    return {"updated": len(answers), "remaining_unknown": len(form.unknown_fields)}


@router.post("/{form_id}/answers")
def save_review_answers(form_id: int, payload: dict, db: Session = Depends(get_db),
                        current_user: dict = Depends(require_user)):
    """Save the "Needs your input" answers of a form in ONE request.

    payload: {"answers": [{"key": "Sheet!D6", "label": "Sheet - Registered Address", "value": "..."}],
              "learn": true}
    Saving them one request each, in parallel, lost answers: every request read the form, added
    its own answer and wrote the form back, so the last one overwrote the others and the download
    missed them. Each answer is also remembered for future forms under its question (not its
    cell address, which no other form shares).
    """
    from models.database import CompanyField
    from utils import normalize_field_key
    form = db.query(FilledForm).filter(FilledForm.id == form_id).first()
    if not form:
        raise HTTPException(404, "Form not found")
    items = [a for a in (payload.get("answers") or []) if isinstance(a, dict) and str(a.get("value") or "").strip()]
    merged = dict(form.filled_data or {})
    saved_keys = set()
    for a in items:
        key = str(a.get("key") or "").strip()
        if not key:
            continue
        label = str(a.get("label") or key).strip()
        merged[key] = {"label": label, "value": str(a["value"]).strip()}
        saved_keys.add(key)
        src = dict(form.fill_sources or {})
        src[key] = "manual_answer"
        form.fill_sources = src
    form.filled_data = merged
    form.unknown_fields = [u for u in (form.unknown_fields or [])
                           if not (isinstance(u, dict) and (u.get("cell") in saved_keys or u.get("label") in saved_keys))]

    # Save the answers on the form first: remembering them for future PQs (below) must never stop
    # the answers themselves from being saved.
    db.commit()

    from auth import is_admin
    # Remembering answers changes Company Data (master data): only an admin's answers are learned.
    # Answers typed while filling a PQ stay on that PQ only. Company Data (master data) is
    # changed only from the Company Data page, never from a PQ -- not even by an admin.
    if False:
        learn = {}                                       # field key -> (question, value)
        repeated = set()
        for a in items:
            question = str(a.get("label") or "").strip()
            sheet = str(a.get("key") or "").rsplit("!", 1)[0]
            if sheet and question.startswith(sheet + " - "):
                question = question[len(sheet) + 3:]
            if not question or re.fullmatch(r".*![A-Z]{1,3}\d+", question):
                continue                                  # no real question to learn it under
            if "(" in question and re.search(r"\(.+/.+\)$", question):
                continue                                  # a Yes/No or option group: form-specific
            fk = normalize_field_key(question)
            if not fk:
                continue
            if fk in learn:
                # Two answers under one key: per-year / per-column cells of one question (keys are
                # cut at 100 characters, so "... / 2024" and "... / 2023" can collide). Which one to
                # remember is unclear, so remember neither.
                repeated.add(fk)
                continue
            learn[fk] = (question, str(a["value"]).strip())
        try:
            for fk, (question, value) in learn.items():
                if fk in repeated:
                    continue
                existing = db.query(CompanyField).filter(CompanyField.field_key == fk).first()
                if existing:
                    existing.value = value
                    existing.confidence = "learned"
                    existing.usage_count = (existing.usage_count or 0) + 1
                    existing.last_updated = datetime.utcnow()
                else:
                    db.add(CompanyField(category="Learned", field_key=fk, field_label=question,
                                        value=value, confidence="learned", usage_count=1, aliases=[]))
            db.commit()
        except Exception as e:
            db.rollback()
            print(f"[WARN] Answers saved on form {form_id}, but could not be remembered for future PQs: {e}")
    auto_documents_workspace(db, form)          # an answer may be "Attached": refresh the documents
    return {"saved": len(saved_keys), "remaining_unknown": len(form.unknown_fields or [])}


@router.post("/{form_id}/edit-field")
def edit_filled_field(form_id: int, payload: dict, db: Session = Depends(get_db)):
    """Correct one filled value from the Review screen.

    payload: {"key": "Sheet!D5", "value": "...", "label": optional display label}.
    The value goes into this form only (and so into its export); a blank value clears the cell.
    """
    form = db.query(FilledForm).filter(FilledForm.id == form_id).first()
    if not form:
        raise HTTPException(404, "Form not found")
    key = str(payload.get("key") or "").strip()
    if not key:
        raise HTTPException(400, "key is required")
    value = payload.get("value")
    value = "" if value is None else str(value)
    merged = dict(form.filled_data or {})
    old = merged.get(key)
    label = payload.get("label") or (old.get("label") if isinstance(old, dict) else None) or key
    if value.strip():
        merged[key] = {"label": label, "value": value}
    else:
        merged.pop(key, None)
    form.filled_data = merged
    sources = dict(form.fill_sources or {})
    if value.strip():
        sources[key] = "manual_edit"
    else:
        sources.pop(key, None)
    form.fill_sources = sources
    form.unknown_fields = [f for f in (form.unknown_fields or [])
                           if not (isinstance(f, dict) and f.get("cell") == key)]
    db.commit()
    return {"key": key, "entry": merged.get(key), "cleared": not value.strip()}


# ──── Sections (Review step grouping) ────
def detect_sheet_sections(ws) -> list[dict]:
    """Section heading rows of a sheet, top to bottom: [{"row", "title", "number"}].

    A heading is a row whose first text cell is bold and shaded (e.g. "1 | Company Name",
    "9 | EHS System Implementation"), with nothing written in the response area. Table header
    rows ("Company Name | Criteria | Bidder's Response") are skipped. Sheets without shaded
    headings fall back to bold rows numbered in the first column.
    """
    try:
        header_rows = {reg["header_row"] for reg in response_column_regions(ws)}
    except Exception:
        header_rows = set()

    def first_text(row):
        for c in row:
            v = c.value
            if v is None or str(v).strip() == "":
                continue
            if re.fullmatch(r"[\dIVXivx.()\s]+", str(v).strip()):
                continue                                   # serial number like "1", "9.", "IV"
            return c
        return None

    def serial(row):
        for c in row[:2]:
            v = c.value
            if v is not None and re.fullmatch(r"[\dIVXivx.()\s]+", str(v).strip()):
                return str(v).strip()
        return None

    found, fallback = [], []
    for row in ws.iter_rows():
        if not row:
            continue
        r = row[0].row
        if r in header_rows or (header_rows and r < min(header_rows)):
            continue                                   # table header, or the sheet title above it
        c = first_text(row)
        if c is None:
            continue
        text = re.sub(r"\s+", " ", str(c.value)).strip()
        if len(text) > 120:
            continue
        bold = bool(c.font and c.font.bold)
        shaded = bool(c.fill and c.fill.fill_type == "solid")
        texts = [x for x in row if x.value is not None and str(x.value).strip()
                 and not re.fullmatch(r"[\dIVXivx.()\s]+", str(x.value).strip())]
        if bold and shaded and len(texts) == 1:
            found.append({"row": r, "title": text, "number": serial(row)})
        elif bold and len(texts) == 1 and serial(row) and row[0].column == 1 and c.column <= 3:
            fallback.append({"row": r, "title": text, "number": serial(row)})
    return found or fallback


def detect_subsections(ws, heads: list[dict]) -> dict:
    """Sub-items of each section: every question row between a heading and the next one.

    Returns {heading row: [{"row", "title", "serial"}]}. The title is the first line of the
    question ("Quality Management System", "Mobile no."); "serial" is the form's own number for
    the item when it has one (1, 2, 3 under "8 Quality Assurance Plan").
    """
    if not heads:
        return {}
    serial_re = re.compile(r"[\dIVXivx.()\s]+")
    rows = {}
    for row in ws.iter_rows(min_row=heads[0]["row"]):
        for c in row:
            if c.value is not None and str(c.value).strip():
                rows.setdefault(c.row, []).append(c)
    out = {}
    for i, h in enumerate(heads):
        stop = heads[i + 1]["row"] if i + 1 < len(heads) else (max(rows) + 1 if rows else h["row"] + 1)
        subs = []
        for r in range(h["row"] + 1, stop):
            cells = rows.get(r) or []
            serial = next((str(c.value).strip() for c in cells[:2] if serial_re.fullmatch(str(c.value).strip())), None)
            text_cell = next((c for c in cells if not serial_re.fullmatch(str(c.value).strip())), None)
            if text_cell is None:
                continue
            first = next((ln.strip() for ln in str(text_cell.value).splitlines() if ln.strip()), "")
            if not first:
                continue
            subs.append({"row": r, "title": first, "serial": serial})
        out[h["row"]] = subs
    return out


def _laid_out_bytes(form):
    """The client's original form with the rows inserted for project tables, so row numbers match
    the stored "Sheet!D5" keys. None when the upload is gone."""
    orig_path = os.path.join(UPLOAD_DIR, form.original_filename or "")
    if not os.path.exists(orig_path):
        return None
    with open(orig_path, "rb") as fh:
        original_bytes = fh.read()
    return write_filled_excel_multi(original_bytes, {}, form.row_inserts or []) if form.row_inserts else original_bytes


def form_sections(form, extra_keys=None) -> dict:
    """The client's preque as sections and sub-items, and where each field sits in it.

    Returns {
      "sections": [{"id", "key", "sheet", "title", "number", "row",
                    "subsections": [{"key", "title", "row"}]}],
      "field_section": {field key: section id},
      "field_subsection": {field key: sub-item key},
    }
    Section keys follow the form's own numbering ("9"); sub-items get "9.1", "9.2" ... Field keys
    are the "Sheet!D5" keys of filled_data / unknown_fields; fields above a sheet's first heading
    fall in a "General" section, keys that aren't cells in "Other".
    """
    empty = {"sections": [], "field_section": {}, "field_subsection": {}}
    try:
        # Apply any rows inserted for project tables so row numbers match the stored keys.
        laid_out = _laid_out_bytes(form)
        if laid_out is None:
            return empty
        wb = openpyxl.load_workbook(io.BytesIO(laid_out))
    except Exception as e:
        print(f"[WARN] Could not read sections for form {form.id}: {e}")
        return empty

    visible = [ws.title for ws in wb.worksheets if ws.sheet_state == "visible"] or list(wb.sheetnames)
    multi = len(visible) > 1
    from services.doc_attachments import clean_folder_name
    sheet_folder = {sn: ({"key": f"sheet:{sn}", "name": clean_folder_name(sn)} if multi else None) for sn in wb.sheetnames}
    by_sheet, used_keys, running = {}, set(), 0
    for sn in wb.sheetnames:
        heads = detect_sheet_sections(wb[sn])
        subs_by_row = detect_subsections(wb[sn], heads)
        lst = []
        for h in heads:
            running += 1
            num = (h["number"] or "").strip().rstrip(".") or str(running)
            key = num if num not in used_keys else f"{sn}:{num}"
            used_keys.add(key)
            subs, n = [], 0
            for s in subs_by_row.get(h["row"], []):
                n += 1
                ser = (s["serial"] or "").strip().rstrip(".")
                sub_key = f"{key}.{ser if ser.isdigit() else n}"
                while any(x["key"] == sub_key for x in subs):
                    sub_key += "'"
                subs.append({"key": sub_key, "title": s["title"], "row": s["row"]})
            lst.append({"id": f"{sn}!{h['row']}", "key": key, "sheet": sn, "title": h["title"],
                        "number": h["number"], "row": h["row"], "subsections": subs,
                        "sheet_folder": sheet_folder[sn]})
        by_sheet[sn] = lst

    keys = list((form.filled_data or {}).keys())
    for u in form.unknown_fields or []:
        if isinstance(u, dict) and u.get("cell"):
            keys.append(u["cell"])
    keys += [k for k in (extra_keys or []) if k not in keys]

    field_section, field_subsection, used = {}, {}, set()
    for key in keys:
        m = re.match(r"^(.+)!([A-Z]{1,3})(\d+)$", key)
        if not m or m.group(1) not in by_sheet:
            field_section[key] = "__other__"
            used.add("__other__")
            continue
        sn, r = m.group(1), int(m.group(3))
        sec = None
        for h in by_sheet[sn]:
            if h["row"] <= r:
                sec = h
            else:
                break
        if sec is None:
            field_section[key] = f"{sn}!0"
            used.add(f"{sn}!0")
            continue
        field_section[key] = sec["id"]
        sub = None
        for s in sec["subsections"]:
            if s["row"] <= r:
                sub = s
            else:
                break
        if sub:
            field_subsection[key] = sub["key"]

    sections = []
    for sn in wb.sheetnames:
        if f"{sn}!0" in used:
            # with several sheets, a sheet's fields above its first heading belong to the sheet's folder
            sections.append({"id": f"{sn}!0", "key": f"sheet:{sn}" if multi else "general", "sheet": sn,
                             "title": clean_folder_name(sn) if multi else "General", "number": None, "row": 0,
                             "subsections": [], "sheet_folder": None, "is_sheet": multi})
        sections.extend(by_sheet[sn])          # every heading, even ones with no fillable field
    if "__other__" in used:
        sections.append({"id": "__other__", "key": "other", "sheet": None, "title": "Other",
                         "number": None, "row": 0, "subsections": []})
    return {"sections": sections, "field_section": field_section, "field_subsection": field_subsection,
            "multi_sheet": multi}


def form_cell_places(form, extra_keys=None) -> dict:
    """{"Sheet!D45": [sheet folder spec?, section folder spec, sub-item folder spec?]} for every
    filled cell (and every key in extra_keys), used to put a field's documents in the folder of the
    sheet / section / sub-item that asked for them. The sheet folder is there when the form has
    more than one visible sheet."""
    from services.doc_attachments import section_folder_spec, subsection_folder_spec
    st = form_sections(form, extra_keys)
    secs = {s["id"]: s for s in st["sections"]}
    out = {}
    for key, sid in st["field_section"].items():
        sec = secs.get(sid)
        if not sec or sid == "__other__":
            continue
        if sec.get("is_sheet"):
            path = [{"key": sec["key"], "name": sec["title"]}]
        else:
            path = ([dict(sec["sheet_folder"])] if sec.get("sheet_folder") else []) + \
                   [section_folder_spec(sec["key"], sec["title"], sec["number"])]
        sk = st["field_subsection"].get(key)
        sub = next((x for x in sec["subsections"] if x["key"] == sk), None)
        if sub:
            path.append(dict(subsection_folder_spec(sub["key"], sub["title"]), sub=True))
        out[key] = path
    return out


def form_document_requests(form) -> list:
    """Every place in the client's form that asks for documents: [{"cell", "question"}].

    Read from the form's own layout (each answer box and its question; one per row), whatever the
    answer is -- "Do you have ISO certification? (attach proof)" asks for the certificate even when
    the answer cell says "Yes". Cells answered "Attached" count too. Hidden sheets are skipped.
    """
    from services.form_layout import analyze_workbook_layout
    from services.doc_attachments import wants_documents
    out, seen_rows = [], set()
    try:
        laid = _laid_out_bytes(form)
        if laid:
            wb = openpyxl.load_workbook(io.BytesIO(laid), read_only=False)
            hidden = {ws.title for ws in wb.worksheets if ws.sheet_state != "visible"}
            for sn, slots in analyze_workbook_layout(laid).items():
                if sn in hidden:
                    continue
                for coord, s in sorted(slots.items(), key=lambda kv: (kv[1]["row"], kv[1]["span"][1])):
                    if s.get("kind") == "grid" or (sn, s["row"]) in seen_rows:
                        continue
                    q = str(s.get("question") or s.get("label") or "").strip()
                    if q and wants_documents(q):
                        seen_rows.add((sn, s["row"]))
                        out.append({"cell": f"{sn}!{coord}", "question": q})
    except Exception as e:
        print(f"[WARN] Could not read which documents form {form.id} asks for: {e}")
    for key, v in (form.filled_data or {}).items():
        value = v.get("value") if isinstance(v, dict) else v
        if re.search(r"\battached\b", str(value or ""), re.I) and not any(r["cell"] == key for r in out):
            label = (v.get("label") if isinstance(v, dict) else "") or ""
            q = label.split(" - ", 1)[-1].replace("--- Section:", " ").replace("---", " ")
            out.append({"cell": key, "question": re.sub(r"\s*\(documents attached\)\s*$", "", q)})
    return out


def auto_documents_workspace(db, form) -> dict | None:
    """Build (or rebuild) the form's documents workspace from what the form asks for."""
    try:
        from services.doc_attachments import auto_build_workspace
        reqs = form_document_requests(form)
        try:
            places = form_cell_places(form, [r["cell"] for r in reqs])
        except Exception as e:
            print(f"[WARN] Could not read the form's sections for the documents folder: {e}")
            places = {}
        res = auto_build_workspace(db, form, reqs, places)
        print(f"[Documents] form {form.id}: {res['requests']} document requests -> {res['folders']} folders, "
              f"{res['files']} files, missing: {res['missing']}")
        return res
    except Exception as e:
        print(f"[WARN] Could not build the documents workspace for form {form.id}: {e}")
        return None


@router.get("/{form_id}/sections")
def get_form_sections(form_id: int, db: Session = Depends(get_db)):
    from services.doc_attachments import section_documents
    form = db.query(FilledForm).filter(FilledForm.id == form_id).first()
    if not form:
        raise HTTPException(404, "Form not found")
    out = form_sections(form)
    out["documents"] = section_documents(db, form)
    return out


@router.post("/{form_id}/sections/documents")
async def add_section_documents(
    form_id: int,
    background_tasks: BackgroundTasks,
    section: str = Form(...),
    path: str = Form(""),
    file_ids: str = Form(""),
    files: List[UploadFile] = File(default=[]),
    db: Session = Depends(get_db),
):
    """Attach documents to a section or one of its sub-items: new uploads (saved to the File
    Cabinet) and/or existing File Cabinet files (comma-separated ids).

    `path` is a JSON list of folder specs, outermost first:
    [{"key": "9", "name": "9. EHS ..."}, {"key": "9.2", "name": "9.2 OHSAS 18001 ..."}].
    The files land in that folder of the form's documents workspace (folders are made as needed).
    `section` is the section title, used for the File Cabinet category of new uploads."""
    from models.database import ProjectFile
    from routers.project_files import FILES_DIR, _extract_and_index
    from services.doc_attachments import add_files_to_section, category_for_section, section_documents
    from utils import sanitize_filename, enforce_upload_size

    form = db.query(FilledForm).filter(FilledForm.id == form_id).first()
    if not form:
        raise HTTPException(404, "Form not found")
    chosen = []
    ids = [int(x) for x in re.findall(r"\d+", file_ids or "")]
    if ids:
        chosen = db.query(ProjectFile).filter(ProjectFile.id.in_(ids)).all()

    for up in files or []:
        if not up or not up.filename:
            continue
        contents = await up.read()
        enforce_upload_size(len(contents))
        safe = sanitize_filename(up.filename)
        dest = os.path.join(FILES_DIR, safe)
        if os.path.exists(dest):                       # don't overwrite another File Cabinet file
            stem, ext = os.path.splitext(safe)
            safe = f"{stem}_{datetime.now().strftime('%Y%m%d%H%M%S')}{ext}"
            dest = os.path.join(FILES_DIR, safe)
        with open(dest, "wb") as fh:
            fh.write(contents)
        pf = ProjectFile(
            name=os.path.splitext(up.filename)[0], client="", category=category_for_section(section),
            filename=safe, sharepoint_link="", tags=["pq-section"], sheet_names=[], row_count=0,
            notes=f"Added on the Review step of form {form.id} ({form.client_name or 'client'}), section: {section}",
        )
        db.add(pf)
        db.commit()
        db.refresh(pf)
        background_tasks.add_task(_extract_and_index, dest, pf.id, db)
        chosen.append(pf)

    if not chosen:
        raise HTTPException(400, "No files given")
    try:
        folder_path = json.loads(path) if path else []
    except ValueError:
        raise HTTPException(400, "path must be a JSON list")
    if not folder_path:
        folder_path = [{"key": section, "name": section}]
    res = add_files_to_section(db, form, folder_path, chosen)
    res["documents"] = section_documents(db, form)
    return res


@router.post("/{form_id}/internal-ref")
def set_internal_reference(form_id: int, payload: dict, db: Session = Depends(get_db)):
    """Store the Fill Form "Internal Reference" (BD Incharge, Industry / Sector, Client Name) on the
    form's workspace, for tracking in Workspaces only. It is never written to the form record, sent
    to the AI, or put in the Excel / ZIP / SharePoint output. A workspace is only created for it
    when at least one value is filled in."""
    from services.doc_attachments import form_package
    form = db.query(FilledForm).filter(FilledForm.id == form_id).first()
    if not form:
        raise HTTPException(404, "Form not found")
    ref = {k: str(payload.get(k) or "").strip()[:200] for k in ("bd_incharge", "industry_sector", "client_name")}
    has_any = any(ref.values())
    pkg = form_package(db, form, create=has_any)
    if not pkg:
        return {"package_id": None}
    data = dict(pkg.data or {})
    if data.get("internal_ref") != ref:
        data["internal_ref"] = ref
        pkg.data = data
        db.commit()
    return {"package_id": pkg.id, "name": pkg.name}


@router.delete("/{form_id}/sections/documents/{item_id}")
def remove_section_document(form_id: int, item_id: str, db: Session = Depends(get_db)):
    """Take a document out of the form's folder (the file stays in the File Cabinet)."""
    from services.doc_attachments import remove_section_item, section_documents
    form = db.query(FilledForm).filter(FilledForm.id == form_id).first()
    if not form:
        raise HTTPException(404, "Form not found")
    if not remove_section_item(db, form, item_id):
        raise HTTPException(404, "Document not found in this form's folder")
    return {"removed": True, "documents": section_documents(db, form)}


def manual_cells(form) -> dict:
    """{sheet: {"D5", ...}}: boxes left for the person ("Needs your input") that are still empty."""
    filled = {k for k, v in (form.filled_data or {}).items()
              if str((v.get("value") if isinstance(v, dict) else v) or "").strip()}
    out = {}
    for u in form.unknown_fields or []:
        key = u.get("cell") if isinstance(u, dict) else None
        if not key or "!" not in key or key in filled:
            continue
        sn, cell = key.rsplit("!", 1)
        if re.match(r"^[A-Z]{1,3}\d+$", cell):
            out.setdefault(sn, set()).add(cell)
    return out


MANUAL_FILL = "FFFFC7CE"      # light red, Excel's own "bad" colour
MANUAL_LINE = "FFE11D48"


def mark_manual_cells(xlsx_bytes: bytes, cells_by_sheet: dict) -> bytes:
    """Red boxes on the cells still to be filled by hand, so they stand out in the Excel."""
    if not cells_by_sheet:
        return xlsx_bytes
    from openpyxl.styles import PatternFill, Border, Side
    from openpyxl.utils import range_boundaries
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes))
    fill = PatternFill("solid", start_color=MANUAL_FILL, end_color=MANUAL_FILL)
    side = Side(style="medium", color=MANUAL_LINE)
    for sn, cells in cells_by_sheet.items():
        if sn not in wb.sheetnames:
            continue
        ws = wb[sn]
        for coord in cells:
            rng = next((m for m in ws.merged_cells.ranges if coord in m), None)
            c1, r1, c2, r2 = range_boundaries(rng.coord if rng else f"{coord}:{coord}")
            for r in range(r1, r2 + 1):
                for cc in range(c1, c2 + 1):
                    cell = ws.cell(r, cc)
                    cell.fill = fill
                    b = cell.border
                    cell.border = Border(left=side if cc == c1 else b.left, right=side if cc == c2 else b.right,
                                         top=side if r == r1 else b.top, bottom=side if r == r2 else b.bottom)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _rebuild_filled_bytes(form, mark_manual: bool = True) -> bytes:
    """Reconstruct sheet_fills from stored 'Sheet!Cell' keys and write to original file.
    mark_manual: boxes still waiting for the person's input are outlined in red."""
    orig_path = os.path.join(UPLOAD_DIR, form.original_filename)
    if not os.path.exists(orig_path):
        raise HTTPException(404, "Original file not found")
    with open(orig_path, "rb") as f:
        original_bytes = f.read()

    sheet_fills = {}
    for key, data in (form.filled_data or {}).items():
        value = data.get("value") if isinstance(data, dict) else data
        if "!" in key:
            sheet_name, cell = key.rsplit("!", 1)      # a sheet name can itself contain "!"
        else:
            # legacy single-sheet data â€” fall back to first sheet
            wb_tmp = openpyxl.load_workbook(io.BytesIO(original_bytes), read_only=True)
            sheet_name = wb_tmp.sheetnames[0]
            wb_tmp.close()
            cell = key
        if re.match(r'^[A-Z]{1,3}\d+$', cell):
            sheet_fills.setdefault(sheet_name, {})[cell] = value

    out = write_filled_excel_multi(original_bytes, sheet_fills, form.row_inserts or [])
    if mark_manual:
        try:
            out = mark_manual_cells(out, manual_cells(form))
        except Exception as e:
            print(f"[WARN] Could not mark the boxes left to fill: {e}")
    return out


@router.get("/{form_id}/download")
def download_filled_form(form_id: int, mark: int = 1, db: Session = Depends(get_db)):
    """mark=1 (default): boxes still to be filled by hand are outlined in red. mark=0: a clean copy."""
    form = db.query(FilledForm).filter(FilledForm.id == form_id).first()
    if not form: raise HTTPException(404, "Form not found")
    filled_bytes = _rebuild_filled_bytes(form, mark_manual=bool(mark))
    out_path = os.path.join(OUTPUT_DIR, f"filled_{form_id}_{form.original_filename}")
    with open(out_path, "wb") as f:
        f.write(filled_bytes)
    return FileResponse(out_path, filename=f"filled_{form.original_filename}")


from services.sheet_render import sheet_view_data   # the live preview's grid (looks like Excel)


@router.get("/{form_id}/sheet-view")
def form_sheet_view(form_id: int, db: Session = Depends(get_db)):
    """The filled form, sheet by sheet, laid out like Excel: for the live preview beside Review."""
    form = db.query(FilledForm).filter(FilledForm.id == form_id).first()
    if not form:
        raise HTTPException(404, "Form not found")
    xlsx = _rebuild_filled_bytes(form, mark_manual=False)
    filled = {k for k, v in (form.filled_data or {}).items()
              if "!" in k and str((v.get("value") if isinstance(v, dict) else v) or "").strip()}
    try:
        return {"form_id": form_id, "sheets": sheet_view_data(xlsx, filled, manual_cells(form))}
    except Exception as e:
        raise HTTPException(500, f"Could not show the sheet: {e}")


@router.get("/{form_id}/preview")
def preview_filled_form(form_id: int, db: Session = Depends(get_db)):
    form = db.query(FilledForm).filter(FilledForm.id == form_id).first()
    if not form: raise HTTPException(404, "Form not found")
    filled_bytes = _rebuild_filled_bytes(form)
    out_path = os.path.join(OUTPUT_DIR, f"filled_{form_id}_{form.original_filename}")
    with open(out_path, "wb") as f:
        f.write(filled_bytes)

    try:
        data = read_excel_preview(out_path)
        return {"form_id": form_id, "name": form.original_filename, "sheets": data}
    except Exception as e:
        raise HTTPException(500, f"Could not generate preview: {str(e)}")









