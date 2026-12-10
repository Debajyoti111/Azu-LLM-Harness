"""Streaming agent workers. Each worker is an async generator of Event objects.

Every worker runs its agent as a child process (or a thread for Ollama), so a job can be
cancelled from Telegram at any time and one project's working directory never leaks into
another's (the old Antigravity code called os.chdir on the shared process).
"""

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import threading
import urllib.request
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from shutil import which

from harness import approvals, config, google_auth, google_tools

STREAM_LINE_LIMIT = 32 * 1024 * 1024  # stream-json lines can carry large tool results
IS_WINDOWS = os.name == "nt"


@dataclass
class Event:
    """One progress item from a worker.

    kind: status | tool | text (a streamed delta) | final | error
    """

    kind: str
    text: str = ""
    data: dict = field(default_factory=dict)


class WorkerError(RuntimeError):
    """A worker failed. limit=True means a rate/usage limit, which triggers provider fallback."""

    def __init__(self, message: str, limit: bool = False):
        super().__init__(message)
        self.limit = limit


LIMIT_MARKERS = ("rate limit", "rate_limit", "usage limit", "limit reached", "quota", "429", "too many requests", "overloaded")


def looks_like_limit(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in LIMIT_MARKERS)


# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------


def kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill a child process and everything it spawned (Claude runs Bash, npm, etc.)."""
    if proc.returncode is not None:
        return
    try:
        if IS_WINDOWS:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def spawn(cmd: list[str], cwd: Path, env: dict | None = None) -> asyncio.subprocess.Process:
    kwargs: dict = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        limit=STREAM_LINE_LIMIT,
        **kwargs,
    )


async def _drain(stream: asyncio.StreamReader, sink: list[str], max_chars: int = 20000) -> None:
    """Read a pipe to EOF so the child never blocks on a full buffer."""
    size = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        if size < max_chars:
            text = chunk.decode("utf-8", errors="replace")
            sink.append(text)
            size += len(text)


async def process_lines(
    cmd: list[str],
    cwd: Path,
    stdin_text: str | None,
    timeout_s: int,
    env: dict | None = None,
) -> AsyncIterator[str]:
    """Run a command and yield stdout lines as they arrive.

    Kills the process tree on timeout or when the consumer is cancelled. After the generator
    finishes, the exit code and stderr tail are available via the final yielded sentinel.
    """
    proc = await spawn(cmd, cwd, env)
    stderr_buf: list[str] = []
    drain_task = asyncio.create_task(_drain(proc.stderr, stderr_buf))
    timed_out = False

    async def _watchdog() -> None:
        nonlocal timed_out
        await asyncio.sleep(timeout_s)
        timed_out = True
        kill_tree(proc)

    watchdog = asyncio.create_task(_watchdog())
    try:
        if stdin_text is not None:
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
        proc.stdin.close()
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            yield line.decode("utf-8", errors="replace").rstrip("\r\n")
        await proc.wait()
        await drain_task
        tail = "".join(stderr_buf)[-2000:]
        if timed_out:
            raise WorkerError(f"Timed out after {timeout_s}s")
        yield "\x00EXIT " + json.dumps({"code": proc.returncode, "stderr": tail})
    finally:
        watchdog.cancel()
        kill_tree(proc)
        if not drain_task.done():
            drain_task.cancel()


def _parse_exit(line: str) -> dict | None:
    if line.startswith("\x00EXIT "):
        return json.loads(line[6:])
    return None


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------

# Tests (or unusual installs) can set this to a full command prefix, e.g. [python, fake_claude.py].
CLAUDE_COMMAND: list[str] | None = None

HOOK_SETTINGS_PATH = config.BASE_DIR / ".harness" / "claude-hook-settings.json"


def ensure_hook_settings() -> Path:
    """Write the Claude Code settings file that installs our blocking PreToolUse guard."""
    script = config.BASE_DIR / "harness" / "critical_notify.py"
    command = f'"{sys.executable}" "{script}" --pretooluse'
    settings = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash|Write|Edit|MultiEdit|Read|NotebookEdit|Grep|Glob|LS", "hooks": [{"type": "command", "command": command, "timeout": approvals.APPROVAL_TIMEOUT_S + 60}]}
            ]
        }
    }
    HOOK_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(settings, indent=2)
    if not HOOK_SETTINGS_PATH.is_file() or HOOK_SETTINGS_PATH.read_text(encoding="utf-8") != body:
        HOOK_SETTINGS_PATH.write_text(body, encoding="utf-8")
    return HOOK_SETTINGS_PATH


MCP_CONFIG_PATH = config.BASE_DIR / ".harness" / "claude-mcp-config.json"


def ensure_google_mcp_config() -> Path:
    """Write the MCP config that gives Claude the Google tools (only used once Google is logged in)."""
    server = config.BASE_DIR / "harness" / "google_mcp.py"
    spec = {"mcpServers": {"google": {
        "command": sys.executable,
        "args": [str(server)],
        # Claude Code may not pass the bridge's approval address to MCP servers, so forward it explicitly.
        "env": {k: "${%s:-}" % k for k in ("HARNESS_APPROVAL_URL", "HARNESS_APPROVAL_TOKEN")},
    }}}
    body = json.dumps(spec, indent=2)
    MCP_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not MCP_CONFIG_PATH.is_file() or MCP_CONFIG_PATH.read_text(encoding="utf-8") != body:
        MCP_CONFIG_PATH.write_text(body, encoding="utf-8")
    return MCP_CONFIG_PATH


def build_claude_cmd(model: str, resume_id: str | None, unattended: bool, claude_bin: str = "claude") -> list[str]:
    """Build the headless Claude Code command. The prompt is sent on stdin, never in argv."""
    cmd = [
        *(CLAUDE_COMMAND or [claude_bin]),
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--model",
        model,
        "--settings",
        str(ensure_hook_settings()),
    ]
    allowed = config.CLAUDE_ALLOWED_TOOLS
    if google_auth.is_configured():
        cmd += ["--mcp-config", str(ensure_google_mcp_config())]
        allowed += "," + ",".join(f"mcp__google__{n}" for n in google_tools.TOOL_NAMES)  # approvals are enforced in the server
    if resume_id:
        cmd += ["--resume", resume_id]
    if unattended:
        cmd += ["--permission-mode", "dontAsk", "--allowedTools", allowed]
    return cmd


def describe_tool_use(name: str, tool_input: dict) -> str:
    """One readable line for a tool call, e.g. 'Bash: npm test'."""
    for key in ("command", "file_path", "path", "pattern", "url", "query", "description"):
        value = tool_input.get(key)
        if value:
            text = str(value).replace("\n", " ")
            return f"{name}: {text[:120]}"
    return name


class ClaudeStreamParser:
    """Turns Claude Code stream-json lines into Events. Pure logic so it is unit-testable."""

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.saw_delta = False
        self.result: dict | None = None

    def feed(self, line: str) -> list[Event]:
        line = line.strip()
        if not line.startswith("{"):
            return []
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return []
        mtype = msg.get("type")
        if msg.get("session_id"):
            self.session_id = msg["session_id"]

        if mtype == "system":
            sub = msg.get("subtype")
            if sub == "init":
                return [Event("status", "Claude session ready", {"session_id": self.session_id, "model": msg.get("model")})]
            if sub == "api_retry":
                return [Event("status", f"API retry {msg.get('attempt')}/{msg.get('max_retries')} ({msg.get('error')})")]
            return []

        if mtype == "stream_event":
            delta = (msg.get("event") or {}).get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                self.saw_delta = True
                return [Event("text", delta["text"])]
            return []

        if mtype == "assistant":
            if msg.get("parent_tool_use_id"):
                return []
            events: list[Event] = []
            for block in (msg.get("message") or {}).get("content") or []:
                if block.get("type") == "tool_use":
                    events.append(Event("tool", describe_tool_use(block.get("name", "tool"), block.get("input") or {})))
                elif block.get("type") == "text" and not self.saw_delta and block.get("text"):
                    events.append(Event("text", block["text"]))
            return events

        if mtype == "result":
            self.result = msg
            text = str(msg.get("result") or "")
            data = {
                "session_id": self.session_id,
                "cost_usd": msg.get("total_cost_usd"),
                "duration_ms": msg.get("duration_ms"),
                "num_turns": msg.get("num_turns"),
            }
            if msg.get("is_error") or msg.get("subtype", "success") != "success":
                return [Event("error", text or str(msg.get("subtype")), data)]
            return [Event("final", text, data)]
        return []


async def stream_claude(
    prompt: str,
    cwd: Path,
    model: str,
    resume_id: str | None = None,
    unattended: bool = True,
    timeout_s: int | None = None,
) -> AsyncIterator[Event]:
    timeout_s = timeout_s or config.JOB_TIMEOUT_S
    claude_bin = which("claude") if not CLAUDE_COMMAND else "claude"
    if not claude_bin:
        raise WorkerError("Claude Code CLI ('claude') not found on PATH.")
    parser = ClaudeStreamParser()
    exit_info: dict = {}
    got_final = False
    env = None
    if google_auth.is_configured():
        # A Google write waits for the Telegram tap inside the MCP tool call; keep Claude from timing the call out first.
        env = {**os.environ, "MCP_TOOL_TIMEOUT": str((approvals.APPROVAL_TIMEOUT_S + 120) * 1000)}
    async for line in process_lines(build_claude_cmd(model, resume_id, unattended, claude_bin), cwd, prompt, timeout_s, env=env):
        info = _parse_exit(line)
        if info is not None:
            exit_info = info
            continue
        for event in parser.feed(line):
            if event.kind == "error":
                raise WorkerError(f"Claude failed: {event.text}", limit=looks_like_limit(event.text))
            if event.kind == "final":
                got_final = True
            yield event
    if not got_final:
        detail = exit_info.get("stderr", "").strip() or f"exit code {exit_info.get('code')}"
        raise WorkerError(f"Claude Code ended without a result: {detail[-600:]}", limit=looks_like_limit(detail))


# ---------------------------------------------------------------------------
# Antigravity (Gemini) — isolated in its own process
# ---------------------------------------------------------------------------


async def stream_antigravity(
    prompt: str, cwd: Path, model: str, timeout_s: int | None = None
) -> AsyncIterator[Event]:
    timeout_s = timeout_s or config.JOB_TIMEOUT_S
    cmd = [sys.executable, "-u", str(config.BASE_DIR / "harness" / "antigravity_worker.py"), "--model", model]
    chunks: list[str] = []
    exit_info: dict = {}
    async for line in process_lines(cmd, cwd, prompt, timeout_s):
        info = _parse_exit(line)
        if info is not None:
            exit_info = info
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = msg.get("type")
        if kind == "text":
            chunks.append(msg.get("text", ""))
            yield Event("text", msg.get("text", ""))
        elif kind == "tool":
            yield Event("tool", msg.get("text", ""))
        elif kind == "error":
            raise WorkerError(f"Antigravity failed: {msg.get('text')}", limit=looks_like_limit(str(msg.get("text"))))
    if exit_info.get("code") not in (0, None):
        raise WorkerError(f"Antigravity exited {exit_info.get('code')}: {exit_info.get('stderr', '')[-600:]}")
    yield Event("final", "".join(chunks))


# ---------------------------------------------------------------------------
# Generic local CLI agents from agents.json (e.g. OpenClaw, Codex, Aider)
# ---------------------------------------------------------------------------


def load_agent_registry(path: Path | None = None) -> dict[str, dict]:
    """Load extra agents. Format: {"name": {"cmd": [...], "stdin": bool, "timeout": int, "description": str}}."""
    path = path or config.AGENTS_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    registry: dict[str, dict] = {}
    for name, spec in data.items():
        if name.startswith("_") or not isinstance(spec, dict) or spec.get("enabled") is False:
            continue
        if isinstance(spec.get("cmd"), list) and spec["cmd"]:
            registry[name.lower()] = spec
    return registry


async def stream_cli_agent(name: str, spec: dict, prompt: str, cwd: Path) -> AsyncIterator[Event]:
    use_stdin = bool(spec.get("stdin", False))
    cmd = [str(part).replace("{prompt}", prompt) if not use_stdin else str(part) for part in spec["cmd"]]
    exe = which(cmd[0]) or cmd[0]
    cmd[0] = exe
    lines: list[str] = []
    exit_info: dict = {}
    async for line in process_lines(cmd, cwd, prompt if use_stdin else None, int(spec.get("timeout", config.JOB_TIMEOUT_S))):
        info = _parse_exit(line)
        if info is not None:
            exit_info = info
            continue
        lines.append(line)
        yield Event("text", line + "\n")
    if exit_info.get("code") not in (0, None):
        raise WorkerError(f"{name} exited {exit_info.get('code')}: {exit_info.get('stderr', '')[-600:]}")
    yield Event("final", "\n".join(lines).strip())


# ---------------------------------------------------------------------------
# Local Ollama — token streaming, plus the scoped tool loop for file/URL questions
# ---------------------------------------------------------------------------

LOCAL_SYSTEM_PROMPT = (
    "You are a concise assistant on Windows PowerShell with NO tools in this chat. Reply with the key result in at most "
    "2-3 short sentences: no preamble, no apologies, never repeat the request. If the task needs files, mail, calendar, "
    "drive, commands, web access or code changes, or you cannot do it, reply exactly: I can't do this because <short reason>. "
    "Never write tool calls or JSON as your answer."
)
CLAIMED_ACTION = re.compile(
    r"\b(?:e-?mail|mail|message|draft|event|invite|meeting|file|doc(?:ument)?|sheet|spreadsheet|folder)s?\b[^.\n]{0,40}"
    r"\b(?:(?:has|have|was|were|is|been)\s+)?(?:sent|saved|created|uploaded|scheduled|blocked|deleted|attached|added)\b|"
    r"\b(?:I(?:'ve| have)?|I've just|just)\s+(?:sent|saved|created|uploaded|scheduled|blocked|deleted|attached)\b|"
    r"\bapproved in telegram\b",
    re.I,
)
LOCAL_GIVE_UP_MARKERS = ("unable to access", "cannot access", "can't perform", "insufficient data", "no instant results")


def _clean_local_output(text: str) -> str:
    out_match = re.search(r"(?is)<output>(.*?)</output>", text)
    if out_match:
        return out_match.group(1).strip()
    return re.sub(r"(?is)<thinking>.*?</thinking>", "", text).strip()


def _ollama_stream_blocking(messages: list[dict], on_token: Callable[[str], None], timeout: int = 300) -> str:
    payload = {
        "model": config.LOCAL_MODEL,
        "messages": messages,
        "stream": True,
        "keep_alive": "30m",
        "options": {"num_ctx": 16384, "temperature": 0.2, "top_p": 0.9, "num_predict": config.LOCAL_MAX_TOKENS},
    }
    req = urllib.request.Request(
        config.OLLAMA_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    parts: list[str] = []
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            if not raw.strip():
                continue
            chunk = json.loads(raw.decode("utf-8"))
            token = (chunk.get("message") or {}).get("content", "")
            if token:
                parts.append(token)
                on_token(token)
            if chunk.get("done"):
                break
    return "".join(parts)


async def _thread_stream(func: Callable[[Callable[[Event], None]], str]) -> AsyncIterator[Event]:
    """Run a blocking function in a thread and relay the Events it emits."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def emit(event: Event) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, event)

    def runner() -> None:
        try:
            emit(Event("final", func(emit)))
        except Exception as exc:  # relayed to the async side
            emit(Event("error", f"{type(exc).__name__}: {exc}"))

    loop.run_in_executor(None, runner)
    while True:
        event = await queue.get()
        if event.kind == "error":
            raise WorkerError(f"Local model failed: {event.text}")
        yield event
        if event.kind == "final":
            return


def current_request(prompt: str) -> str:
    """The user's actual request, without the injected <conversation_history> block."""
    end = prompt.rfind("</conversation_history>")
    marker = "Current request: "
    if end != -1:
        pos = prompt.find(marker, end)
        if pos != -1:
            return prompt[pos + len(marker):]
    return prompt


_RAW_START = ("{", "[", "```", "<tool_call")


async def stream_local(prompt: str, cwd: Path) -> AsyncIterator[Event]:
    from harness import local_forms
    from harness.local_tools import check_local_answer, run_local_tool_loop, select_local_tools

    # The prompt already carries the project's recent turns (db.format_prompt_with_context), so follow-ups
    # resolve against them. Tools are chosen from the current request only, not from words in old history.
    task = current_request(prompt)
    stop = threading.Event()  # set when the job is cancelled, so the worker thread stops between tool calls

    # Simple mail sends/drafts, calendar blocks and free/busy are done by filling a small JSON form (the model only
    # extracts fields; Python validates and calls the Google tool, which asks for approval). Needs Google connected.
    intent = None
    if google_auth.is_configured():
        intent, _why = local_forms.classify(task, local_forms.parse_pending(local_forms.history_entries(prompt)))
    from harness import router

    if not intent and router.google_action(task):
        # A mail/calendar/Drive request the form path does not cover: say why plainly instead of letting the
        # model improvise a refusal (it used to echo old chat text such as "the local model has no mail access").
        capable, why = router.local_capable(task)
        if not capable:
            if router.google_handover_enabled():
                raise WorkerError(why or "this Google request needs Claude")
            reason = (why or "it needs more than a simple form").removeprefix("needs Claude (").rstrip(")")
            text = (f"The local model doesn't do this kind of request ({reason}). Start your message with \"use claude\" "
                    "to have Claude do it, or ask for one simple action (send, draft, block time, create or append).")
            if why == router.GOOGLE_SIGN_IN_LINE:
                text = why
            yield Event("final", text)
            return

    web = not intent and router.local_web_lookup(task)
    tools = [] if intent or web else select_local_tools(task)

    def plain_chat(emit: Callable[[Event], None]) -> str:
        messages = [{"role": "system", "content": LOCAL_SYSTEM_PROMPT}, {"role": "user", "content": prompt}]
        seen: list[str] = []

        def on_token(tok: str) -> None:
            seen.append(tok)
            # Never live-stream what looks like a raw tool-call blob; it is rejected at the end.
            if not "".join(seen).lstrip().startswith(_RAW_START):
                emit(Event("text", tok))

        return _ollama_stream_blocking(messages, on_token)

    if intent:
        def work(emit: Callable[[Event], None]) -> str:
            return local_forms.run_form(prompt, task, intent, lambda name: emit(Event("tool", f"local tool: {name}")), stop=stop,
                                        project_dir=cwd)
    elif web:
        def work(emit: Callable[[Event], None]) -> str:
            from harness import web_search

            # Form-style: the model only writes the query and then answers from the fetched pages (read-only tools).
            emit(Event("tool", "local tool: web_search"))
            try:
                return web_search.answer_web_question(prompt)
            except web_search.NotASearch:
                return plain_chat(emit)
            except web_search.SearchHandOver as exc:
                raise WorkerError(f"web search did not give an answer ({exc})") from exc
    elif tools:
        def work(emit: Callable[[Event], None]) -> str:
            return run_local_tool_loop(prompt, cwd, tools, lambda name: emit(Event("tool", f"local tool: {name}")), stop=stop)
    else:
        work = plain_chat

    try:
        async for event in _thread_stream(work):
            if event.kind == "final":
                reply = event.text.strip() if intent else _clean_local_output(event.text)
                if not reply or (not intent and any(m in reply.lower() for m in LOCAL_GIVE_UP_MARKERS)):
                    raise WorkerError("Local model lacks the data for this request")
                if not intent:  # form replies are Python-written (questions, refusals, results), never model text
                    try:
                        check_local_answer(reply)
                    except RuntimeError as exc:
                        raise WorkerError(f"Local model failed: {exc}") from exc
                    if not tools and not web and CLAIMED_ACTION.search(reply):
                        # Plain chat has no tools: "Email sent ... approved in Telegram" would be made up.
                        raise WorkerError("the local model claimed an action it has no tool for")
                yield Event("final", reply)
            else:
                yield event
    finally:
        stop.set()
