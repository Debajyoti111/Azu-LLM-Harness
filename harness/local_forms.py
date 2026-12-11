"""Form-filling path for the local model: simple mail sends/drafts, calendar blocks and free/busy.

A 7B model is unreliable at choosing tools and arguments, so here it only fills a small JSON form.
Everything that matters is decided in Python: the intent (regex), the recipients (must literally appear
in the user's own text), the dates and times (resolved with the configured time zone) and the call
itself. The real google_tools function then asks for approval in Telegram, showing exactly what will
happen. The model never sees tokens or secrets, only the user's text and the recent history.
"""

import json
import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from harness import google_tools
from harness.local_tools import LocalModelError, _ollama_chat

# ---------------------------------------------------------------------------
# Intent detection (Python, never the model)
# ---------------------------------------------------------------------------

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
_VALID_EMAIL = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+$")

_POLITE = r"(?:(?:please|pls|kindly)\s+)?(?:(?:can|could|would|will) you\s+(?:please\s+)?)?"
_QUESTION_START = re.compile(r"^\s*(?:how|what|why|where|which|who|is|are|does|do|did|should)\b", re.I)
_DRAFT = re.compile(r"^\s*" + _POLITE + r"draft\b|\bdraft\b.*\b(?:e-?mail|mail|message|note)\b|\bcreate a draft\b", re.I)
_SEND = re.compile(
    r"^\s*" + _POLITE + r"(?:e-?mail|mail|shoot|drop)\b|\b(?:write|compose|shoot|drop)\s+(?:an?\s+|the\s+|a quick\s+|a short\s+)?"
    r"(?:e-?mail|mail|note|message|line)\b(?=.*(?:@|\bme\b|\bmyself\b|\bmy\s+(?:e-?mail|address|gmail|inbox)))|\bsend (?:an? |the |a quick |a short )?(?:e-?mail|mail|message|note)\b", re.I
)
_SEND_VERB = re.compile(r"^\s*" + _POLITE + r"send\b", re.I)
_MAILISH = re.compile(r"\b(?:e-?mail|mail|message|note)\b", re.I)
_BLOCK = re.compile(
    r"^\s*" + _POLITE + r"(?:block|reserve|hold)\b(?=.*(?:calendar|time|slot|hours?|busy|\d|tomorrow|today|monday|tuesday|wednesday|"
    r"thursday|friday|saturday|sunday))|\b(?:block|reserve) (?:off |out )?(?:my |some |a |the |an )?(?:time|calendar|slot|hours?|"
    r"afternoon|morning|evening|day)\b|\bmark me (?:as )?(?:busy|unavailable)\b|\b(?:put|add) (?:a )?(?:busy|focus) (?:block|time)\b",
    re.I,
)
_FREE_BUSY = re.compile(
    r"\bam i (?:free|busy|available)\b|\bfree\s*/\s*busy\b|\bfreebusy\b|\bwhen (?:am i|can i be|is my calendar) (?:free|busy|available)\b|"
    r"\b(?:check|show|what(?:'s| is)) my (?:availability|free time)\b|\bmy availability\b|\bdo i have (?:any )?(?:free )?time\b",
    re.I,
)
_SEND_IT = re.compile(
    r"^\s*(?:(?:ok(?:ay)?|yes|yep|yeah|sure|please)[\s,.!]*)*(?:go ahead and |go ahead|do it and )?(?:send|do)(?:\s+(?:it|that|this|the (?:e-?mail|mail|draft)))?(?:\s+(?:now|please))?\s*[.!]?\s*$",
    re.I,
)
_SEND_ANYWHERE = re.compile(r"\b(?:send|resend|re-send|forward)\b.{0,40}\b(?:e-?mail|mail|message)\b", re.I)
# The request points at an email from earlier in the chat ("the same email", "send it again"): only Claude can
# rebuild it (it may carry attachments the form cannot see), so this is handed over with that reason.
_ATTACH_SENTENCE = re.compile(r"(?im)^.*\battach\w*\b.*$")
_EARLIER_EMAIL = re.compile(r"\b(?:same|again|previous|earlier|last)\b", re.I)
_FOLLOWUP_FIELD = re.compile(r"\b(?:cc|bcc|subject|body|attach\w*)\b", re.I)
_BARE_ADDRESS = re.compile(
    r"^\s*(?:(?:and\s+)?(?:send\s+(?:it\s+)?)?to\s+|it'?s\s+|address\s*:?\s*)?" + EMAIL_RE.pattern
    + r"(?:\s*(?:,|and)\s*" + EMAIL_RE.pattern + r")*\s*\.?\s*$", re.I)

# Anything here means more than a plain send/draft/block/free-busy: Claude does it.
_FILE_EXT = r"(?:pdf|docx?|xlsx?|pptx?|csv|txt|zip|png|jpe?g|gif|py|md|json|html?)"
FORM_CLAUDE_ONLY = re.compile(
    r"\b(?:attach\w*|upload\w*|folders?|director(?:y|ies)|drive|summar\w+|threads?|then|after that|afterwards|step[- ]by[- ]step|"
    r"reschedul\w*|invit\w+|attendees?|guests?|update (?:the |my |this |that )?(?:event|meeting|invite|calendar)|"
    r"move (?:the |my |this |that )?(?:event|meeting|call|appointment)|cancel\w*|delet\w+|remov\w+|renam\w+|forward\w*|reply|"
    r"recurring|repeat\w*|weekly|daily|monthly|zoom|google meet|video call|"
    r"files?|scripts?|commands?|git|npm|pip install|execute|install|plan|schedule (?:a|an|the)|set up|"
    r"search the web|google (?:it|for))\b|https?://|\b[A-Za-z]:\\|\b[\w-]+\." + _FILE_EXT + r"\b",
    re.I,
)
# Reads the local tool loop can answer, but not long-text jobs.
READ_CLAUDE_ONLY = re.compile(r"\b(?:summar\w+|threads?|then|after that|afterwards|step[- ]by[- ]step|plan)\b", re.I)

# Attachments the user NAMED are resolved by Python (harness.local_forms.resolve_attachments). Choosing, making or
# changing the file first needs judgment, so Claude does it.
ATTACH_JUDGMENT = re.compile(
    r"\b(?:pick|choose|select|any|some|whichever|whatever|suitable|relevant|appropriate|best|right|correct|latest|newest|"
    r"recent|generate|create|write|make|summar\w+|convert|export|compress|edit|update|screenshot)\b",
    re.I,
)
_ATTACH_TOKENS = re.compile(
    r"https?://(?:docs|drive)\.google\.com/\S+|\b[A-Za-z]:\\[^\s,;\"']*|(?<![\w@])[\w.\-]+\.[A-Za-z0-9]{1,6}\b|"
    r"\b(?:attach\w*|files?|folders?|director(?:y|ies)|the|my|and)\b",
    re.I,
)

# A concrete attachment: a file name with an extension, a path, a quoted name, "<name> folder" or a Drive link.
_NAMED_ATTACHMENT = re.compile(
    r"(?<![\w@])[\w.\-]+\.[A-Za-z0-9]{1,6}\b|\b[A-Za-z]:\\|[\"“'`][^\"”'`\n]{1,120}[\"”'`]|\b[\w.\-]+ (?:folder|directory)\b|"
    r"https?://(?:docs|drive)\.google\.com/",
    re.I,
)

def _named_files(task: str) -> list[str]:
    from harness import email_parse

    return email_parse.attachment_names(task)


INTENTS = ("send_email", "draft_email", "block_time", "free_busy", "email_followup",
           "docs_create", "docs_append", "docs_replace", "docs_read", "sheets_create", "sheets_append", "sheets_update", "sheets_read")


def _raw_intent(task: str) -> str | None:
    if _FREE_BUSY.search(task):
        return "free_busy"
    if _QUESTION_START.match(task):
        return None
    if _BLOCK.search(task):
        return "block_time"
    if _DRAFT.search(task):
        return "draft_email"
    if _SEND.search(task) or (_SEND_VERB.search(task) and (EMAIL_RE.search(task) or _MAILISH.search(task))):
        return "send_email"
    if _SEND_ANYWHERE.search(task):  # "using the local model, can you send the same email?"
        return "send_email"
    return None


def classify(task: str, pending: dict | None = None) -> tuple[str | None, str]:
    """(intent, "") for a simple form request, (None, reason) when it looks like one but Claude must do it,
    (None, "") when it is not a form request at all."""
    intent = _raw_intent(task)
    if intent is None and pending and (
        _SEND_IT.match(task) or _FOLLOWUP_FIELD.search(task) or _BARE_ADDRESS.match(task)
        # the answer to "Still needed: the subject / the message text"
        or (pending.get("needed", "").startswith(("the subject", "the message")) and len(task) <= 600
            and not FORM_CLAUDE_ONLY.search(task))
    ):
        intent = "email_followup"
    if intent is None:
        from harness import local_docs  # Google Docs / Sheets forms (their own Claude-only rules: links are fine there)

        return local_docs.classify(task)
    checked = EMAIL_RE.sub(" ", task)
    if intent in ("send_email", "draft_email", "email_followup"):
        # The user's own subject/message text is content to send, not an instruction ("Subject: Weekly update").
        from harness import email_parse

        for value in (email_parse.subject_of(task), email_parse.body_of(task)):
            if value and len(value) >= 2:
                checked = checked.replace(value.rstrip("."), " ")
        checked = re.sub(r"[\"“][^\"”\n]*[\"”]", " ", checked)
    if intent in ("send_email", "draft_email", "email_followup") and (re.search(r"\battach(?!ed)", task, re.I) or _named_files(task)):
        judgment = ATTACH_JUDGMENT.search(checked)
        if judgment:
            return None, f"needs Claude (choosing the attachment: {judgment.group(0).lower()})"
        if not _NAMED_ATTACHMENT.search(task) and not _named_files(task):
            return None, "needs Claude (it doesn't name the file to attach)"
        checked = _ATTACH_TOKENS.sub(" ", checked)
    hit = FORM_CLAUDE_ONLY.search(checked)
    if hit:
        return None, f"needs Claude ({hit.group(0).strip().lower()[:30]})"
    return intent, ""


# ---------------------------------------------------------------------------
# History: previous turns and a pending (incomplete or drafted) email
# ---------------------------------------------------------------------------

NEEDS_SEND = "Email draft so far (not sent yet; I will send it once complete)."
NEEDS_DRAFT = "Email draft so far (not saved yet; I will save it as a draft once complete)."


def history_entries(prompt: str) -> list[tuple[str, str]]:
    """[(user text, assistant text)] from the <conversation_history> block that db.format_prompt_with_context adds."""
    tag = "<conversation_history>"
    start, end = prompt.find(tag), prompt.rfind("</conversation_history>")
    if start == -1 or end == -1 or end < start:
        return []
    block = prompt[start + len(tag):end]
    entries = []
    for part in re.split(r"(?m)^User: ", block)[1:]:
        m = re.match(r"(.*?)\nAssistant \(([^)\n]*)\): (.*)\Z", part, re.S)
        if m:
            reply = m.group(3).strip()
            if not m.group(2).startswith("local/"):
                # Only this code's own (local) replies can carry a pending draft or draft id; tag the others so
                # parse_pending never trusts text another agent (or quoted mail) produced.
                reply = f"[{m.group(2)}] {reply}"
            entries.append((m.group(1).strip(), reply))
    return entries


def _history_text(entries: list[tuple[str, str]]) -> str:
    return "\n".join(f"{u}\n{a}" for u, a in entries)


def parse_pending(entries: list[tuple[str, str]]) -> dict | None:
    """The state left by the previous turn: {'kind': 'needs', mode, to, cc, bcc, subject, body} or {'kind': 'drafted', draft_id}."""
    if not entries:
        return None
    reply = entries[-1][1]
    drafted = re.match(r"Draft saved \(id ([\w\-]+)\)", reply)
    if drafted:
        return {"kind": "drafted", "draft_id": drafted.group(1)}
    if not reply.startswith(("Email draft so far (not sent", "Email draft so far (not saved")):
        return None
    fields = {"kind": "needs", "mode": "send" if reply.startswith("Email draft so far (not sent") else "draft"}
    body_part = reply.split("\nBody: ", 1)
    head = body_part[0]
    body = body_part[1].rsplit("\nStill needed:", 1)[0] if len(body_part) > 1 else ""
    for key, label in (("to", "To"), ("cc", "Cc"), ("bcc", "Bcc")):
        m = re.search(rf"(?m)^{label}: (.*)$", head)
        fields[key] = EMAIL_RE.findall(m.group(1)) if m else []
    m = re.search(r"(?m)^Attachments: (.*)$", head)
    items = [x.strip() for x in m.group(1).split(" | ") if x.strip()] if m else []
    fields["attachments"] = [x for x in items if not x.startswith("drive:")]
    fields["drive"] = [x[6:] for x in items if x.startswith("drive:")]
    m = re.search(r"(?m)^Subject: (.*)$", head)
    fields["subject"] = m.group(1).strip() if m else ""
    fields["body"] = body.strip()
    needed = reply.rsplit("\nStill needed:", 1)
    fields["needed"] = needed[1].strip() if len(needed) > 1 else ""
    return fields


def pending_state_for(session_id: str, db_path: Path | None = None) -> dict | None:
    """Pending email state from the project's last stored turn (used by the router)."""
    from harness import db

    msgs = db.get_messages(session_id, limit=1, db_path=db_path)
    if not msgs or msgs[-1].get("provider") != "local":
        return None
    return parse_pending([(msgs[-1]["prompt"], msgs[-1]["response"])])


# ---------------------------------------------------------------------------
# Time zone and "now" (injectable for tests)
# ---------------------------------------------------------------------------


def _zone():
    try:
        name = google_tools._tz_name()
    except Exception:  # noqa: BLE001 - no network or bad setting: the documented default
        name = google_tools.DEFAULT_TIMEZONE
    return google_tools._zone(name) or timezone(timedelta(hours=5, minutes=30), "Asia/Kolkata"), name


def _now(zone) -> datetime:
    return datetime.now(zone)


# ---------------------------------------------------------------------------
# Natural-language dates and times (Python decides, the model's text is only a hint)
# ---------------------------------------------------------------------------

_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_MONTH_RE = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|"
             r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?")
_NUMWORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "half a": 0.5, "half an": 0.5}

_ISO_DATETIME = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::\d{2})?")
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DURATION = re.compile(
    r"(?<![\d.:])(for\s+|lasting\s+)?(\d+(?:\.\d+)?|half an?|an?|one|two|three|four|five|six|seven|eight)[\s-]*"
    r"(hours?|hrs?|minutes?|mins?)\b",
    re.I,
)
_T = r"(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?"
_RANGE = re.compile(
    rf"(?<![\d:.\-/])(from\s+|between\s+)?{_T}\s*(?:-|–|—|to|until|till|and)\s*{_T}(?![\d:.]|\s*(?:st|nd|rd|th)\b)", re.I
)
_SINGLE = re.compile(r"(?<![\d:.\-/])(?:at\s+|@\s*|by\s+|from\s+)?(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)(?![a-z])|(?<![\d:.\-/])(\d{1,2}):(\d{2})(?![\d:])", re.I)
_NOON = re.compile(r"\b(noon|midday|midnight)\b", re.I)


def _hm(hour: str | int, minute: str | int | None, meridiem: str | None) -> tuple[int, int] | None:
    h, m = int(hour), int(minute or 0)
    if m > 59:
        return None
    if meridiem:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if meridiem.lower().startswith("p") else 0)
    elif h > 23:
        return None
    return h, m


def _find_duration(text: str) -> tuple[timedelta | None, str]:
    for m in _DURATION.finditer(text):
        amount_text = m.group(2).lower()
        amount_text = re.sub(r"\s+", " ", amount_text)
        if amount_text in ("a", "an") and not m.group(1):
            continue  # "a min" with no "for": too loose
        amount = float(amount_text) if re.fullmatch(r"\d+(?:\.\d+)?", amount_text) else _NUMWORDS.get(amount_text)
        if not amount:
            continue
        unit = m.group(3).lower()
        delta = timedelta(hours=amount) if unit.startswith("h") else timedelta(minutes=amount)
        if not timedelta(minutes=5) <= delta <= timedelta(hours=24):
            continue
        return delta, text[:m.start()] + " " + text[m.end():]
    return None, text


def _find_clock(text: str) -> tuple[tuple[int, int] | None, tuple[int, int] | None, bool]:
    """(start (h, m), end (h, m) or None, ambiguous). ambiguous=True when a time-looking token could not be trusted."""
    for m in _RANGE.finditer(text):
        prefix, h1, m1, mer1, h2, m2, mer2 = m.groups()
        colon = bool(m1 or m2)
        if not (mer1 or mer2 or colon or prefix):
            continue
        if not (mer1 or mer2 or colon):  # bare "from 9 to 11": only trust clearly daytime 24h hours
            if not (8 <= int(h1) <= 23 and 8 <= int(h2) <= 23):
                return None, None, True
        end = _hm(h2, m2, mer2)
        start = _hm(h1, m1, mer1 or mer2) if not mer1 and mer2 else _hm(h1, m1, mer1)
        if mer1 and not mer2 and not m2 and start is not None:  # "9am to 5": the end inherits am, else pm
            end = _hm(h2, m2, mer1)
            if end is not None and end <= start:
                end = _hm(h2, m2, "pm")
        if start is None or end is None:
            return None, None, True
        if not mer1 and mer2 and start >= end and mer2.lower().startswith("p") and int(h1) < 12:
            start = _hm(h1, m1, "am")  # "11 to 1pm" is 11am-1pm
        return start, end, False
    words = _NOON.search(text)
    if words:
        return ((0, 0) if words.group(1).lower() == "midnight" else (12, 0)), None, False
    for m in _SINGLE.finditer(text):
        if m.group(1):
            t = _hm(m.group(1), m.group(2), m.group(3))
        else:
            t = _hm(m.group(4), m.group(5), None)
        return (t, None, t is None) if t else (None, None, True)
    if re.search(r"\bat\s+\d{1,2}\b", text, re.I):
        return None, None, True  # "at 3": am or pm?
    return None, None, False


def _find_date(text: str, today: date) -> tuple[date | None, str]:
    low = text
    m = _ISO_DATE.search(low)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))), low[:m.start()] + " " + low[m.end():]
        except ValueError:
            return None, low
    for pattern, offset in ((r"\bday after tomorrow\b", 2), (r"\btomorrow\b", 1), (r"\b(?:today|tonight|this (?:morning|afternoon|evening))\b", 0)):
        m = re.search(pattern, low, re.I)
        if m:
            return today + timedelta(days=offset), low[:m.start()] + " " + low[m.end():]
    m = re.search(r"\b(?:(?:on|this|next|coming)\s+)*(" + "|".join(_WEEKDAYS) + r")\b", low, re.I)
    if m:
        delta = (_WEEKDAYS.index(m.group(1).lower()) - today.weekday()) % 7 or 7  # strictly in the future
        return today + timedelta(days=delta), low[:m.start()] + " " + low[m.end():]
    for pattern, day_group, month_group in (
        (rf"\b(?:on\s+)?(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH_RE}(?:\s+(\d{{4}}))?", 1, 2),
        (rf"\b(?:on\s+)?{_MONTH_RE}\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?", 2, 1),
    ):
        m = re.search(pattern, low, re.I)
        if m:
            month = _MONTHS.index(m.group(month_group).lower()[:3]) + 1
            year = int(m.group(3)) if m.group(3) else today.year
            try:
                d = date(year, month, int(m.group(day_group)))
            except ValueError:
                return None, low
            if not m.group(3) and d < today:
                d = d.replace(year=year + 1)
            return d, low[:m.start()] + " " + low[m.end():]
    return None, low


def resolve_block(text: str, now: datetime) -> tuple[datetime, datetime, bool] | None:
    """(start, end, all_day) for a calendar block, or None when the time cannot be determined with certainty."""
    zone = now.tzinfo
    isos = _ISO_DATETIME.findall(text)
    if len(isos) >= 2:
        start = datetime.fromisoformat(f"{isos[0][0]}T{isos[0][1]}").replace(tzinfo=zone)
        end = datetime.fromisoformat(f"{isos[1][0]}T{isos[1][1]}").replace(tzinfo=zone)
        return (start, end, False) if end > start else None
    if len(isos) == 1:  # one explicit date-time: its date and clock time, other words may still add a duration
        day, rest = date.fromisoformat(isos[0][0]), _ISO_DATETIME.sub(" ", text) + f" {isos[0][1]} "
    else:
        day, rest = _find_date(text, now.date())
    if re.search(r"\b(?:all[- ]day|whole day|full day)\b", text, re.I):
        base = day or now.date()
        return datetime.combine(base, time(0), zone), datetime.combine(base + timedelta(days=1), time(0), zone), True
    duration, rest = _find_duration(rest)
    clock_start, clock_end, ambiguous = _find_clock(rest)
    if ambiguous or clock_start is None:
        return None
    base = day or now.date()
    start = datetime.combine(base, time(*clock_start), zone)
    if clock_end is not None:
        end = datetime.combine(base, time(*clock_end), zone)
        if end <= start:
            end += timedelta(days=1)
    elif duration is not None:
        end = start + duration
    else:
        return None
    if start <= now:
        return None  # that time is already past: ask for a future one
    return start, end, False


def resolve_window(text: str, now: datetime) -> tuple[datetime, datetime] | None:
    """The (from, to) window for a free/busy question."""
    zone = now.tzinfo
    if re.search(r"\bnext week\b", text, re.I):
        monday = now.date() + timedelta(days=7 - now.weekday())
        return datetime.combine(monday, time(0), zone), datetime.combine(monday + timedelta(days=7), time(0), zone)
    if re.search(r"\bthis week\b", text, re.I):
        return now, datetime.combine(now.date() + timedelta(days=7 - now.weekday()), time(0), zone)
    isos = _ISO_DATETIME.findall(text)
    if len(isos) >= 2:
        a = datetime.fromisoformat(f"{isos[0][0]}T{isos[0][1]}").replace(tzinfo=zone)
        b = datetime.fromisoformat(f"{isos[1][0]}T{isos[1][1]}").replace(tzinfo=zone)
        return (a, b) if b > a else None
    day, rest = _find_date(text, now.date())
    base = day or now.date()
    duration, rest = _find_duration(rest)
    clock_start, clock_end, ambiguous = _find_clock(rest)
    if ambiguous:
        return None
    if clock_start is not None:
        start = datetime.combine(base, time(*clock_start), zone)
        end = datetime.combine(base, time(*clock_end), zone) if clock_end else start + (duration or timedelta(hours=1))
        return (start, end) if end > start else None
    parts = {"morning": (6, 12), "afternoon": (12, 18), "evening": (17, 22), "tonight": (18, 23)}
    for word, (h1, h2) in parts.items():
        if re.search(rf"\b{word}\b", text, re.I):
            return datetime.combine(base, time(h1), zone), datetime.combine(base, time(h2), zone)
    start = now if base == now.date() else datetime.combine(base, time(0), zone)
    return start, datetime.combine(base + timedelta(days=1), time(0), zone)


# ---------------------------------------------------------------------------
# One JSON-mode model call to extract fields (a hint for Python, never trusted blindly)
# ---------------------------------------------------------------------------

EMAIL_PROMPT = (
    "Extract the email fields from the user's CURRENT request. Reply ONLY with JSON: "
    '{"to": [], "cc": [], "bcc": [], "subject": "", "body": "", "attachments": []}. Rules: copy email addresses exactly as the user wrote them; '
    "never invent addresses; use \"\" or [] for anything the user did not give; the subject must come from the user "
    "(else \"\"); the body is the message text in the user's own words, lightly tidied, no placeholders, no signature, "
    "nothing invented. attachments lists the file or folder names/paths the user asked to attach, copied exactly "
    "(e.g. \"README.md\", \"docs\"), else []. The previous turn is context only, for follow-ups."
)
BLOCK_PROMPT = (
    "Extract a calendar block from the user's CURRENT request. Reply ONLY with JSON: "
    '{"title": "", "start_text": "", "end_text": "", "duration_text": "", "all_day": false, "description": ""}. '
    "Copy the user's own words for the times (e.g. \"tomorrow 3pm\", \"for 1 hour\"); never invent a time. "
    'title is a short label the user gave, else "".'
)
FREE_BUSY_PROMPT = (
    "Extract the time range of a free/busy question from the user's CURRENT request. Reply ONLY with JSON: "
    '{"from_text": "", "to_text": ""}. Copy the user\'s own words (e.g. "tomorrow 2pm"); never invent a time.'
)


class FormError(ValueError):
    """The model's JSON was unusable."""


def _context(entries: list[tuple[str, str]]) -> str:
    if not entries:
        return ""
    user, reply = entries[-1]
    return f"Previous turn:\nUser: {user[:600]}\nAssistant: {reply[:900]}\n\n"


def _model_json(system: str, task: str, entries: list[tuple[str, str]], keys: tuple[str, ...], num_predict: int, validate=None) -> dict:
    """Ask for JSON; a wrong shape or invalid JSON is retried once. A second failure raises LocalModelError,
    so the engine hands the request to Claude (nothing has been sent at that point)."""
    last = ""
    for attempt in range(2):
        user = f"{_context(entries)}Current request: {task}"
        if attempt:
            user += f"\n\n(Your last reply was invalid: {last}. Reply with JSON using the keys {', '.join(keys)}.)"
        content = str(_ollama_chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                                   fmt="json", num_predict=num_predict).get("content", ""))
        try:
            data = json.loads(content)
            if not isinstance(data, dict) or not any(k in data for k in keys):
                raise FormError("missing the expected keys")
            return validate(data) if validate else data
        except (json.JSONDecodeError, FormError) as exc:
            last = str(exc)[:80]
    raise LocalModelError(f"local model returned invalid form JSON twice ({last})")


def _str_list(value: object) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, str):
        return [p for p in re.split(r"[,;\s]+", value) if p]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return [v.strip() for v in value if v.strip()]
    raise FormError("a recipient field is not a list of strings")


def _str(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise FormError("a text field is not a string")
    return value.strip()


def extract_email(task: str, entries: list[tuple[str, str]]) -> dict:
    """Validated model output: {to, cc, bcc, subject, body}."""

    def validate(data: dict) -> dict:
        names = data.get("attachments")
        if isinstance(names, str):
            names = [n for n in re.split(r"[,;]", names) if n.strip()]
        if names not in (None, []) and not (isinstance(names, list) and all(isinstance(n, str) for n in names)):
            raise FormError("attachments is not a list of names")
        return {"to": _str_list(data.get("to")), "cc": _str_list(data.get("cc")), "bcc": _str_list(data.get("bcc")),
                "subject": _str(data.get("subject")), "body": _str(data.get("body")),
                "attachments": [n.strip().strip("\"'`") for n in names or [] if n.strip()]}

    return _model_json(EMAIL_PROMPT, task, entries, ("to", "cc", "bcc", "subject", "body", "attachments"), 500, validate)


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

_CC_RUN = re.compile(r"\b(b?cc)\b:?\s*((?:" + EMAIL_RE.pattern + r")(?:\s*(?:,|;|\band\b|\s)\s*" + EMAIL_RE.pattern + r")*)", re.I)


def _dedupe(items: list[str]) -> list[str]:
    seen, out = set(), []
    for item in items:
        if item.lower() not in seen:
            seen.add(item.lower())
            out.append(item)
    return out


def _request_recipients(task: str) -> tuple[list[str], list[str], list[str]]:
    """(to, cc, bcc) for the addresses written in the current request: addresses after cc/bcc, the rest are 'to'."""
    cc: list[str] = []
    bcc: list[str] = []
    marked: set[str] = set()
    for m in _CC_RUN.finditer(task):
        found = EMAIL_RE.findall(m.group(2))
        (bcc if m.group(1).lower() == "bcc" else cc).extend(found)
        marked.update(a.lower() for a in found)
    to = [a for a in EMAIL_RE.findall(task) if a.lower() not in marked]
    return _dedupe(to), _dedupe(cc), _dedupe(bcc)


def _fields_block(f: dict, header: str, needed: str) -> str:
    files = " | ".join(f.get("attachments", []) + [f"drive:{d}" for d in f.get("drive", [])])
    return (f"{header}\nTo: {', '.join(f['to'])}\nCc: {', '.join(f['cc'])}\nBcc: {', '.join(f['bcc'])}\n"
            f"Attachments: {files}\nSubject: {f['subject']}\nBody: {f['body']}\nStill needed: {needed}")


def _addr_summary(f: dict) -> str:
    extra = "".join(f"; {label} {', '.join(f[key])}" for label, key in (("cc", "cc"), ("bcc", "bcc")) if f[key])
    return f"{', '.join(f['to'])}{extra}"


class AttachmentQuestion(Exception):
    """A short question or refusal about an attachment name (nothing was sent)."""


_SEARCH_LIMIT = 5000  # directory entries examined per name, so a huge tree cannot stall the bot


def _find_by_name(name: str, base: Path, max_depth: int) -> list[Path]:
    """Files/folders under base whose name equals `name` (case-insensitive), skipping junk and secret folders."""
    want, found, seen = name.lower(), [], 0
    stack = [(base, 0)]
    while stack and seen < _SEARCH_LIMIT and len(found) < 10:
        folder, depth = stack.pop()
        try:
            children = sorted(folder.iterdir(), key=lambda c: c.name.lower())
        except OSError:
            continue
        for child in children:
            seen += 1
            low = child.name.lower()
            if low in google_tools.JUNK_DIRS or low in google_tools.SECRET_DIRS or google_tools._is_link(child):
                continue
            if low == want:
                found.append(child)
            if child.is_dir() and depth < max_depth:
                stack.append((child, depth + 1))
    return found


def resolve_attachments(names: list[str], project_dir: Path | None) -> list[str]:
    """Absolute paths for the names the user gave. Raises AttachmentQuestion when one is missing, ambiguous or secret.

    Order: an absolute path as written; NAME relative to the project folder, then to the projects root; then a
    search by exact name in the project folder (4 levels) and the projects root (2 levels). Several hits are
    never guessed between. Secret files are refused here; the Gmail tool checks every path again (and asks in
    the same Allow prompt for anything outside the projects root).
    """
    from harness import config

    root = Path(config.PROJECTS_ROOT)
    base = Path(project_dir) if project_dir else root
    where = base.name or str(base)
    out: list[str] = []
    for raw in names:
        name = raw.strip().strip("\"'`").rstrip(".,;")
        if not name:
            continue
        given = Path(name)
        if given.is_absolute():
            hits = [given] if given.exists() else []
        else:
            hits = [c for c in (base / given, root / given) if c.exists()][:1]
            if not hits and len(given.parts) == 1:
                hits = _find_by_name(name, base, 4)
                if not hits and base != root:
                    hits = [h for h in _find_by_name(name, root, 2) if h not in hits]
        if not hits:
            raise AttachmentQuestion(f"I couldn't find {name} in {where}. Give its full path, e.g. E:\\folder\\{name}.")
        if len(hits) > 1:
            listed = "\n".join(f"- {h}" for h in hits[:6])
            raise AttachmentQuestion(f"Several files match {name}. Which one should I attach? Reply with its full path:\n{listed}")
        path = hits[0].resolve()
        why = google_tools._secret_reason(path)
        if why:
            raise AttachmentQuestion(f"I won't attach {path.name}: {why}.")
        if str(path) not in out:
            out.append(str(path))
    return out


def _drive_ids(task: str) -> list[str]:
    ids = re.findall(r"https?://(?:drive|docs)\.google\.com/(?:file|document|spreadsheets|presentation)/(?:u/\d+/)?d/([A-Za-z0-9_\-]{10,200})", task)
    ids += re.findall(r"https?://drive\.google\.com/open\?id=([A-Za-z0-9_\-]{10,200})", task)
    return list(dict.fromkeys(ids))


def _attachment_names(model_names: list[str], task: str) -> list[str]:
    """Names the model picked out, kept only when the user actually wrote them."""
    low = task.lower()
    return [n for n in model_names if n.lower() in low and not n.lower().startswith(("http://", "https://"))]


def _chat_json(messages: list[dict], fmt: str, num_predict: int) -> str:
    return str(_ollama_chat(messages, fmt=fmt, num_predict=num_predict).get("content", ""))


_LABELS = re.compile(r"\b(?:subject|body|message|text|content)\s*[:=]", re.I)


def read_email(task: str, entries: list[tuple[str, str]], pending: dict | None = None) -> dict:
    """Python-first fields for an email request. The model only writes a missing subject/body (compose), and is asked
    for the whole form only when the rules found no text at all; any model failure falls back, never raises."""
    from harness import email_parse

    me = google_tools.account_email() if email_parse._SELF_TO.search(task) or email_parse._SELF_CC.search(task) else None
    parsed = email_parse.parse(task, me)
    fields = {"to": parsed["to"], "cc": parsed["cc"], "bcc": parsed["bcc"], "subject": parsed["subject"],
              "body": parsed["body"], "attachments": parsed["attachments"], "topic": parsed["topic"],
              "self_unknown": parsed["self"] and not me, "me": me}
    if not fields["to"] and not pending:
        found = email_parse.known_address(task, [u for u, _ in entries])
        if found:
            fields["to"] = [found]
    # A reply to "Still needed: the subject / the message text" is that field, even without "subject:" / "body:".
    needed = (pending or {}).get("needed", "")
    if pending and pending.get("kind") == "needs" and not _LABELS.search(task) and not EMAIL_RE.search(task) \
            and not _SEND_IT.match(task) and not re.search(r"\b(?:also|attach\w*|cc|bcc)\b", task, re.I):
        if needed.startswith("the subject"):
            fields["subject"] = task.strip()[:200]
        elif needed.startswith("the message"):
            fields["body"] = task.strip()
    if not (fields["subject"] or fields["body"] or fields["topic"]) and not pending:
        try:  # no rule matched any text: let the model pick it out once (never the recipients)
            model = extract_email(task, entries)
            fields["subject"], fields["body"] = model["subject"], model["body"]
        except Exception:  # noqa: BLE001 - model down or garbled: ask for the missing text instead
            pass
    if fields["body"] or fields["topic"]:
        fields.update(email_parse.compose(task, fields, chat=_chat_json))
    return fields


def _email_flow(task: str, entries: list[tuple[str, str]], intent: str, emit: Callable[[str], None], stop,
                project_dir: Path | None = None) -> str:
    pending = parse_pending(entries)
    verb = "draft" if intent == "draft_email" else "send"
    prior = {"to": [], "cc": [], "bcc": [], "subject": "", "body": "", "attachments": [], "drive": []}

    if intent == "email_followup":
        if pending is None:
            return "There's no email in progress here. Tell me who to send it to and what it should say."
        if pending["kind"] == "drafted":
            if _SEND_IT.match(task):
                return _call_send_draft(pending["draft_id"], emit, stop)
            return "That draft is already saved, so I can't change it here. Tell me the full email to send, or edit it in Gmail."
        verb = pending["mode"]
        prior = {k: pending.get(k, [] if k in ("attachments", "drive") else "") for k in prior}
        if _SEND_IT.match(task):
            fields = dict(prior)
            model = {"to": [], "cc": [], "bcc": [], "subject": "", "body": "", "attachments": []}
        else:
            model = read_email(task, entries, pending)
    else:
        source = task
        if _EARLIER_EMAIL.search(task) and not EMAIL_RE.search(task):
            # "send the same email again": the latest earlier email request the USER typed here (never an agent's text)
            earlier = next((u for u, _ in reversed(entries) if EMAIL_RE.search(u) and _raw_intent(u) in ("send_email", "draft_email")), None)
            if earlier is None:
                return "I can't find an earlier email you typed in this project. Tell me who to send it to and what it should say."
            judgment = re.search(r"attach", earlier, re.I) and ATTACH_JUDGMENT.search(earlier)
            if judgment:
                fields = read_email(_ATTACH_SENTENCE.sub(" ", earlier), entries)
                fields["attachments"] = []
                return _fields_block({**fields, "drive": []}, NEEDS_SEND if verb == "send" else NEEDS_DRAFT,
                                     "which file to attach (give its name, e.g. README.md), or say \"send it\" without one")
            source = earlier
        model = read_email(source, entries)
        task = source
    if model.get("self_unknown"):
        return "I couldn't look up your Gmail address to send it to yourself. Please type the address."

    # Addresses may come only from what the USER wrote (this message or earlier user turns) or from the
    # pending draft block this code wrote itself. Assistant replies can quote untrusted mail, so an address
    # that only appears there (e.g. inside an email the agent read) is never used.
    user_text = task + "\n" + "\n".join(u for u, _ in entries)
    allowed = {a.lower() for a in EMAIL_RE.findall(user_text)}
    allowed |= {a.lower() for key in ("to", "cc", "bcc") for a in prior[key]}
    if model.get("me"):
        allowed.add(model["me"].lower())  # "myself": the signed-in address counts as typed by the user
    new_to, new_cc, new_bcc = model["to"], model["cc"], model["bcc"]  # Python-parsed from the user's text
    if intent == "email_followup" and not _SEND_IT.match(task):
        also = re.search(r"\b(?:also|add|and)\b", task, re.I)
        to = _dedupe(prior["to"] + new_to) if also or not new_to else new_to
        fields = {"to": to, "cc": _dedupe(prior["cc"] + new_cc), "bcc": _dedupe(prior["bcc"] + new_bcc),
                  "subject": model["subject"] or prior["subject"], "body": model["body"] or prior["body"],
                  "attachments": list(prior["attachments"]), "drive": list(prior["drive"])}
    elif intent != "email_followup":
        fields = {"to": new_to, "cc": new_cc, "bcc": new_bcc, "subject": model["subject"], "body": model["body"],
                  "attachments": [], "drive": []}

    if not _SEND_IT.match(task):
        names = list(model.get("attachments", []))
        if re.search(r"\battach(?!ed)", task, re.I) and not names and not _drive_ids(task):
            return "Which file should I attach? Give its name or full path, e.g. attach README.md."
        try:
            fields["attachments"] = _dedupe(fields["attachments"] + resolve_attachments(names, project_dir))
        except AttachmentQuestion as exc:
            return str(exc)
        fields["drive"] = _dedupe(fields["drive"] + _drive_ids(task))

    for key in ("to", "cc", "bcc"):
        for addr in fields[key]:
            if not _VALID_EMAIL.match(addr):
                return f"\"{addr[:60]}\" is not a valid email address. Which address should I use?"
            if addr.lower() not in allowed:
                return (f"I won't use {addr}: it isn't in your message or this chat, and I don't guess addresses. "
                        "Please give the email address.")

    needed = ("the recipient's email address" if not fields["to"] else
              "the subject (reply with: subject: ...)" if not fields["subject"] else
              "the message text (reply with: body: ...)" if not fields["body"] else "")
    if needed:
        header = NEEDS_DRAFT if verb == "draft" else NEEDS_SEND
        return _fields_block(fields, header, needed)

    if stop is not None and stop.is_set():
        raise RuntimeError("job was cancelled")
    args = {"to": ", ".join(fields["to"]), "subject": fields["subject"], "body": fields["body"],
            "cc": fields["cc"] or None, "bcc": fields["bcc"] or None,
            "attachments": fields["attachments"] or None, "drive_attachments": fields["drive"] or None}
    name = "gmail_draft" if verb == "draft" else "gmail_send"
    emit(name)
    try:
        result = getattr(google_tools, name)(**args)
    except google_tools.GoogleError as exc:
        return _failure("Draft not saved" if verb == "draft" else "Email not sent", exc)
    if verb == "draft":
        draft_id = re.search(r"\(id ([\w\-]+)\)", str(result))
        head = f"Draft saved (id {draft_id.group(1)})" if draft_id else "Draft saved"
        return f"{head} for {_addr_summary(fields)}, subject \"{fields['subject']}\"{_files_note(fields)}. Not sent; say 'send it' to send it." if draft_id \
            else f"{head} for {_addr_summary(fields)}, subject \"{fields['subject']}\"{_files_note(fields)}. It was not sent."
    return f"Sent to {_addr_summary(fields)}, subject \"{fields['subject']}\"{_files_note(fields)}."


def _files_note(fields: dict) -> str:
    names = [Path(p).name for p in fields.get("attachments", [])] + [f"Drive file {d}" for d in fields.get("drive", [])]
    return f", with {', '.join(names)}" if names else ""


def _failure(what: str, exc: Exception) -> str:
    message = str(exc)
    if "denied" in message.lower():
        return f"Denied: {what.lower()} (you declined or did not answer in time)."
    return f"{what}: {message[:200]}"


def _call_send_draft(draft_id: str, emit: Callable[[str], None], stop) -> str:
    if stop is not None and stop.is_set():
        raise RuntimeError("job was cancelled")
    emit("gmail_send_draft")
    try:
        google_tools.gmail_send_draft(draft_id)
    except google_tools.GoogleError as exc:
        return _failure("Draft not sent", exc)
    return "Draft sent."


# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------


def _fmt_range(start: datetime, end: datetime) -> str:
    if start.date() == end.date():
        return f"{start:%a %Y-%m-%d %H:%M}-{end:%H:%M}"
    return f"{start:%a %Y-%m-%d %H:%M} to {end:%a %Y-%m-%d %H:%M}"


_BLOCK_TITLE = re.compile(
    r"[\"“]([^\"”\n]{1,80})[\"”]|\b(?:called|titled|named|labelled|labeled|as)\s+([A-Za-z][\w '&-]{1,60}?)\s*(?=$|[.,;]|\s+(?:on|at|from|tomorrow|today|for\s+\d))|"
    r"\bfor\s+(?!\d|an?\s+hour|half|the\s+(?:whole|entire)\s+day|the\s+day|all\s+day|\w+\s+(?:hours?|minutes?|mins?)\b)([A-Za-z][\w '&-]{1,60}?)\s*(?=$|[.,;]|\s+(?:on|at|from|tomorrow|today|this|next)\b)",
    re.I)


def _block_title(task: str) -> str:
    m = _BLOCK_TITLE.search(re.sub(r"\b(?:on|in|to)\s+my\s+calendar\b", " ", task, flags=re.I))
    if not m:
        return ""
    title = next(g for g in m.groups() if g).strip()
    return "" if title.lower() in ("me", "it", "this", "that", "my calendar", "calendar") else title[:1].upper() + title[1:]


def _block_flow(task: str, entries: list[tuple[str, str]], emit: Callable[[str], None], stop) -> str:
    zone, tzname = _zone()
    now = _now(zone)
    resolved = resolve_block(task, now)
    title_py = _block_title(task)
    hints: dict = {}
    if resolved is None or not title_py:  # the model only helps with what the rules could not read; never required
        try:
            hints = _model_json(BLOCK_PROMPT, task, entries, ("title", "start_text", "end_text", "duration_text", "all_day", "description"), 250)
        except Exception:  # noqa: BLE001 - the rules above decide; the model is optional
            hints = {}
    if resolved is None and re.search(r"\d|noon|midnight|midday|all[- ]day", task, re.I):
        # The model's words are only a hint, parsed by the same Python rules, and only when the user gave some time words.
        try:
            hint_text = " ".join(_str(hints.get(k)) for k in ("start_text", "end_text", "duration_text"))
        except FormError:
            hint_text = ""
        resolved = resolve_block(hint_text, now) if hint_text.strip() else None
    if resolved is None:
        return ("I need a clear time to block, e.g. \"block tomorrow 3-4pm for focus\" or \"block Monday 2pm for 2 hours\". "
                "Please say it in one message.")
    start, end, all_day = resolved
    try:
        title = title_py or _str(hints.get("title")) or "Busy"
        description = _str(hints.get("description"))
    except FormError:
        title, description = "Busy", ""
    title = re.sub(r"[\r\n\x00]+", " ", title)[:200]
    if all_day:
        args = {"start": start.date().isoformat(), "end": end.date().isoformat(), "title": title, "description": description, "all_day": True}
        when = f"{start:%a %Y-%m-%d} (all day)"
    else:
        args = {"start": start.isoformat(), "end": end.isoformat(), "title": title, "description": description, "all_day": False}
        when = f"{_fmt_range(start, end)} {tzname}"
    if stop is not None and stop.is_set():
        raise RuntimeError("job was cancelled")
    emit("calendar_block_time")
    try:
        google_tools.calendar_block_time(**args)
    except google_tools.GoogleError as exc:
        return _failure("Time not blocked", exc)
    return f"Blocked {when} as \"{title}\"."


def _free_busy_flow(task: str, entries: list[tuple[str, str]], emit: Callable[[str], None], stop) -> str:
    zone, _tzname = _zone()
    now = _now(zone)
    window = resolve_window(task, now)
    if window is None:
        try:
            hints = _model_json(FREE_BUSY_PROMPT, task, entries, ("from_text", "to_text"), 150)
        except Exception:  # noqa: BLE001
            hints = {}
        try:
            text = " ".join(_str(hints.get(k)) for k in ("from_text", "to_text"))
        except FormError:
            text = ""
        window = resolve_window(text, now) if text.strip() and re.search(r"\d|noon|midnight|week|today|tomorrow", text, re.I) else None
    if window is None:
        return "Which day or time should I check? For example: am I free tomorrow afternoon, or at 3pm on Friday."
    if stop is not None and stop.is_set():
        raise RuntimeError("job was cancelled")
    emit("calendar_free_busy")
    try:
        result = google_tools.calendar_free_busy(window[0].isoformat(), window[1].isoformat())
    except google_tools.GoogleError as exc:
        return _failure("Could not check the calendar", exc)
    return str(result)[:1500]


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run_form(prompt: str, task: str, intent: str, emit: Callable[[str], None], stop=None, project_dir: Path | None = None) -> str:
    """Run one form intent and return the short final reply. emit(tool_name) is called right before a Google call.

    Raises LocalModelError when the model's JSON is unusable twice, so the engine hands the task to Claude
    (nothing has been sent at that point).
    """
    entries = history_entries(prompt)
    if intent in ("send_email", "draft_email", "email_followup"):
        return _email_flow(task, entries, intent, emit, stop, project_dir)
    if intent == "block_time":
        return _block_flow(task, entries, emit, stop)
    if intent == "free_busy":
        return _free_busy_flow(task, entries, emit, stop)
    from harness import local_docs

    if intent in local_docs.DOC_INTENTS:
        return local_docs.run(task, entries, intent, emit, stop, project_dir)
    raise LocalModelError(f"unknown form intent {intent}")
