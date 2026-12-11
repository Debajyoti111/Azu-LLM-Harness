"""Python-first reading of an email request for the local model's form path.

Everything that can be read with rules is read here: addresses and whether they are To/Cc/Bcc, "myself",
a labelled or quoted subject, the message text ("body: ...", "saying ...", "that ...", "telling her ..."),
and the files to attach. The local model is only asked for what needs language: a subject when none was
given, or a short body written from the user's instructions ("about lunch tomorrow"). When the model's JSON
is unusable twice, plain fallbacks are used instead, so a 7B model never makes the request fail.
"""

from __future__ import annotations

import json
import re

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
_ADDR = EMAIL_RE.pattern
_CC_RUN = re.compile(r"\b(b?cc)\b\s*:?\s*((?:" + _ADDR + r")(?:\s*(?:,|;|\band\b|\s)\s*(?:" + _ADDR + r"))*)", re.I)
_SELF_CC = re.compile(r"\b(b?cc)\s*:?\s*(?:me|myself)\b", re.I)
_SELF_TO = re.compile(
    r"\b(?:send|e-?mail|mail|shoot|write|draft|forward)\s+(?:a\s+\w+\s+)?(?:to\s+)?(?:me|myself)\b|\bto\s+(?:me|myself)\b|"
    r"\bto\s+my\s+(?:own\s+)?(?:e-?mail(?:\s+address)?|address|gmail|inbox|mail)\b|\bmyself\b",
    re.I,
)
_LABEL_END = r"(?=\s*(?:\n|\s)(?:subject|body|message|text|content|cc|bcc|to|attach\w*|attachments?)\s*[:=]|\n\s*\n|$)"
_SUBJECT_LABEL = re.compile(r"\bsubject(?:\s+line)?\s*[:=]\s*(.+?)" + _LABEL_END, re.I | re.S)
_SUBJECT_QUOTED = re.compile(r"\b(?:subject(?:\s+line)?|titled|title)\s*(?:is|as|of|line)?\s*[\"“'](.+?)[\"”']", re.I)
_SUBJECT_INLINE = re.compile(r"\bsubject\s+(?!line\b)([^\n,;:]+?)(?=\s+(?:body|message|saying|that says|cc|bcc|attach\w*)\b|[\n.]|$)", re.I)
_BODY_LABEL = re.compile(r"\b(?:body|message|text|content)\s*[:=]\s*(.+?)" + _LABEL_END, re.I | re.S)
_BODY_QUOTED = re.compile(
    r"\b(?:body|message|text|saying|says|that says|with the (?:message|text)|with message|to say|telling \w+|tell \w+|reading)\s*[:,]?\s*[\"“](.+?)[\"”]",
    re.I | re.S,
)
_BODY_FREE = re.compile(
    r"\b(?:saying|that says|to say|telling (?:him|her|them|\w+)(?: that)?|tell (?:him|her|them|\w+)(?: that)?|"
    r"letting (?:him|her|them|\w+) know(?: that)?|to let (?:him|her|them|\w+) know(?: that)?|"
    r"(?:note|message|mail|email|e-mail|line|text)\s+(?:that\s+says|that|saying)|" + _ADDR + r"\s*(?:,\s*)?(?:that|saying))\s+(.+)",
    re.I | re.S,
)
_REMINDER = re.compile(r"\breminder(?:\s+(?:e-?mail|mail|note|message))?\s+(?:to|about|that)\s+(.+)", re.I | re.S)
_ABOUT = re.compile(r"\b(?:about|regarding|re:|on the topic of)\s+(.+)", re.I | re.S)
_CLAUSE_END = re.compile(
    r"\s+(?:and\s+)?(?:b?cc|bcc)\b.*$|\s+(?:and\s+)?(?:with\s+)?(?:the\s+)?subject\b.*$|\s+(?:and\s+)?attach\w*\b.*$|"
    r"\s+(?:using|with|via|through)\s+(?:the\s+)?(?:local(?:\s+model)?|ollama|qwen)\b.*$|"
    r"\s+(?:and\s+)?(?:send|mail|email)\s+it\b.*$",
    re.I | re.S,
)
_ATTACH_LIST = re.compile(
    r"\battach(?:ing|ments?)?\b\s*:?\s*(.+?)(?=\n|;|\.(?:\s|$)|\s+(?:to|for|and send|then|cc|bcc|subject|body|with)\b|$)", re.I)
_FILE_NAME = re.compile(r"(?<![\w@/\\.\-])(?:[A-Za-z]:\\[^\s,;\"'<>|]+|[\w\-][\w.\-]*\.[A-Za-z0-9]{1,6})(?![\w@])")
_FILLER = re.compile(r"^(?:the|my|our|this|that|file|folder|directory|called|named|a|an)\s+|\s+(?:file|folder|directory)$", re.I)


def _clean(text: str) -> str:
    text = text.strip().strip("\"“”'`").strip()
    return re.sub(r"[\s,;:]+$", "", text).rstrip(".") if len(text) < 80 or text.endswith(",") else text.strip()


def _dedupe(items: list[str]) -> list[str]:
    seen, out = set(), []
    for item in items:
        if item and item.lower() not in seen:
            seen.add(item.lower())
            out.append(item)
    return out


def recipients(task: str, me: str | None = None) -> tuple[list[str], list[str], list[str], bool]:
    """(to, cc, bcc, wants_self). Addresses after cc/bcc go there, the rest are To. 'myself' adds `me` when known."""
    cc: list[str] = []
    bcc: list[str] = []
    marked: set[str] = set()
    for m in _CC_RUN.finditer(task):
        found = EMAIL_RE.findall(m.group(2))
        (bcc if m.group(1).lower() == "bcc" else cc).extend(found)
        marked.update(a.lower() for a in found)
    to = [a for a in EMAIL_RE.findall(task) if a.lower() not in marked]
    wants_self = False
    for m in _SELF_CC.finditer(task):
        wants_self = True
        if me:
            (bcc if m.group(1).lower() == "bcc" else cc).append(me)
    if _SELF_TO.search(_SELF_CC.sub(" ", task)):
        wants_self = True
        if me:
            to.append(me)
    return _dedupe(to), _dedupe(cc), _dedupe(bcc), wants_self


def subject_of(task: str) -> str:
    for rx in (_SUBJECT_LABEL, _SUBJECT_QUOTED, _SUBJECT_INLINE):
        m = rx.search(task)
        if m:
            value = _clean(m.group(1).split("\n")[0])
            if value and not EMAIL_RE.fullmatch(value):
                return value[:200]
    return ""


_BODY_INLINE = re.compile(r"\bbody\s+(?!of\b|is\b)(.+)$", re.I | re.S)
_TRAILING_CC = re.compile(r"[\s,;]*(?:and\s+)?b?cc\s*:?\s*" + _ADDR + r"(?:\s*(?:,|;|\band\b)\s*" + _ADDR + r")*\s*$", re.I)


def body_of(task: str) -> str:
    m = _BODY_LABEL.search(task) or _BODY_INLINE.search(task)
    if m:
        return _TRAILING_CC.sub("", m.group(1).strip()).strip()
    m = _BODY_QUOTED.search(task)
    if m:
        return m.group(1).strip()
    m = _BODY_FREE.search(task)
    if m:
        text = _CLAUSE_END.sub("", m.group(1)).strip()
        text = EMAIL_RE.sub("", text).strip() if EMAIL_RE.fullmatch(text.strip()) else text
        text = re.sub(r"\s+(?:to|for)\s*$", "", text)
        text = text.rstrip(" ,;:")
        if text:
            return text[0].upper() + text[1:] + ("" if text[-1] in ".!?" else ".")
    return ""


def topic_of(task: str) -> str:
    """What the email is about, when the user gave a topic but no text ("about lunch tomorrow", "a reminder to ...")."""
    for rx in (_REMINDER, _ABOUT):
        m = rx.search(task)
        if m:
            text = _CLAUSE_END.sub("", m.group(1)).strip()
            text = re.split(r"\s+(?:to|for)\s+" + _ADDR, text)[0]
            text = EMAIL_RE.sub("", text).strip(" ,.;")
            if text:
                return ("Reminder: " if rx is _REMINDER else "") + text
    return ""


def attachment_names(task: str) -> list[str]:
    """File/folder names or paths the user asked to attach (or simply named), never URLs or addresses."""
    names: list[str] = []
    no_urls = re.sub(r"https?://\S+", " ", task)
    unquoted = re.sub(r"\b(?:body|message|text|saying|says|subject)\s*[:=]?\s*[\"“][^\"”]*[\"”]", " ", no_urls, flags=re.I)
    unquoted = re.sub(r"(?im)^\s*(?:body|message|subject)\s*[:=].*$", " ", unquoted)
    for m in _ATTACH_LIST.finditer(unquoted):
        for part in re.split(r",|\band\b|&", m.group(1)):
            part = _FILLER.sub("", _FILLER.sub("", part.strip().strip("\"“”'`").strip())).strip().strip("\"“”'`")
            if part and not EMAIL_RE.search(part) and len(part) <= 200 and len(part.split()) <= 3:
                names.append(part)
    for m in _FILE_NAME.finditer(no_urls):
        start = m.start()
        if "@" in no_urls[max(0, start - 1):m.end() + 1]:
            continue
        value = m.group(0).rstrip(".")
        if re.fullmatch(r"\d+(?:\.\d+)+", value) or re.fullmatch(r"(?i)[a-z]+\.(?:com|org|net|io|in|co|gov|edu)", value):
            continue
        names.append(value)
    # a bare name already covered by a full path is dropped
    out = _dedupe(names)
    return [n for n in out if not any(o != n and o.lower().endswith(("\\" + n).lower()) for o in out)]


_NAMED_TO = re.compile(
    r"\b(?:e-?mail|mail|send|write|shoot|message|to)\s+(?:an?\s+(?:e-?mail|mail|note)\s+to\s+)?([A-Za-z][a-z]{1,30})\b")
_NOT_NAMES = {"me", "myself", "them", "him", "her", "it", "the", "a", "an", "my", "this", "that", "everyone", "all", "say",
              "subject", "body", "about", "saying", "with", "and", "an", "email", "mail", "send", "use", "using", "local"}


def known_address(task: str, earlier_user_text: list[str]) -> str | None:
    """'email Bob ...' with no address: Bob's address from an earlier USER message (never from an agent's reply),
    used only when exactly one earlier address fits the name."""
    for m in _NAMED_TO.finditer(task):
        name = m.group(1).lower()
        if name in _NOT_NAMES:
            continue
        hits = set()
        for text in earlier_user_text:
            for addr in EMAIL_RE.findall(text):
                local = addr.split("@")[0].lower()
                if local.startswith(name) or re.search(r"\b" + re.escape(name) + r"\b", text, re.I) and len(EMAIL_RE.findall(text)) == 1:
                    hits.add(addr.lower())
        if len(hits) == 1:
            return hits.pop()
    return None


def parse(task: str, me: str | None = None) -> dict:
    to, cc, bcc, wants_self = recipients(task, me)
    return {"to": to, "cc": cc, "bcc": bcc, "self": wants_self, "subject": subject_of(task), "body": body_of(task),
            "topic": topic_of(task), "attachments": attachment_names(task)}


# ---------------------------------------------------------------------------
# The model writes only what needs language (subject / short body), with a plain fallback
# ---------------------------------------------------------------------------

COMPOSE_PROMPT = (
    "You write short, plain emails from a user's instruction. Reply with JSON only: {\"subject\": \"...\", \"body\": \"...\"}. "
    "The body is 1-3 sentences that say only what the user asked to say; no greeting names you were not given, no "
    "signature, no placeholders like [Name]. The subject is 2-6 words.\n"
    "Example instruction: tell bob lunch is moved to 1pm\n"
    "{\"subject\": \"Lunch moved to 1pm\", \"body\": \"Lunch is moved to 1pm.\"}\n"
    "Example instruction: a reminder to buy milk\n"
    "{\"subject\": \"Reminder: buy milk\", \"body\": \"Reminder: buy milk.\"}"
)


def _fallback_subject(text: str) -> str:
    words = re.sub(r"\s+", " ", text).strip().rstrip(".!?").split(" ")
    return " ".join(words[:7])[:80] or "(no subject)"


def compose(task: str, fields: dict, chat=None) -> dict:
    """Fill a missing subject (and a body from a topic). `chat(messages, fmt, num_predict)` is the model call.

    Returns new fields; never raises. With no usable model output: subject = the first words of the body or topic,
    body = the topic as a sentence.
    """
    out = dict(fields)
    topic = fields.get("topic", "")
    need_body = not out.get("body") and bool(topic)
    need_subject = not out.get("subject") and bool(out.get("body") or topic)
    if not (need_body or need_subject):
        return out
    made: dict = {}
    if chat is not None:
        instruction = out.get("body") or topic
        for attempt in range(2):
            system = COMPOSE_PROMPT if not attempt else COMPOSE_PROMPT + "\nReply with exactly one JSON object and nothing else."
            try:
                raw = chat([{"role": "system", "content": system}, {"role": "user", "content": f"Instruction: {instruction}"}],
                           "json", 200)
                data = json.loads(str(raw or ""))
                if isinstance(data, dict) and isinstance(data.get("subject", ""), str) and isinstance(data.get("body", ""), str):
                    made = data
                    break
            except Exception:  # noqa: BLE001 - bad JSON, timeouts: use the fallback below
                continue
    if need_body:
        body = str(made.get("body") or "").strip()
        out["body"] = body if body and "[" not in body else topic[0].upper() + topic[1:] + ("" if topic[-1] in ".!?" else ".")
    if not out.get("subject"):
        subject = str(made.get("subject") or "").strip().strip("\"'")
        out["subject"] = subject[:120] if subject and "[" not in subject and "\n" not in subject else _fallback_subject(topic or out["body"])
    return out
