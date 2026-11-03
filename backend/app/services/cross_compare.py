"""
Cross-cell & cross-row comparison for detecting duplicates across
Excel workbooks. Supports exact + fuzzy (Levenshtein) matching.
"""

import hashlib
import io
from dataclasses import dataclass, field
from itertools import combinations
from typing import Dict, List, Optional, Set, Tuple
import numpy as np

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.services.preprocessor import preprocess_text
from app.services.fuzzy_match import levenshtein_similarity, fuzzy_match


# ── Data models ───────────────────────────────────────────────────────────────

@dataclass
class CellRef:
    file_name: str
    sheet_name: str
    row: int
    col: int
    col_letter: str
    raw_value: str
    cleaned_value: str = ""

    def __post_init__(self):
        self.cleaned_value = preprocess_text(self.raw_value) if self.raw_value else ""

    @property
    def label(self):
        return f"{self.file_name}-{self.sheet_name}-{self.col_letter}{self.row}"


@dataclass
class RowRef:
    file_name: str
    sheet_name: str
    row: int
    cells: List[CellRef] = field(default_factory=list)
    combined_raw: str = ""
    combined_cleaned: str = ""
    query_raw: str = ""
    query_cleaned: str = ""

    def __post_init__(self):
        self.combined_raw = " | ".join(c.raw_value for c in self.cells if c.raw_value)
        self.combined_cleaned = preprocess_text(self.combined_raw)
        self.query_cleaned = preprocess_text(self.query_raw) if self.query_raw else ""

    @property
    def label(self):
        return f"{self.file_name}-{self.sheet_name}-Row {self.row}"


@dataclass
class MatchPair:
    original_label: str
    duplicate_label: str
    original_text: str
    duplicate_text: str
    match_type: str       # "Exact" / "Near"
    similarity: float     # 0-100
    level: str            # "Row" / "Cell"
    original_sheet: str = ""
    original_row: int = 0
    original_col: int = 0
    duplicate_sheet: str = ""
    duplicate_row: int = 0
    duplicate_col: int = 0
    method: str = ""      # "Exact" / "Fuzzy" / "Semantic"


# ── Constants ─────────────────────────────────────────────────────────────────

FILL_EXACT_ROW  = PatternFill(start_color="FF9999", end_color="FF9999", fill_type="solid")
FILL_NEAR_ROW   = PatternFill(start_color="FFD699", end_color="FFD699", fill_type="solid")
FILL_EXACT_CELL = PatternFill(start_color="99FF99", end_color="99FF99", fill_type="solid")
FILL_NEAR_CELL  = PatternFill(start_color="FFFFCC", end_color="FFFFCC", fill_type="solid")

_HDR_FILL = PatternFill(start_color="1F4E79", end_color="1F4E79", fill_type="solid")
_HDR_FONT = Font(bold=True, color="FFFFFF", size=11)
_BORDER   = Border(left=Side("thin"), right=Side("thin"),
                   top=Side("thin"),  bottom=Side("thin"))

_SERIAL_HEADERS = {
    "s. no.", "s.no.", "s. no", "sno", "s no", "#",
    "sr", "sr.", "sr. no.", "sl. no.", "sl.no.", "sl no", "no.", "no",
}

_DEFAULT_TARGET = "query"


# ── Column discovery ──────────────────────────────────────────────────────────

def get_available_columns(files):
    """Return {\"file > sheet\": [col_headers]} for all uploaded files."""
    result = {}
    for fname, contents in files:
        wb = load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
        for sname in wb.sheetnames:
            ws = wb[sname]
            hdrs = [str(v).strip() for v in next(ws.iter_rows(max_row=1, values_only=True)) if v]
            if hdrs:
                result[f"{fname} > {sname}"] = hdrs
        wb.close()
    return result


def _find_col_index(headers, col_name):
    """Find 1-indexed column position for col_name (case-insensitive)."""
    if not col_name:
        return None
    target = col_name.strip().lower()
    for i, h in enumerate(headers):
        if h == target:
            return i + 1
    return None


def _is_header_row(row, headers):
    """Return True if the row looks like a header row.

    This catches repeated header rows inside the sheet, e.g. "S. No., Query, ...".
    """
    header_set = {h for h in headers if h}
    if not header_set:
        return False

    row_values = []
    for cell in row:
        val = str(cell.value).strip().lower() if cell.value is not None else ""
        if val:
            row_values.append(val)

    if not row_values:
        return False

    # If every non-empty cell matches a known header, treat this row as a header.
    return all(v in header_set for v in row_values)


# ── Parsing ───────────────────────────────────────────────────────────────────

def parse_excel_file(file_name, contents, target_column=None, filter_to_target=False):
    """Parse all sheets. Returns (rows, cells).

    target_column: "auto" = detect Query col, specific name = that col only, None = all.
    filter_to_target: if True, only include the target column in cells/rows.
    """
    wb = load_workbook(io.BytesIO(contents), read_only=True, data_only=True)
    all_rows, all_cells = [], []

    for sname in wb.sheetnames:
        ws = wb[sname]
        headers = []
        skip_cols = set()
        target_idx = None

        for row_idx, row in enumerate(ws.iter_rows(values_only=False), 1):
            if row_idx == 1:
                for ci, cell in enumerate(row, 1):
                    hval = str(cell.value).strip().lower() if cell.value else ""
                    headers.append(hval)
                    if hval in _SERIAL_HEADERS:
                        skip_cols.add(ci)

                # resolve which column to target
                if target_column:
                    if target_column.lower() == "auto":
                        target_idx = _find_col_index(headers, _DEFAULT_TARGET)
                    else:
                        target_idx = _find_col_index(headers, target_column)
                continue

            if _is_header_row(row, headers):
                continue

            row_cells = []
            query_val = ""
            for ci, cell in enumerate(row, 1):
                if ci in skip_cols:
                    continue
                if target_idx is not None and ci == target_idx:
                    query_val = str(cell.value).strip() if cell.value is not None else ""

                if filter_to_target and target_idx is not None and ci != target_idx:
                    continue

                val = str(cell.value).strip() if cell.value is not None else ""
                if not val or val.lower() == "none":
                    continue

                ref = CellRef(file_name, sname, row_idx, ci,
                              get_column_letter(ci), val)
                row_cells.append(ref)
                all_cells.append(ref)

            if row_cells:
                all_rows.append(RowRef(file_name, sname, row_idx, row_cells, query_raw=query_val))

    wb.close()
    return all_rows, all_cells


# ── Comparison engine ─────────────────────────────────────────────────────────
# Three methods, each switchable on its own:
#   Exact    : SHA-256 of the preprocessed text
#   Fuzzy    : Levenshtein / Jaccard / N-gram  (flagged when ANY of the three reaches its threshold)
#   Semantic : SBERT cosine similarity on the RAW text (one batched forward pass)

def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fuzzy_scores(clean_a, clean_b, threshold):
    """Return (is_match, best_score_pct) using Levenshtein, Jaccard and N-gram.

    `threshold` is 0-100.  The Levenshtein threshold is threshold/100; Jaccard and
    N-gram use 0.8x and 0.9x of it (same scaling as fuzzy_match.is_fuzzy_duplicate).
    """
    t = threshold / 100.0
    is_match, s = fuzzy_match(
        clean_a, clean_b, preprocess=False,
        levenshtein_threshold=t,
        jaccard_threshold=t * 0.8,
        ngram_threshold=t * 0.9,
    )
    return is_match, max(s["levenshtein"], s["jaccard"], s["ngram"]) * 100.0


def _encode(model, texts):
    """Unit-length SBERT embeddings for RAW texts, one batched pass."""
    return model.encode(
        list(texts), convert_to_numpy=True, normalize_embeddings=True,
        batch_size=64, show_progress_bar=False,
    )


def _make_match(a_label, b_label, a_text, b_text, mtype, sim, level,
                a_sheet="", a_row=0, a_col=0, b_sheet="", b_row=0, b_col=0, method=""):
    return MatchPair(a_label, b_label, a_text, b_text, mtype, sim, level,
                     a_sheet, a_row, a_col, b_sheet, b_row, b_col, method)


def compare_rows(rows, threshold=75.0, use_exact=True, use_fuzzy=True):
    """Pairwise row comparison (exact SHA-256 + fuzzy)."""
    matches = []
    hashes = [_sha256(r.combined_cleaned) for r in rows]
    for i, j in combinations(range(len(rows)), 2):
        a, b = rows[i], rows[j]
        if a.file_name == b.file_name and a.sheet_name == b.sheet_name and a.row == b.row:
            continue
        if not a.combined_cleaned or not b.combined_cleaned:
            continue

        # Query-column gate: when both rows have a query, the queries must already be alike.
        if a.query_cleaned and b.query_cleaned and a.query_cleaned != b.query_cleaned:
            if not use_fuzzy:
                continue
            if not _fuzzy_scores(a.query_cleaned, b.query_cleaned, threshold)[0]:
                continue

        same_query = (a.query_cleaned == b.query_cleaned) or not a.query_cleaned
        if use_exact and same_query and hashes[i] == hashes[j]:
            matches.append(_make_match(
                a.label, b.label, a.combined_raw, b.combined_raw,
                "Exact", 100.0, "Row", a.sheet_name, a.row, 0, b.sheet_name, b.row, 0, "Exact"))
        elif use_fuzzy:
            ok, pct = _fuzzy_scores(a.combined_cleaned, b.combined_cleaned, threshold)
            if ok:
                matches.append(_make_match(
                    a.label, b.label, a.combined_raw, b.combined_raw,
                    "Near", round(pct, 1), "Row", a.sheet_name, a.row, 0, b.sheet_name, b.row, 0, "Fuzzy"))
    return matches


def compare_cells(cells, threshold=75.0, use_exact=True, use_fuzzy=True,
                  use_semantic=False, sbert_model=None, semantic_threshold=0.85):
    """Pairwise cell comparison (exact SHA-256 + fuzzy + SBERT). Skips values shorter than 3 chars."""
    matches = []
    valid = [k for k, c in enumerate(cells) if len(c.cleaned_value) >= 3]
    hashes = {k: _sha256(cells[k].cleaned_value) for k in valid}
    done = set()

    def _same_cell(a, b):
        return (a.file_name == b.file_name and a.sheet_name == b.sheet_name
                and a.row == b.row and a.col == b.col)

    if use_exact or use_fuzzy:
        for x in range(len(valid)):
            for y in range(x + 1, len(valid)):
                i, j = valid[x], valid[y]
                a, b = cells[i], cells[j]
                if _same_cell(a, b):
                    continue
                if use_exact and hashes[i] == hashes[j]:
                    matches.append(_make_match(
                        a.label, b.label, a.raw_value, b.raw_value, "Exact", 100.0, "Cell",
                        a.sheet_name, a.row, a.col, b.sheet_name, b.row, b.col, "Exact"))
                    done.add((i, j))
                elif use_fuzzy:
                    ok, pct = _fuzzy_scores(a.cleaned_value, b.cleaned_value, threshold)
                    if ok:
                        matches.append(_make_match(
                            a.label, b.label, a.raw_value, b.raw_value, "Near", round(pct, 1), "Cell",
                            a.sheet_name, a.row, a.col, b.sheet_name, b.row, b.col, "Fuzzy"))
                        done.add((i, j))

    if use_semantic and len(valid) > 1:
        if sbert_model is None:
            import logging as _logging
            _logging.getLogger(__name__).warning("compare_cells: semantic requested but SBERT is not loaded — skipped.")
        else:
            emb = _encode(sbert_model, [cells[k].raw_value for k in valid])
            block = 1000  # limits memory of the similarity matrix
            for start in range(0, len(valid), block):
                sims = emb[start:start + block] @ emb.T
                for r_off, y in np.argwhere(sims >= semantic_threshold):
                    x = start + int(r_off)
                    y = int(y)
                    if y <= x:
                        continue
                    i, j = valid[x], valid[y]
                    a, b = cells[i], cells[j]
                    if (i, j) in done or _same_cell(a, b):
                        continue
                    matches.append(_make_match(
                        a.label, b.label, a.raw_value, b.raw_value, "Near",
                        round(float(sims[r_off, y]) * 100.0, 1), "Cell",
                        a.sheet_name, a.row, a.col, b.sheet_name, b.row, b.col, "Semantic"))
    return matches


def compare_columns_within_rows(
    file_name: str,
    contents: bytes,
    col1_name: str,
    col2_name: str,
    threshold: float = 75.0,
    use_exact: bool = True,
    use_fuzzy: bool = True,
    use_semantic: bool = False,
    sbert_model=None,
    semantic_threshold: float = 0.85,
) -> List[MatchPair]:
    """Compare two named columns WITHIN the same row — no cross-row comparison.

    For each data row, col1_name[RowN] is compared against col2_name[RowN] only.

    Per row:
      * Exact    : SHA-256 of the preprocessed texts is identical.
      * Near     : any of Levenshtein / Jaccard / N-gram reaches its threshold
                   OR SBERT cosine similarity >= semantic_threshold.
    The reported similarity is the highest score among the methods that fired.
    Labels use the cell format "{file}-{sheet}-{col_letter}{row}" (e.g. data.xlsx-Sheet1-D5).
    """
    import logging as _logging
    _log = _logging.getLogger(__name__)

    col1_lower = col1_name.strip().lower()
    col2_lower = col2_name.strip().lower()

    # (sheet, excel_row, col1_idx, col2_idx, raw1, raw2, clean1, clean2)
    pairs: list = []

    wb = load_workbook(io.BytesIO(contents), read_only=True, data_only=True)

    for sname in wb.sheetnames:
        ws = wb[sname]

        header_row = next(ws.iter_rows(max_row=1, values_only=True), None)
        if header_row is None:
            _log.warning("compare_columns_within_rows: sheet '%s' has no header row — skipping.", sname)
            continue

        header_map: Dict[str, int] = {}
        for ci, val in enumerate(header_row):
            if val is not None:
                header_map[str(val).strip().lower()] = ci

        col1_idx = header_map.get(col1_lower)
        col2_idx = header_map.get(col2_lower)
        if col1_idx is None or col2_idx is None:
            _log.warning("compare_columns_within_rows: column(s) not found in sheet '%s' — skipping sheet.", sname)
            continue

        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            raw1 = row[col1_idx] if col1_idx < len(row) else None
            raw2 = row[col2_idx] if col2_idx < len(row) else None
            if raw1 is None or raw2 is None:
                continue
            str1, str2 = str(raw1).strip(), str(raw2).strip()
            if not str1 or not str2:
                continue
            pairs.append((sname, row_idx, col1_idx, col2_idx, str1, str2,
                          preprocess_text(str1), preprocess_text(str2)))

    wb.close()

    # SBERT: one batched pass per column, on the RAW text, cosine = dot product of unit vectors.
    cos = None
    if use_semantic and pairs:
        if sbert_model is None:
            _log.warning("compare_columns_within_rows: semantic requested but SBERT is not loaded — skipped.")
        else:
            e1 = _encode(sbert_model, [p[4] for p in pairs])
            e2 = _encode(sbert_model, [p[5] for p in pairs])
            cos = np.sum(e1 * e2, axis=1)

    matches: List[MatchPair] = []
    for k, (sname, row_idx, c1, c2, str1, str2, clean1, clean2) in enumerate(pairs):
        label1 = f"{file_name}-{sname}-{get_column_letter(c1 + 1)}{row_idx}"
        label2 = f"{file_name}-{sname}-{get_column_letter(c2 + 1)}{row_idx}"
        both_clean = bool(clean1) and bool(clean2)

        mtype, method, sim = None, "", 0.0
        if use_exact and both_clean and _sha256(clean1) == _sha256(clean2):
            mtype, method, sim = "Exact", "Exact", 100.0
        else:
            if use_fuzzy and both_clean:
                ok, pct = _fuzzy_scores(clean1, clean2, threshold)
                if ok:
                    mtype, method, sim = "Near", "Fuzzy", pct
            if cos is not None:
                sem_pct = max(0.0, float(cos[k])) * 100.0
                if sem_pct >= semantic_threshold * 100.0 and sem_pct > sim:
                    mtype, method, sim = "Near", "Semantic", sem_pct

        if mtype:
            matches.append(MatchPair(
                original_label=label1, duplicate_label=label2,
                original_text=str1, duplicate_text=str2,
                match_type=mtype, similarity=round(sim, 1), level="Cell",
                original_sheet=sname, original_row=row_idx, original_col=c1 + 1,
                duplicate_sheet=sname, duplicate_row=row_idx, duplicate_col=c2 + 1,
                method=method,
            ))

    matches.sort(key=lambda m: m.similarity, reverse=True)
    _log.info(
        "compare_columns_within_rows: %d pairs flagged (col1='%s', col2='%s', fuzzy>=%.1f, sbert>=%.2f, "
        "exact=%s, fuzzy=%s, semantic=%s)",
        len(matches), col1_name, col2_name, threshold, semantic_threshold,
        use_exact, use_fuzzy, use_semantic,
    )
    return matches


# ── Main entry point ──────────────────────────────────────────────────────────

def run_cross_comparison(files, threshold=75.0, do_row_compare=True,
                         do_cell_compare=True, target_column="auto",
                         use_exact=True, use_fuzzy=True, use_semantic=False,
                         sbert_model=None, semantic_threshold=0.85):
    """Parse files and run cross-comparison. Returns (row_matches, cell_matches).

    Row-row comparison: uses the FULL row (all columns concatenated) so that
    we detect duplicate rows regardless of which column is the query column.
    Methods: exact (SHA-256) + fuzzy.

    Cell-cell comparison: restricted to the target_column only (query column),
    so we flag duplicate query texts across sheets/files.
    Methods: exact (SHA-256) + fuzzy + semantic (SBERT).
    """
    all_rows: List[RowRef] = []
    all_cells: List[CellRef] = []

    for fname, contents in files:
        # Full-row parse: no column filter so every cell in the row is included.
        if do_row_compare:
            rows, _ = parse_excel_file(fname, contents, target_column=target_column, filter_to_target=False)
            all_rows.extend(rows)

        # Cell parse: restricted to the target column only.
        if do_cell_compare:
            _, cells = parse_excel_file(fname, contents, target_column, filter_to_target=True)
            all_cells.extend(cells)

    row_matches = (
        compare_rows(all_rows, threshold, use_exact=use_exact, use_fuzzy=use_fuzzy)
        if do_row_compare else []
    )
    cell_matches = (
        compare_cells(all_cells, threshold, use_exact=use_exact, use_fuzzy=use_fuzzy,
                      use_semantic=use_semantic, sbert_model=sbert_model,
                      semantic_threshold=semantic_threshold)
        if do_cell_compare else []
    )

    row_matches.sort(key=lambda m: m.similarity, reverse=True)
    cell_matches.sort(key=lambda m: m.similarity, reverse=True)
    return row_matches, cell_matches


# ── Report generation ─────────────────────────────────────────────────────────

def generate_comparison_report(row_matches, cell_matches):
    """Generate styled .xlsx report with Row Duplicates, Cell Duplicates, Summary sheets."""
    wb = Workbook()

    ws_rows = wb.active
    ws_rows.title = "Row Duplicates"
    _write_matches_sheet(ws_rows, row_matches)

    ws_cells = wb.create_sheet("Cell Duplicates")
    _write_matches_sheet(ws_cells, cell_matches)

    ws_sum = wb.create_sheet("Summary")
    _write_summary(ws_sum, row_matches, cell_matches)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _write_matches_sheet(ws, matches):
    headers = ["Original", "Duplicate", "Type", "Similarity (%)"]
    for ci, h in enumerate(headers, 1):
        c = ws.cell(row=1, column=ci, value=h)
        c.fill, c.font, c.border = _HDR_FILL, _HDR_FONT, _BORDER
        c.alignment = Alignment(horizontal="center", vertical="center")

    exact_bg = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")
    near_bg  = PatternFill(start_color="FFEB9C", end_color="FFEB9C", fill_type="solid")

    for ri, m in enumerate(matches, 2):
        ws.cell(ri, 1, m.original_label).border = _BORDER
        ws.cell(ri, 2, m.duplicate_label).border = _BORDER

        tc = ws.cell(ri, 3, m.match_type)
        tc.border, tc.alignment = _BORDER, Alignment(horizontal="center")
        tc.fill = exact_bg if m.match_type == "Exact" else near_bg

        sc = ws.cell(ri, 4, m.similarity)
        sc.border, sc.number_format = _BORDER, "0"
        sc.alignment = Alignment(horizontal="center")

    ws.column_dimensions["A"].width = 55
    ws.column_dimensions["B"].width = 55
    ws.column_dimensions["C"].width = 10
    ws.column_dimensions["D"].width = 16
    ws.freeze_panes = "A2"


def _write_summary(ws, row_m, cell_m):
    ws.cell(1, 1, "Cross-Comparison Summary").font = Font(bold=True, size=14, color="1F4E79")
    ws.merge_cells("A1:D1")

    lines = [
        ("", ""),
        ("Row-to-Row Duplicates", ""),
        ("  Total pairs found", len(row_m)),
        ("  Exact matches", sum(1 for m in row_m if m.match_type == "Exact")),
        ("  Near matches",  sum(1 for m in row_m if m.match_type == "Near")),
        ("", ""),
        ("Cell-to-Cell Duplicates", ""),
        ("  Total pairs found", len(cell_m)),
        ("  Exact matches", sum(1 for m in cell_m if m.match_type == "Exact")),
        ("  Near matches",  sum(1 for m in cell_m if m.match_type == "Near")),
        ("", ""),
        ("Overall", ""),
        ("  Total duplicate pairs", len(row_m) + len(cell_m)),
    ]
    for ri, (label, val) in enumerate(lines, 3):
        lc = ws.cell(ri, 1, label)
        if label and not label.startswith(" "):
            lc.font = Font(bold=True, size=11)
        if val != "":
            ws.cell(ri, 2, val)

    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 15


# ── Color-coded workbook ─────────────────────────────────────────────────────

def generate_colored_workbook(contents, row_matches, cell_matches):
    """Return a copy of the input workbook with duplicate cells highlighted."""
    wb = load_workbook(io.BytesIO(contents))

    # build lookup dicts
    row_colors = {}
    for m in row_matches:
        fill = FILL_EXACT_ROW if m.match_type == "Exact" else FILL_NEAR_ROW
        for key in [(m.original_sheet, m.original_row), (m.duplicate_sheet, m.duplicate_row)]:
            if key not in row_colors or m.match_type == "Exact":
                row_colors[key] = fill

    cell_colors = {}
    for m in cell_matches:
        fill = FILL_EXACT_CELL if m.match_type == "Exact" else FILL_NEAR_CELL
        for key in [(m.original_sheet, m.original_row, m.original_col),
                    (m.duplicate_sheet, m.duplicate_row, m.duplicate_col)]:
            if key not in cell_colors or m.match_type == "Exact":
                cell_colors[key] = fill

    # apply colors
    for sname in wb.sheetnames:
        ws = wb[sname]
        for row in ws.iter_rows(min_row=2):
            ridx = row[0].row
            if (sname, ridx) in row_colors:
                for cell in row:
                    cell.fill = row_colors[(sname, ridx)]
            else:
                for cell in row:
                    key = (sname, ridx, cell.column)
                    if key in cell_colors:
                        cell.fill = cell_colors[key]

    # legend
    ws0 = wb[wb.sheetnames[0]]
    lcol = ws0.max_column + 2
    ws0.cell(1, lcol, "Color Index").font = Font(bold=True, size=11)
    for i, (txt, fill) in enumerate([
        ("Exact Row Duplicates",  FILL_EXACT_ROW),
        ("Near Row Duplicates",   FILL_NEAR_ROW),
        ("Exact Cell Duplicates", FILL_EXACT_CELL),
        ("Near Cell Duplicates",  FILL_NEAR_CELL),
    ], 2):
        c = ws0.cell(i, lcol, txt)
        c.fill, c.font = fill, Font(size=10)
    ws0.column_dimensions[get_column_letter(lcol)].width = 30

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
