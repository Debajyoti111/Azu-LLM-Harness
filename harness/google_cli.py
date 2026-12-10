"""Command line front end for the Google tools: `python -m harness.google_cli <command>`.

Every command calls the same functions in harness.google_tools as the MCP server and the local
model, so approvals, the hourly rate limit and the path/secret checks are identical. Output is one
JSON object on stdout: {"ok": true, "result": "..."} or {"ok": false, "error": "..."}.
Exit codes: 0 ok, 1 tool error, 2 usage error. Tokens are never printed.
"""

import argparse
import json
import sys
from pathlib import Path

# Launched by path from any cwd: make `harness` importable and drop harness/ itself from sys.path.
if __package__ in (None, ""):
    _ROOT = str(Path(__file__).resolve().parent.parent)
    _HERE = str(Path(__file__).resolve().parent)
    sys.path[:] = [p for p in sys.path if p and str(Path(p).resolve()) != _HERE]
    sys.path.insert(0, _ROOT)

from harness import google_docs, google_tools  # noqa: E402
from harness.google_auth import GoogleAuthError  # noqa: E402


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # usage errors: JSON on stdout, exit 2
        _emit({"ok": False, "error": f"usage: {message}"})
        raise SystemExit(2)


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def build_parser() -> argparse.ArgumentParser:
    ap = _Parser(prog="python -m harness.google_cli", description="Gmail, Calendar, Docs and Sheets actions (approval required for writes).")
    sub = ap.add_subparsers(dest="command", required=True, parser_class=_Parser)
    for name, help_text in (("send", "send an email (needs approval)"), ("draft", "create a Gmail draft")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--to", required=True, help="comma separated To addresses")
        p.add_argument("--cc", default="", help="comma separated Cc addresses")
        p.add_argument("--bcc", default="", help="comma separated Bcc addresses (hidden from others)")
        p.add_argument("--subject", required=True)
        body = p.add_mutually_exclusive_group(required=True)
        body.add_argument("--body")
        body.add_argument("--body-file", help="read the body from a local text file (same safety checks as attachments)")
        p.add_argument("--attach", action="append", default=[], help="local file or folder; repeatable")
    b = sub.add_parser("block", help="block time as busy (needs approval)")
    b.add_argument("--start", required=True)
    b.add_argument("--end", required=True)
    b.add_argument("--title", default="Busy")
    b.add_argument("--description", default="")
    b.add_argument("--all-day", action="store_true")
    b.add_argument("--recurrence", default="", help="e.g. RRULE:FREQ=WEEKLY;BYDAY=MO")
    f = sub.add_parser("free-busy", help="show busy intervals")
    f.add_argument("--from", dest="time_min", required=True)
    f.add_argument("--to", dest="time_max", required=True)
    c = sub.add_parser("calendar-list", help="list upcoming events")
    c.add_argument("--from", dest="time_min", default="")
    c.add_argument("--to", dest="time_max", default="")
    c.add_argument("--max", type=int, default=10)
    def text_args(p, required=True):
        g = p.add_mutually_exclusive_group(required=required)
        g.add_argument("--text")
        g.add_argument("--text-file", help="read the text from a local file (same safety checks as attachments)")

    d = sub.add_parser("docs-create", help="create a Google Doc (needs approval)")
    d.add_argument("--title", required=True)
    text_args(d, required=False)
    d = sub.add_parser("docs-read", help="read a Google Doc as text")
    d.add_argument("--doc", required=True, help="document id or link")
    d = sub.add_parser("docs-append", help="append text to a Google Doc (needs approval)")
    d.add_argument("--doc", required=True)
    text_args(d)
    d = sub.add_parser("docs-replace", help="replace text in a Google Doc (needs approval)")
    d.add_argument("--doc", required=True)
    d.add_argument("--find", required=True)
    d.add_argument("--replace", required=True)
    d.add_argument("--match-case", action="store_true")
    rows_help = 'JSON rows, e.g. \'[["Item","Qty"],["Pens",3]]\''
    s = sub.add_parser("sheets-create", help="create a Google Sheet (needs approval)")
    s.add_argument("--title", required=True)
    s.add_argument("--rows", default="", help=rows_help)
    s.add_argument("--raw", action="store_true", help="store values exactly as text (no formulas/number parsing)")
    s = sub.add_parser("sheets-read", help="read values from a Google Sheet")
    s.add_argument("--sheet", required=True, help="spreadsheet id or link")
    s.add_argument("--range", default="")
    s = sub.add_parser("sheets-append", help="append rows to a Google Sheet (needs approval)")
    s.add_argument("--sheet", required=True)
    s.add_argument("--range", required=True, help="table range or tab, e.g. Sheet1 or Sheet1!A:C")
    s.add_argument("--rows", required=True, help=rows_help)
    s.add_argument("--raw", action="store_true")
    s = sub.add_parser("sheets-update", help="overwrite cells in a Google Sheet (needs approval)")
    s.add_argument("--sheet", required=True)
    s.add_argument("--range", required=True, help="e.g. Sheet1!B2 or A1:B2")
    s.add_argument("--values", required=True, help=rows_help)
    s.add_argument("--raw", action="store_true")
    return ap


def _json_rows(text: str) -> list:
    if not text:
        return []
    try:
        value = json.loads(text)
    except ValueError:
        raise google_tools.GoogleError("Rows must be JSON, e.g. [[\"Item\", \"Qty\"], [\"Pens\", 3]].") from None
    return value


def _text(args: argparse.Namespace) -> str:
    if getattr(args, "text_file", None):
        return google_tools.read_local_text(args.text_file, "text file")
    return args.text or ""


def run(args: argparse.Namespace) -> str:
    cmd = args.command
    if cmd in ("send", "draft"):
        body = args.body if args.body is not None else google_tools.read_local_text(args.body_file, "body file")
        fn = google_tools.gmail_send if cmd == "send" else google_tools.gmail_draft
        return fn(args.to, args.subject, body, cc=args.cc or None, bcc=args.bcc or None, attachments=args.attach or None)
    if cmd == "block":
        return google_tools.calendar_block_time(args.start, args.end, title=args.title, description=args.description,
                                                all_day=args.all_day, recurrence=args.recurrence)
    if cmd == "free-busy":
        return google_tools.calendar_free_busy(args.time_min, args.time_max)
    if cmd == "docs-create":
        return google_docs.docs_create(args.title, _text(args))
    if cmd == "docs-read":
        return google_docs.docs_read(args.doc)
    if cmd == "docs-append":
        return google_docs.docs_append(args.doc, _text(args))
    if cmd == "docs-replace":
        return google_docs.docs_replace_text(args.doc, args.find, args.replace, args.match_case)
    if cmd == "sheets-create":
        return google_docs.sheets_create(args.title, _json_rows(args.rows), args.raw)
    if cmd == "sheets-read":
        return google_docs.sheets_read(args.sheet, args.range)
    if cmd == "sheets-append":
        return google_docs.sheets_append(args.sheet, args.range, _json_rows(args.rows), args.raw)
    if cmd == "sheets-update":
        return google_docs.sheets_update(args.sheet, args.range, _json_rows(args.values), args.raw)
    return google_tools.calendar_list(args.time_min, args.time_max, args.max)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        _emit({"ok": True, "result": run(args)})
        return 0
    except (google_tools.GoogleError, GoogleAuthError) as exc:
        _emit({"ok": False, "error": str(exc)})
    except Exception as exc:  # noqa: BLE001 - never dump a traceback (it could echo request details)
        _emit({"ok": False, "error": f"Command failed: {type(exc).__name__}"})
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
