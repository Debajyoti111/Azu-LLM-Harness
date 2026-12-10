"""Minimal async Telegram Bot API client, Markdown->HTML formatting, and a throttled live message.

Stdlib only (urllib in worker threads), so the harness keeps zero third-party dependencies.
"""

import asyncio
import html
import json
import re
import time
import urllib.error
import urllib.request

TG_TEXT_LIMIT = 4096
CHUNK_SOURCE_LIMIT = 3300  # Markdown chars per message, leaving room for HTML tags and escaping


class TelegramError(RuntimeError):
    def __init__(self, description: str, code: int = 0, retry_after: int | None = None):
        super().__init__(description)
        self.code = code
        self.retry_after = retry_after


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

_FENCE = re.compile(r"```[^\n]*\n?(.*?)(?:```|\Z)", re.S)


def _format_inline(text: str) -> str:
    """Escape prose and convert inline Markdown (code, bold, italics, links, headers, bullets)."""
    placeholders: list[str] = []

    def stash(fragment: str) -> str:
        placeholders.append(fragment)
        return f"\x00{len(placeholders) - 1}\x00"

    text = re.sub(r"`([^`\n]+)`", lambda m: stash(f"<code>{html.escape(m.group(1))}</code>"), text)
    text = re.sub(
        r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)",
        lambda m: stash(f'<a href="{html.escape(m.group(2), quote=True)}">{html.escape(m.group(1))}</a>'),
        text,
    )
    text = html.escape(text, quote=False)
    text = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"<i>\1</i>", text)
    text = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", text)
    text = re.sub(r"(?m)^(\s*)[-*]\s+", r"\1• ", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: placeholders[int(m.group(1))], text)


def md_to_tg_html(text: str) -> str:
    """Convert common Markdown into Telegram-safe HTML."""
    out: list[str] = []
    pos = 0
    for match in _FENCE.finditer(text):
        out.append(_format_inline(text[pos : match.start()]))
        code = match.group(1).rstrip("\n")
        out.append(f"<pre>{html.escape(code, quote=False)}</pre>")
        pos = match.end()
    out.append(_format_inline(text[pos:]))
    return "".join(out)


def chunk_markdown(text: str, limit: int = CHUNK_SOURCE_LIMIT) -> list[str]:
    """Split Markdown into chunks at line boundaries, closing and reopening code fences across splits."""
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    in_fence = False

    def flush() -> None:
        nonlocal current, size
        if current:
            body = "\n".join(current)
            if in_fence:
                body += "\n```"
            chunks.append(body)
        current = ["```"] if in_fence else []
        size = 3 if in_fence else 0

    for line in text.split("\n"):
        while len(line) > limit:
            if size:
                flush()
            current.append(line[:limit])
            size += limit
            flush()
            line = line[limit:]
        if size + len(line) + 1 > limit and size:
            flush()
        current.append(line)
        size += len(line) + 1
        if line.strip().startswith("```"):
            in_fence = not in_fence
    if current and any(part.strip() for part in current if part != "```"):
        chunks.append("\n".join(current))
    return chunks or [""]


def render_chunks(text: str, limit: int = CHUNK_SOURCE_LIMIT) -> list[tuple[str, str]]:
    """Return (markdown, html) pairs whose HTML always fits one Telegram message.

    HTML escaping can grow text a lot (every '<' becomes '&lt;'), so oversize chunks are re-split.
    """
    out: list[tuple[str, str]] = []
    for chunk in chunk_markdown(text, limit):
        rendered = md_to_tg_html(chunk)
        if len(rendered) <= TG_TEXT_LIMIT or limit <= 500:
            out.append((chunk, rendered if len(rendered) <= TG_TEXT_LIMIT else ""))
        else:
            out.extend(render_chunks(chunk, limit // 2))
    return out


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class TelegramClient:
    def __init__(self, token: str, api_base: str = "https://api.telegram.org"):
        self._base = f"{api_base.rstrip('/')}/bot{token}/"

    def _call_blocking(self, method: str, payload: dict, timeout: int) -> dict:
        req = urllib.request.Request(
            self._base + method,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
            except (ValueError, OSError):
                body = {}
            params = body.get("parameters") or {}
            # Never include the URL in the error: it contains the bot token.
            raise TelegramError(str(body.get("description", f"HTTP {exc.code}")), exc.code, params.get("retry_after")) from None

    async def call(self, method: str, payload: dict | None = None, timeout: int = 20, retries: int = 3) -> dict:
        for attempt in range(retries + 1):
            try:
                return await asyncio.to_thread(self._call_blocking, method, payload or {}, timeout)
            except TelegramError as exc:
                if exc.code == 429 and attempt < retries:
                    await asyncio.sleep(min(exc.retry_after or 3, 60))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt < retries:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise
        raise TelegramError("unreachable")

    async def send(self, chat_id: str, text: str, reply_to: int | None = None, silent: bool = False) -> list[int]:
        """Send Markdown text as one or more HTML messages. Returns the message ids."""
        ids: list[int] = []
        for i, (chunk, rendered) in enumerate(render_chunks((text or "(empty response)").strip())):
            payload: dict = {"chat_id": chat_id, "disable_web_page_preview": True, "disable_notification": silent}
            if reply_to and i == 0:
                payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
            try:
                if not rendered:
                    raise TelegramError("too long after formatting", 400)
                res = await self.call("sendMessage", {**payload, "text": rendered, "parse_mode": "HTML"})
            except TelegramError as exc:
                if exc.code != 400:
                    raise
                res = await self.call("sendMessage", {**payload, "text": chunk[:TG_TEXT_LIMIT]})
            ids.append((res.get("result") or {}).get("message_id"))
        return ids

    async def send_buttons(self, chat_id: str, text: str, buttons: list[list[tuple[str, str]]], reply_to: int | None = None) -> int | None:
        """Send one message with inline buttons ((label, callback_data) rows). Returns its message id."""
        keyboard = [[{"text": label, "callback_data": data} for label, data in row] for row in buttons]
        payload: dict = {"chat_id": chat_id, "disable_web_page_preview": True, "reply_markup": {"inline_keyboard": keyboard}}
        if reply_to:
            payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        source = text.strip()[:CHUNK_SOURCE_LIMIT]
        try:
            res = await self.call("sendMessage", {**payload, "text": md_to_tg_html(source), "parse_mode": "HTML"})
        except TelegramError as exc:
            if exc.code != 400:
                raise
            res = await self.call("sendMessage", {**payload, "text": source[:TG_TEXT_LIMIT]})
        return (res.get("result") or {}).get("message_id")

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            await self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:180]}, retries=1)
        except Exception:  # noqa: BLE001 - the tap toast is cosmetic
            pass

    async def edit(self, chat_id: str, message_id: int, text: str) -> None:
        """Edit a message in place. Long text is cut to fit; 'not modified' is ignored."""
        source = text.strip() or "…"
        if len(source) > CHUNK_SOURCE_LIMIT:
            source = "…" + source[-CHUNK_SOURCE_LIMIT:]
        payload = {"chat_id": chat_id, "message_id": message_id, "disable_web_page_preview": True}
        try:
            rendered = md_to_tg_html(source)
            if len(rendered) > TG_TEXT_LIMIT:
                raise TelegramError("too long after formatting", 400)
            await self.call("editMessageText", {**payload, "text": rendered, "parse_mode": "HTML"}, retries=1)
        except TelegramError as exc:
            if "not modified" in str(exc):
                return
            if exc.code != 400:
                raise
            try:
                await self.call("editMessageText", {**payload, "text": source[:TG_TEXT_LIMIT]}, retries=1)
            except TelegramError as exc2:
                if "not modified" not in str(exc2):
                    raise


# ---------------------------------------------------------------------------
# Live progress message
# ---------------------------------------------------------------------------


class LiveMessage:
    """One Telegram message that shows a job's live progress, edited at most every `interval` seconds.

    Telegram allows roughly one edit per second per chat, and edits do not notify the user, so
    the final answer is sent as a separate message by the caller.
    """

    def __init__(self, client: TelegramClient, chat_id: str, header: str, interval: float = 1.5, reply_to: int | None = None):
        self.client = client
        self.chat_id = chat_id
        self.header = header
        self.interval = interval
        self.reply_to = reply_to
        self.message_id: int | None = None
        self.activity: list[str] = []
        self.stream_text = ""
        self.started = time.monotonic()
        self._dirty = True
        self._closed = False
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        ids = await self.client.send(self.chat_id, self.render(), reply_to=self.reply_to, silent=True)
        self.message_id = ids[0] if ids else None
        self._dirty = False
        self._task = asyncio.create_task(self._loop())

    def add_activity(self, line: str) -> None:
        line = line.strip().replace("\n", " ")
        if line and (not self.activity or self.activity[-1] != line):
            self.activity.append(line[:160])
            self._dirty = True

    def add_text(self, delta: str) -> None:
        self.stream_text += delta
        self._dirty = True

    def set_header(self, header: str) -> None:
        self.header = header
        self._dirty = True

    def render(self) -> str:
        elapsed = int(time.monotonic() - self.started)
        lines = [f"{self.header} · {elapsed}s"]
        lines += [f"- {a}" for a in self.activity[-6:]]
        tail = self.stream_text.strip()
        if tail:
            tail = tail[-1200:]
            if tail.count("```") % 2:
                tail += "\n```"
            lines += ["", tail]
        return "\n".join(lines)

    async def _loop(self) -> None:
        last_typing = 0.0
        tick = 0
        while not self._closed:
            await asyncio.sleep(self.interval)
            tick += 1
            try:
                now = time.monotonic()
                if now - last_typing > 4.5:
                    last_typing = now
                    await self.client.call("sendChatAction", {"chat_id": self.chat_id, "action": "typing"}, timeout=5, retries=0)
                # Refresh at least every ~10s so the elapsed counter shows the job is alive.
                if (self._dirty or tick % 7 == 0) and self.message_id and not self._closed:
                    self._dirty = False
                    await self.client.edit(self.chat_id, self.message_id, self.render())
            except Exception:  # noqa: BLE001 - progress display is best effort
                pass

    async def finish(self, summary: str) -> None:
        self._closed = True
        if self._task:
            self._task.cancel()
        if self.message_id:
            try:
                await self.client.edit(self.chat_id, self.message_id, summary)
            except Exception:  # noqa: BLE001
                pass
