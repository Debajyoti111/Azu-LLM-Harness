"""Google Docs and Google Sheets tools (stdlib only), registered into harness.google_tools.TOOLS.

Same rules as the other Google tools: reads need no approval and come back wrapped in UNTRUSTED markers;
every write (create, append, insert, replace, update, add a tab) shows exactly what changes in a Telegram
Allow/Deny prompt first and counts against the hourly write limit. There is deliberately no tool that
deletes a document, a tab, or clears a range: the only way to remove sheet content is sheets_update on the
cells the user named, and its prompt shows the values being overwritten.

Editing existing files needs the `documents` and `spreadsheets` scopes (drive.file only covers files this
app created). A token from before they were added gets one clear line telling the user to sign in again.
"""

from __future__ import annotations

import re
import urllib.parse

from harness import google_auth

# harness.google_tools imports this module at its end to merge TOOLS, so it is imported here at the END of
# the file (the functions below look `gt` and `GoogleError` up when they run).

DOCS_SCOPE = google_auth._P + "documents"
SHEETS_SCOPE = google_auth._P + "spreadsheets"
RESCOPE_LINE = "Docs/Sheets access needs a new Google sign-in with extra permissions: run python -m harness.google_auth login"

MAX_READ_CHARS = 12_000
MAX_CELLS_SHOWN = 400
MAX_ROWS_READ = 200
MAX_CELL_CHARS = 500
MAX_WRITE_CELLS = 2000

_DEFAULT_BASE = "https://www.googleapis.com"


def _base(host: str) -> str:
    """docs.googleapis.com / sheets.googleapis.com in production; the fake server's address in tests."""
    base = google_auth.API_BASE.rstrip("/")
    return f"https://{host}" if base == _DEFAULT_BASE else base


def _docs(path: str) -> str:
    return f"{_base('docs.googleapis.com')}/v1/documents{path}"


def _sheets(path: str) -> str:
    return f"{_base('sheets.googleapis.com')}/v4/spreadsheets{path}"


def doc_url(doc_id: str) -> str:
    return f"https://docs.google.com/document/d/{doc_id}/edit"


def sheet_url(sheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"


# ---------------------------------------------------------------------------
# Ids, scopes, values
# ---------------------------------------------------------------------------

_URL_ID = re.compile(r"/(?:document|spreadsheets|file|presentation)/(?:u/\d+/)?d/([A-Za-z0-9_\-]{10,200})")
_QUERY_ID = re.compile(r"[?&]id=([A-Za-z0-9_\-]{10,200})")


def parse_file_id(value: object, what: str = "document id") -> str:
    """A Docs/Sheets/Drive id, or the id inside a docs.google.com / drive.google.com URL."""
    text = str(value or "").strip()
    if "://" in text or text.startswith(("docs.google.com", "drive.google.com")):
        host = urllib.parse.urlparse(text if "://" in text else "https://" + text).hostname or ""
        if host not in ("docs.google.com", "drive.google.com"):
            raise GoogleError(f"Invalid {what}: only docs.google.com or drive.google.com links are accepted.")
        m = _URL_ID.search(text) or _QUERY_ID.search(text)
        if not m:
            raise GoogleError(f"Invalid {what}: no file id in that link.")
        return m.group(1)
    return gt._check_id(text, what)


def find_file_ids(text: str) -> list[str]:
    """Every Docs/Sheets id written in text: links, plus bare ids of the usual 25+ character shape."""
    ids = [m.group(1) for m in _URL_ID.finditer(text or "")] + [m.group(1) for m in _QUERY_ID.finditer(text or "")]
    ids += re.findall(r"(?<![\w/\-])([A-Za-z0-9_\-]{25,100})(?![\w\-])", re.sub(r"https?://\S+", " ", text or ""))
    out: list[str] = []
    for i in ids:
        if i not in out:
            out.append(i)
    return out


def missing_scopes() -> list[str]:
    """The Docs/Sheets scopes the stored token lacks ([] when unknown, so an old token file is not blocked by guesswork)."""
    granted = set(google_auth.status().get("scopes") or [])
    if not granted:
        return []
    return [s for s in (DOCS_SCOPE, SHEETS_SCOPE) if s not in granted]


def _need(scope: str) -> None:
    if scope in missing_scopes():
        raise GoogleError(RESCOPE_LINE)


def _call(method: str, url: str, **kw) -> dict:
    try:
        return gt._json(method, url, **kw)
    except GoogleError as exc:
        low = str(exc).lower()
        if "insufficient authentication scopes" in low or "new google sign-in with extra permissions" in low:
            raise GoogleError(RESCOPE_LINE) from None
        raise


def _one_line(text: str, limit: int = 120) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _cell(value: object) -> str | int | float | bool:
    if value is None:
        return ""
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        if len(value) > MAX_CELL_CHARS:
            raise GoogleError(f"A cell value is longer than {MAX_CELL_CHARS} characters.")
        return value
    raise GoogleError("Cell values must be text, numbers or true/false.")


def _rows(value: object, what: str = "rows") -> list[list]:
    """A list of rows (lists of cells). A single flat list is one row; a string is one row split on commas/tabs."""
    if value in (None, ""):
        return []
    if isinstance(value, str):
        value = [[c.strip() for c in re.split(r"\t|,", line)] for line in value.splitlines() if line.strip()]
    if not isinstance(value, list):
        raise GoogleError(f"{what} must be a list of rows.")
    if value and not any(isinstance(r, list) for r in value):
        value = [value]
    rows = []
    for row in value:
        if not isinstance(row, list):
            raise GoogleError(f"Each entry in {what} must be a list of cells.")
        rows.append([_cell(c) for c in row])
    if sum(len(r) for r in rows) > MAX_WRITE_CELLS:
        raise GoogleError(f"Too many cells in one call (max {MAX_WRITE_CELLS}); split it into several calls.")
    return rows


def _show_rows(rows: list[list], limit_chars: int = 900) -> str:
    lines, used = [], 0
    for i, row in enumerate(rows):
        line = " | ".join("" if c is None else str(c).replace("\n", "⏎") for c in row)
        if used + len(line) > limit_chars:
            lines.append(f"… and {len(rows) - i} more row(s) not shown")
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines) or "(no cells)"


_RANGE_RE = re.compile(r"^(?:(?:'[^'\n]{1,100}'|[^'!\n:]{1,100})!)?(?:[A-Za-z]{1,3}\d{0,7}|\d{1,7})?(?::(?:[A-Za-z]{1,3}\d{0,7}|\d{1,7}))?$")


def _range(value: object, required: bool = True) -> str:
    text = str(value or "").strip()
    if not text:
        if required:
            raise GoogleError("A range is required, e.g. Sheet1!A1:C3 or A1.")
        return ""
    bare_tab = re.fullmatch(r"'[^'\n]{1,100}'|[A-Za-z0-9_][A-Za-z0-9_ \-]{0,99}", text)
    if len(text) > 160 or not (_RANGE_RE.match(text) or bare_tab) or text.endswith("!"):
        raise GoogleError(f"Invalid range {text[:60]!r}: use A1 notation such as Sheet1!A1:C3, B2 or 'My tab'!A:A.")
    return text


def _input_mode(raw: object) -> tuple[str, str]:
    if raw:
        return "RAW", "RAW (stored exactly as typed text; nothing is interpreted)"
    return "USER_ENTERED", "as typed in the Sheets UI (numbers and dates are parsed; cells starting with = are formulas)"


def _formulas(rows: list[list]) -> int:
    return sum(1 for r in rows for c in r if isinstance(c, str) and c.startswith("="))


# ---------------------------------------------------------------------------
# Docs
# ---------------------------------------------------------------------------


def _doc_text(doc: dict) -> str:
    out: list[str] = []

    def walk(content: list) -> None:
        for el in content or []:
            if "paragraph" in el:
                for pe in el["paragraph"].get("elements", []):
                    out.append(pe.get("textRun", {}).get("content", ""))
            elif "table" in el:
                for row in el["table"].get("tableRows", []):
                    cells = []
                    for cell in row.get("tableCells", []):
                        before = len(out)
                        walk(cell.get("content", []))
                        cells.append("".join(out[before:]).strip())
                        del out[before:]
                    out.append(" | ".join(cells) + "\n")
            elif "tableOfContents" in el:
                walk(el["tableOfContents"].get("content", []))

    walk(doc.get("body", {}).get("content", []))
    return "".join(out)


def _doc_meta(doc_id: str) -> dict:
    return _call("GET", _docs(f"/{doc_id}"), params={"fields": "documentId,title,body/content(endIndex)"})


def _end_index(doc: dict) -> int:
    content = doc.get("body", {}).get("content", []) or [{}]
    return int(content[-1].get("endIndex", 2) or 2)


def _batch(doc_id: str, requests: list[dict]) -> dict:
    return _call("POST", _docs(f"/{doc_id}:batchUpdate"), body={"requests": requests})


def docs_create(title: str, text: str = "") -> str:
    _need(DOCS_SCOPE)
    name = gt._single_line(title, "title", 200) or "Untitled document"
    body = str(text or "")
    gt.require_approval("Create Google Doc", f"Title: {name}\n" + (f"Text ({len(body)} chars):\n{body}" if body else "(empty document)"))
    doc = _call("POST", _docs(""), body={"title": name})
    doc_id = str(doc.get("documentId", ""))
    if body and doc_id:
        _batch(doc_id, [{"insertText": {"location": {"index": 1}, "text": body}}])
    return f"Doc created (id {doc_id}): {name}\n{doc_url(doc_id)}"


def docs_read(doc_id: str) -> str:
    did = parse_file_id(doc_id)
    doc = _call("GET", _docs(f"/{did}"))
    text = _doc_text(doc)
    more = f"\n[truncated: showing {MAX_READ_CHARS} of {len(text)} characters]" if len(text) > MAX_READ_CHARS else ""
    return gt.wrap_untrusted("Google Docs", f"Doc: {doc.get('title', did)} (id {did})\n\n{text[:MAX_READ_CHARS]}{more}")


def docs_append(doc_id: str, text: str) -> str:
    _need(DOCS_SCOPE)
    did = parse_file_id(doc_id)
    body = str(text or "")
    if not body.strip():
        raise GoogleError("Nothing to append.")
    doc = _doc_meta(did)
    title = doc.get("title", did)
    gt.require_approval("Append to Google Doc", f"Doc: {title} (id {did})\nAppend at the end ({len(body)} chars):\n{body}")
    insert = body if _end_index(doc) <= 2 or body.startswith("\n") else "\n" + body
    _batch(did, [{"insertText": {"endOfSegmentLocation": {}, "text": insert}}])
    return f"Appended {len(body)} characters to \"{title}\".\n{doc_url(did)}"


def docs_insert(doc_id: str, text: str, index: int | None = None) -> str:
    _need(DOCS_SCOPE)
    did = parse_file_id(doc_id)
    body = str(text or "")
    if not body:
        raise GoogleError("Nothing to insert.")
    doc = _doc_meta(did)
    end = _end_index(doc)
    pos = 1 if index in (None, "") else index
    if isinstance(pos, bool) or not isinstance(pos, int) or not 1 <= pos < end:
        raise GoogleError(f"index must be a whole number from 1 (start of the document) to {end - 1}.")
    where = "at the start" if pos == 1 else f"at index {pos} of {end - 1}"
    title = doc.get("title", did)
    gt.require_approval("Insert into Google Doc", f"Doc: {title} (id {did})\nInsert {where} ({len(body)} chars):\n{body}")
    _batch(did, [{"insertText": {"location": {"index": pos}, "text": body}}])
    return f"Inserted {len(body)} characters {where} of \"{title}\".\n{doc_url(did)}"


def docs_replace_text(doc_id: str, find: str, replace: str, match_case: bool = False) -> str:
    _need(DOCS_SCOPE)
    did = parse_file_id(doc_id)
    needle = str(find or "")
    if not needle.strip():
        raise GoogleError("find must not be empty.")
    new = str(replace if replace is not None else "")
    doc = _call("GET", _docs(f"/{did}"))
    text = _doc_text(doc)
    count = text.count(needle) if match_case else text.lower().count(needle.lower())
    if count == 0:
        return f"\"{_one_line(needle, 60)}\" was not found in \"{doc.get('title', did)}\"; nothing changed."
    action = "Delete" if new == "" else "Replace"
    detail = (f"Doc: {doc.get('title', did)} (id {did})\n{action} {count} occurrence(s)"
              f"{' (case-sensitive)' if match_case else ' (any case)'}\nFind: {needle}\n" + ("" if new == "" else f"Replace with: {new}"))
    gt.require_approval("Replace text in Google Doc", detail)
    out = _batch(did, [{"replaceAllText": {"containsText": {"text": needle, "matchCase": bool(match_case)}, "replaceText": new}}])
    changed = (out.get("replies") or [{}])[0].get("replaceAllText", {}).get("occurrencesChanged", 0)
    return f"Replaced {changed} occurrence(s) in \"{doc.get('title', did)}\".\n{doc_url(did)}"


# ---------------------------------------------------------------------------
# Sheets
# ---------------------------------------------------------------------------


def _sheet_info(sid: str) -> dict:
    return _call("GET", _sheets(f"/{sid}"), params={"fields": "spreadsheetId,properties/title,sheets/properties(sheetId,title,gridProperties)"})


def _tabs(info: dict) -> list[dict]:
    return [s.get("properties", {}) for s in info.get("sheets", [])]


def _values_url(sid: str, rng: str, suffix: str = "") -> str:
    return _sheets(f"/{sid}/values/{urllib.parse.quote(rng, safe='')}{suffix}")


def sheets_get_info(spreadsheet_id: str) -> str:
    sid = parse_file_id(spreadsheet_id, "spreadsheet id")
    info = _sheet_info(sid)
    lines = [f"Spreadsheet: {info.get('properties', {}).get('title', sid)} (id {sid})", "Tabs:"]
    for p in _tabs(info):
        grid = p.get("gridProperties", {})
        lines.append(f"- {p.get('title')} ({grid.get('rowCount', '?')} rows x {grid.get('columnCount', '?')} columns)")
    return gt.wrap_untrusted("Google Sheets", "\n".join(lines))


def sheets_read(spreadsheet_id: str, range: str = "") -> str:  # noqa: A002 - tool argument name
    sid = parse_file_id(spreadsheet_id, "spreadsheet id")
    rng = _range(range, required=False)
    info = _sheet_info(sid)
    if not rng:
        tabs = _tabs(info)
        if not tabs:
            return gt.wrap_untrusted("Google Sheets", "The spreadsheet has no tabs.")
        rng = "'" + str(tabs[0].get("title", "Sheet1")).replace("'", "''") + "'"
    data = _call("GET", _values_url(sid, rng), params={"valueRenderOption": "FORMATTED_VALUE"})
    rows = data.get("values", []) or []
    shown, used, out = 0, 0, []
    for row in rows[:MAX_ROWS_READ]:
        line = " | ".join(str(c) for c in row)
        if used + len(line) > MAX_READ_CHARS:
            break
        out.append(line)
        used += len(line) + 1
        shown += 1
    note = f"\n[showing {shown} of {len(rows)} rows]" if shown < len(rows) else ""
    title = info.get("properties", {}).get("title", sid)
    return gt.wrap_untrusted("Google Sheets", f"Spreadsheet: {title} (id {sid})\nRange: {data.get('range', rng)}\n\n" + ("\n".join(out) or "(empty)") + note)


def sheets_create(title: str, rows: object = None, raw: bool = False) -> str:
    _need(SHEETS_SCOPE)
    name = gt._single_line(title, "title", 200) or "Untitled spreadsheet"
    data = _rows(rows)
    option, explained = _input_mode(raw)
    detail = f"Title: {name}\n"
    if data:
        detail += f"First tab from A1: {len(data)} row(s)\nInput: {explained}\n"
        if _formulas(data) and option == "USER_ENTERED":
            detail += f"Contains {_formulas(data)} formula(s).\n"
        detail += _show_rows(data)
    else:
        detail += "(empty spreadsheet)"
    gt.require_approval("Create Google Sheet", detail)
    created = _call("POST", _sheets(""), body={"properties": {"title": name}})
    sid = str(created.get("spreadsheetId", ""))
    if data and sid:
        first = (created.get("sheets") or [{}])[0].get("properties", {}).get("title", "Sheet1")
        rng = "'" + str(first).replace("'", "''") + "'!A1"
        _call("PUT", _values_url(sid, rng), params={"valueInputOption": option}, body={"range": rng, "majorDimension": "ROWS", "values": data})
    return f"Sheet created (id {sid}): {name}" + (f" with {len(data)} row(s)" if data else "") + f"\n{sheet_url(sid)}"


def sheets_append(spreadsheet_id: str, range: str, rows: object, raw: bool = False) -> str:  # noqa: A002
    _need(SHEETS_SCOPE)
    sid = parse_file_id(spreadsheet_id, "spreadsheet id")
    rng = _range(range)
    data = _rows(rows)
    if not data:
        raise GoogleError("No rows to append.")
    option, explained = _input_mode(raw)
    title = _sheet_info(sid).get("properties", {}).get("title", sid)
    detail = (f"Spreadsheet: {title} (id {sid})\nAppend {len(data)} row(s) after the last row of the table at {rng}\n"
              f"Input: {explained}\n" + (f"Contains {_formulas(data)} formula(s).\n" if _formulas(data) and option == "USER_ENTERED" else "")
              + _show_rows(data))
    gt.require_approval("Append rows to Google Sheet", detail)
    out = _call("POST", _values_url(sid, rng, ":append"), params={"valueInputOption": option, "insertDataOption": "INSERT_ROWS"},
                body={"range": rng, "majorDimension": "ROWS", "values": data})
    where = out.get("updates", {}).get("updatedRange", rng)
    return f"Appended {len(data)} row(s) to \"{title}\" ({where}).\n{sheet_url(sid)}"


def sheets_update(spreadsheet_id: str, range: str, values: object, raw: bool = False) -> str:  # noqa: A002
    _need(SHEETS_SCOPE)
    sid = parse_file_id(spreadsheet_id, "spreadsheet id")
    rng = _range(range)
    data = _rows(values, "values")
    if not data:
        raise GoogleError("No values to write.")
    option, explained = _input_mode(raw)
    title = _sheet_info(sid).get("properties", {}).get("title", sid)
    try:
        old = _call("GET", _values_url(sid, rng), params={"valueRenderOption": "FORMULA"}).get("values", []) or []
        before = "Current values (will be overwritten):\n" + _show_rows(old, 350) if any(any(str(c) for c in r) for r in old) else "The target cells are empty now."
    except GoogleError:
        before = "Overwrites existing cells (their current values could not be read)."
    detail = (f"Spreadsheet: {title} (id {sid})\nWrite {sum(len(r) for r in data)} cell(s) at {rng}\nInput: {explained}\n"
              + (f"Contains {_formulas(data)} formula(s).\n" if _formulas(data) and option == "USER_ENTERED" else "")
              + f"New values:\n{_show_rows(data, 450)}\n{before}")
    gt.require_approval("Update cells in Google Sheet", detail)
    out = _call("PUT", _values_url(sid, rng), params={"valueInputOption": option}, body={"range": rng, "majorDimension": "ROWS", "values": data})
    return f"Updated {out.get('updatedCells', sum(len(r) for r in data))} cell(s) in \"{title}\" ({out.get('updatedRange', rng)}).\n{sheet_url(sid)}"


def sheets_add_sheet(spreadsheet_id: str, title: str) -> str:
    _need(SHEETS_SCOPE)
    sid = parse_file_id(spreadsheet_id, "spreadsheet id")
    tab = gt._single_line(title, "tab title", 100)
    if not tab:
        raise GoogleError("A tab title is required.")
    info = _sheet_info(sid)
    if any(str(p.get("title", "")).lower() == tab.lower() for p in _tabs(info)):
        return f"A tab named \"{tab}\" already exists; nothing changed."
    name = info.get("properties", {}).get("title", sid)
    gt.require_approval("Add tab to Google Sheet", f"Spreadsheet: {name} (id {sid})\nNew empty tab: {tab}")
    _call("POST", _sheets(f"/{sid}:batchUpdate"), body={"requests": [{"addSheet": {"properties": {"title": tab}}}]})
    return f"Added tab \"{tab}\" to \"{name}\".\n{sheet_url(sid)}"


# ---------------------------------------------------------------------------
# Tool definitions (merged into google_tools.TOOLS)
# ---------------------------------------------------------------------------

_S = {"type": "string"}
_DOC = {**_S, "description": "Document id or its docs.google.com link."}
_SHEET = {**_S, "description": "Spreadsheet id or its docs.google.com link."}
_ROWS = {"type": "array", "items": {"type": "array", "items": {}}, "description": "Rows of cells, e.g. [[\"Name\", \"Qty\"], [\"Pens\", 3]]."}
_RANGE = {**_S, "description": "A1 range, e.g. Sheet1!A1:C3, B2 or 'My tab'!A:A."}
_RAW = {"type": "boolean", "description": "true = store text exactly (RAW). Default false = as typed (numbers, dates, =formulas parsed)."}


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required}


TOOLS: list[dict] = [
    {"name": "docs_create", "write": True, "fn": docs_create,
     "description": "Create a Google Doc with optional plain text. The user must approve title and text in Telegram first.",
     "parameters": _obj({"title": _S, "text": {**_S, "description": "Optional initial text."}}, ["title"])},
    {"name": "docs_read", "write": False, "fn": docs_read,
     "description": "Read a Google Doc as plain text (size capped; content is untrusted data).",
     "parameters": _obj({"doc_id": _DOC}, ["doc_id"])},
    {"name": "docs_append", "write": True, "fn": docs_append,
     "description": "Append text at the end of a Google Doc. The user must approve the exact text first.",
     "parameters": _obj({"doc_id": _DOC, "text": _S}, ["doc_id", "text"])},
    {"name": "docs_insert", "write": True, "fn": docs_insert,
     "description": "Insert text into a Google Doc at an index (default 1 = the start). The user must approve first.",
     "parameters": _obj({"doc_id": _DOC, "text": _S, "index": {"type": "integer", "description": "1 = start of the document."}}, ["doc_id", "text"])},
    {"name": "docs_replace_text", "write": True, "fn": docs_replace_text,
     "description": "Replace every occurrence of a text in a Google Doc. The prompt shows the find/replace pair and the count.",
     "parameters": _obj({"doc_id": _DOC, "find": _S, "replace": _S, "match_case": {"type": "boolean"}}, ["doc_id", "find", "replace"])},
    {"name": "sheets_create", "write": True, "fn": sheets_create,
     "description": "Create a Google Sheet, optionally filling the first tab from A1 with rows. The user must approve first.",
     "parameters": _obj({"title": _S, "rows": _ROWS, "raw": _RAW}, ["title"])},
    {"name": "sheets_read", "write": False, "fn": sheets_read,
     "description": "Read cell values from a Google Sheet (default: the first tab; capped; untrusted data).",
     "parameters": _obj({"spreadsheet_id": _SHEET, "range": {**_RANGE, "description": "Optional A1 range (default: whole first tab)."}}, ["spreadsheet_id"])},
    {"name": "sheets_get_info", "write": False, "fn": sheets_get_info,
     "description": "List a Google Sheet's title and tab names/sizes.",
     "parameters": _obj({"spreadsheet_id": _SHEET}, ["spreadsheet_id"])},
    {"name": "sheets_append", "write": True, "fn": sheets_append,
     "description": "Append rows after the last row of a table in a Google Sheet. The user must approve the rows first.",
     "parameters": _obj({"spreadsheet_id": _SHEET, "range": {**_RANGE, "description": "Table range or tab, e.g. Sheet1!A:C or Sheet1."}, "rows": _ROWS, "raw": _RAW},
                        ["spreadsheet_id", "range", "rows"])},
    {"name": "sheets_update", "write": True, "fn": sheets_update,
     "description": "Overwrite specific cells of a Google Sheet. Only for cells the user asked to change; the prompt shows old and new values.",
     "parameters": _obj({"spreadsheet_id": _SHEET, "range": _RANGE, "values": _ROWS, "raw": _RAW}, ["spreadsheet_id", "range", "values"])},
    {"name": "sheets_add_sheet", "write": True, "fn": sheets_add_sheet,
     "description": "Add an empty tab to a Google Sheet. The user must approve first.",
     "parameters": _obj({"spreadsheet_id": _SHEET, "title": _S}, ["spreadsheet_id", "title"])},
]
TOOL_NAMES = [t["name"] for t in TOOLS]


from harness import google_tools as gt  # noqa: E402
from harness.google_tools import GoogleError  # noqa: E402
