"""The harness engine: resolves which project a message belongs to and runs one agent turn.

Used by both the Telegram bridge (async, streaming) and the orchestrator.py CLI.
"""

import asyncio
import inspect
import json
import re
import shutil
import time
import urllib.request
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from harness import google_auth, config, db, local_forms, router, workers
from harness.critical_notify import send_alert
from harness.workers import Event, WorkerError

EmitFn = Callable[[Event], Awaitable[None] | None]

PROJECT_TAG_PATTERN = re.compile(r"^#([\w.-]{1,60})\s+(.*)$", re.S)
PATH_PATTERN = re.compile(r"(?:[A-Za-z]:\\|/)[^\s\"'<>|?*]+")


# ---------------------------------------------------------------------------
# Project resolution
# ---------------------------------------------------------------------------


@dataclass
class Resolution:
    project: dict | None
    task: str
    notice: str = ""  # message for the user (project created/switched); empty when nothing changed
    created_temp: bool = False
    error: str = ""


def is_within_allowed_root(path: Path) -> bool:
    try:
        path.resolve().relative_to(config.ALLOWED_ROOT)
        return True
    except ValueError:
        return False


def detect_project_dir(text: str) -> Path | None:
    """Find a workspace folder mentioned in the message: the first-level folder under ALLOWED_ROOT."""
    for match in PATH_PATTERN.finditer(text):
        candidate = Path(match.group(0).rstrip(".,;:)"))
        try:
            rel = candidate.resolve().relative_to(config.ALLOWED_ROOT)
        except (ValueError, OSError):
            continue
        if not rel.parts:
            continue
        project_dir = config.ALLOWED_ROOT / rel.parts[0]
        if project_dir.is_dir() and project_dir.resolve() != config.SCRATCH_ROOT:
            return project_dir
    return None


def create_temp_project(db_path: Path | None = None) -> dict:
    """Create and activate a temporary project with its own scratch folder."""
    short_id = uuid.uuid4().hex[:6]
    folder = config.SCRATCH_ROOT / f"tmp-{short_id}"
    folder.mkdir(parents=True, exist_ok=True)
    return db.create_session(f"tmp-{short_id}", str(folder), activate=True, db_path=db_path, is_temp=True, session_id=short_id)


def resolve_project(text: str, db_path: Path | None = None) -> Resolution:
    """Decide which project a message belongs to.

    1. '#name task' targets a project by name or id (one-off; does not change the active project).
    2. A path under ALLOWED_ROOT binds the message to that folder's project (created if new).
    3. Otherwise the active project.
    4. Otherwise a new temporary project is created and the user is told.
    """
    tag = PROJECT_TAG_PATTERN.match(text.strip())
    if tag:
        project = db.find_session(tag.group(1), db_path)
        if not project:
            return Resolution(None, text, error=f"No project named `{tag.group(1)}`. Use /projects to list them.")
        return Resolution(project, tag.group(2).strip())

    folder = detect_project_dir(text)
    if folder:
        project = db.find_session_by_dir(str(folder), db_path)
        active = db.get_active_session(db_path)
        if project and active and project["id"] == active["id"]:
            return Resolution(project, text)
        if project:
            db.select_session(project["id"], db_path)
            return Resolution(project, text, notice=f"Switched to project `{project['name']}` (`{project['id']}`) for {folder}.")
        project = db.create_session(folder.name, str(folder), activate=True, db_path=db_path)
        return Resolution(project, text, notice=f"Created project `{project['name']}` (`{project['id']}`) for {folder}.")

    active = db.get_active_session(db_path)
    if active:
        return Resolution(active, text)

    project = create_temp_project(db_path)
    return Resolution(
        project,
        text,
        created_temp=True,
        notice=(
            f"No project was selected, so I started temporary project `{project['id']}` in {project['project_dir']}. "
            "I'll name it from your request. Use /keep to make it permanent or /rename to change the name."
        ),
    )


# ---------------------------------------------------------------------------
# LLM-chosen project names
# ---------------------------------------------------------------------------

NAMING_PROMPT = (
    "Name a software/workspace project for the request below. Reply ONLY with JSON {\"name\": \"<2-4 word kebab-case name>\"}. "
    "Lowercase letters, digits and hyphens only. No quotes or punctuation inside the name."
)
_STOPWORDS = {
    "a", "an", "the", "to", "for", "of", "and", "or", "in", "on", "with", "my", "me", "please", "can", "you", "could",
    "would", "i", "want", "need", "some", "this", "that", "it", "is", "be", "make", "help", "use", "using",
}


def fallback_name(task: str) -> str:
    words = [w for w in re.findall(r"[a-zA-Z0-9]+", task.lower()) if w not in _STOPWORDS]
    return db.slugify("-".join(words[:4])) or "scratch"


def _llm_name_blocking(task: str, timeout: int) -> str:
    payload = {
        "model": config.LOCAL_MODEL,
        "messages": [{"role": "system", "content": NAMING_PROMPT}, {"role": "user", "content": task[:1500]}],
        "stream": False,
        "format": "json",
        "keep_alive": "30m",
        "options": {"temperature": 0.3, "num_ctx": 2048},
    }
    req = urllib.request.Request(
        config.OLLAMA_URL, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        content = json.loads(resp.read().decode("utf-8"))["message"]["content"]
    return str(json.loads(content).get("name", ""))


OVERRIDE_PHRASE = re.compile(r"\b(?:use|with|via|ask)\s+(?:claude\s+code\b|\S+)\s*(?:to\s+)?", re.I)


async def suggest_project_name(task: str, timeout: int = 10) -> tuple[str, str]:
    """Return (name, source) where source is 'llm' or 'keywords'."""
    task = OVERRIDE_PHRASE.sub("", task, count=1).strip() or task
    try:
        raw = await asyncio.to_thread(_llm_name_blocking, task, timeout)
        name = db.slugify(raw, max_len=40)
        if 3 <= len(name):
            return name, "llm"
    except Exception:  # noqa: BLE001 - Ollama down or bad JSON: fall back to keywords
        pass
    return fallback_name(task), "keywords"


async def auto_name_project(project: dict, task: str, db_path: Path | None = None) -> dict | None:
    """Rename a temp project from its first request, keeping names unique."""
    name, _source = await suggest_project_name(task)
    existing = db.find_session(name, db_path)
    if existing and existing["id"] != project["id"]:
        name = f"{name}-{project['id'][:3]}"
    current = db.get_session(project["id"], db_path)
    if not current or not current["name"].startswith("tmp-"):
        return None  # the user renamed it in the meantime
    return db.rename_session(project["id"], name, auto=True, db_path=db_path)


def prune_stale_temp_projects(max_age_days: int, db_path: Path | None = None) -> list[str]:
    """Delete temporary projects idle for max_age_days, and their scratch folders. 0 disables."""
    if max_age_days <= 0:
        return []
    removed: list[str] = []
    for project in db.stale_temp_sessions(max_age_days, db_path):
        folder = Path(project["project_dir"]).resolve()
        try:
            folder.relative_to(config.SCRATCH_ROOT)
            shutil.rmtree(folder, ignore_errors=True)
        except ValueError:
            pass  # never delete anything outside the scratch root
        db.delete_session(project["id"], db_path)
        removed.append(project["name"])
    return removed


# ---------------------------------------------------------------------------
# Running a turn
# ---------------------------------------------------------------------------


@dataclass
class TurnResult:
    provider: str
    model: str
    text: str
    route: router.Route
    elapsed_s: float
    cost_usd: float | None = None
    fallbacks_used: list[str] | None = None


async def _emit(emit: EmitFn | None, event: Event) -> None:
    if emit is None:
        return
    result = emit(event)
    if inspect.isawaitable(result):
        await result


def _stream_for(
    provider: str, model: str, project: dict, task: str, unattended: bool, registry: dict, db_path: Path | None
) -> tuple[AsyncIterator[Event], bool]:
    """Return (event stream, used_resume)."""
    cwd = Path(project["project_dir"])
    if provider == "claude":
        resume_id = project.get("claude_session_id")
        prompt = db.format_prompt_with_context(project["id"], task, db_path, since_provider="claude" if resume_id else None)
        return workers.stream_claude(prompt, cwd, model, resume_id=resume_id, unattended=unattended), bool(resume_id)
    prompt = db.format_prompt_with_context(project["id"], task, db_path)
    if provider == "antigravity":
        return workers.stream_antigravity(prompt, cwd, model), False
    if provider == "local":
        return workers.stream_local(prompt, cwd), False
    if provider in registry:
        return workers.stream_cli_agent(provider, registry[provider], prompt, cwd), False
    raise WorkerError(f"Unknown agent '{provider}'")


HANDOFF_NOTE = (
    "\n\n[Note: {who} already started this task and stopped early ({why}); it may have changed files. "
    "Check the current state of the project first and do not redo work that is already done.]"
)


def _can_fall_back(provider: str, error: Exception, touched: bool = False) -> bool:
    """Falling back after a half-done edit could apply changes twice. Tool-using agents are only
    abandoned for usage limits, a missing CLI, or when they had not touched anything yet."""
    limit = bool(getattr(error, "limit", False))
    if provider == "claude":
        return limit or "not found on PATH" in str(error)
    return limit or not touched or "not installed" in str(error) or "not found on PATH" in str(error)


# Allow-list, not a pattern of "write-like" names: any tool not listed here (drafts, uploads, blocking
# time, tools added later) counts as having changed something, so the fallback cannot repeat it.
READ_ONLY_LOCAL_TOOLS = frozenset({
    "list_dir", "read_file", "fetch_url", "web_search",
    "gmail_search", "gmail_read", "calendar_list", "calendar_free_busy", "drive_search", "drive_read",
    "docs_read", "sheets_read", "sheets_get_info",
})


def _is_touching_tool(provider: str, text: str) -> bool:
    """Read-only local tools (list/read/fetch/search) and failed or refused calls do not make a fallback unsafe."""
    if provider != "local":
        return True
    name = text.removeprefix("local tool: ").strip()
    return not name.endswith("(failed)") and name not in READ_ONLY_LOCAL_TOOLS


def clean_reason(error: Exception | str) -> str:
    """An error as a short reason for people: no 'Local model failed:' or exception class prefixes."""
    text = str(error)
    for _ in range(3):
        text = re.sub(r"^\s*(?:Local model failed:\s*|[A-Z]\w*(?:Error|Exception):\s*)", "", text)
    return text.strip() or "unknown error"


def _warning_text(provider: str, model: str, error: Exception, nxt: tuple[str, str], pinned: bool = False) -> str:
    if provider == "local" and not getattr(error, "limit", False):
        reason = clean_reason(error)[:120]
        if pinned:
            return (f"⚠️ Pinned model local couldn't do this ({reason}), so I'm using {nxt[0]}/{nxt[1]} for this request. "
                    "`/model auto` stops pinning.")
        return f"⚠️ Local model couldn't do this ({reason}), handing to {nxt[0]}/{nxt[1]}."
    what = "hit a usage/rate limit" if getattr(error, "limit", False) else f"failed ({str(error)[:200]})"
    return f"⚠️ {provider}/{model} {what}. Falling back to {nxt[0]}/{nxt[1]}."


async def run_turn(
    project: dict,
    task: str,
    emit: EmitFn | None = None,
    force: str | None = None,
    tier: str | None = None,
    claude_model: str | None = None,
    gemini_model: str | None = None,
    unattended: bool = True,
    db_path: Path | None = None,
) -> TurnResult:
    """Route and run one request in a project, streaming Events, with provider fallback."""
    started = time.monotonic()
    project = db.get_session(project["id"], db_path) or project  # pick up a fresh Claude session id
    registry = workers.load_agent_registry()
    pending = await asyncio.to_thread(local_forms.pending_state_for, project["id"], db_path)
    route = await asyncio.to_thread(
        router.decide, task, force, tier, claude_model, gemini_model, True, list(registry), project.get("pinned_model"), pending
    )
    await _emit(emit, Event("status", f"Route: {route.label()} · {route.reason}", {"route": route.label(), "provider": route.provider}))

    # Gmail/Calendar/Drive with no Google login: every agent would fail (or guess), so answer the fix in one line.
    if not google_auth.is_configured() and router.google_action(task, pending):
        await _emit(emit, Event("final", router.GOOGLE_SIGN_IN_LINE))
        return TurnResult("harness", "", router.GOOGLE_SIGN_IN_LINE, route, time.monotonic() - started)

    project_dir = Path(project["project_dir"])
    if not project_dir.is_dir():
        raise WorkerError(f"Project folder not found: {project_dir}")
    if unattended and not is_within_allowed_root(project_dir):
        unattended = False
        await asyncio.to_thread(
            send_alert, "Harness ran outside the allowed workspace", f"Target: {project_dir}\nTask: {task[:300]}"
        )
        await _emit(emit, Event("status", f"{project_dir} is outside {config.ALLOWED_ROOT}: tools that need approval are denied."))

    candidates = [(route.provider, route.model), *route.fallbacks]
    # Gmail/Calendar/Docs/Sheets/Drive on the local model: no surprise hand-over (LOCAL_GOOGLE_HANDOVER=on allows it).
    local_google = route.provider == "local" and router.google_action(task, pending) and not router.google_handover_enabled()
    if local_google:
        candidates = candidates[:1]
    used: list[str] = []
    last_error: Exception | None = None
    run_task = task  # what the agent is told; gains a hand-over note after a half-done attempt
    index = 0
    while index < len(candidates):
        provider, model = candidates[index]
        used.append(f"{provider}/{model}")
        retried_fresh = False
        touched = False
        touched_tools: list[str] = []
        while True:
            used_resume = False
            try:
                stream, used_resume = _stream_for(provider, model, project, run_task, unattended, registry, db_path)
                final: Event | None = None
                async for event in stream:
                    if event.kind == "final":
                        final = event
                    else:
                        if event.kind == "tool" and _is_touching_tool(provider, event.text):
                            touched = True
                            touched_tools.append(event.text.removeprefix("local tool: ").strip())
                        await _emit(emit, event)
                if final is None:
                    raise WorkerError(f"{provider} returned no result")
                db.append_message(project["id"], provider, model, task, final.text, db_path)
                if provider == "claude" and final.data.get("session_id"):
                    db.set_claude_session_id(project["id"], final.data["session_id"], db_path)
                return TurnResult(
                    provider=provider,
                    model=model,
                    text=final.text,
                    route=route,
                    elapsed_s=time.monotonic() - started,
                    cost_usd=final.data.get("cost_usd"),
                    fallbacks_used=used[:-1],
                )
            except WorkerError as exc:
                last_error = exc
                if provider == "claude" and used_resume and not exc.limit and not retried_fresh:
                    # The stored Claude session may be gone (cleared, other machine). Retry without it.
                    db.set_claude_session_id(project["id"], None, db_path)
                    project = {**project, "claude_session_id": None}
                    retried_fresh = True
                    await _emit(emit, Event("status", "Claude could not resume its session; retrying with harness context."))
                    continue
                break
        nxt_index = index + 1
        if getattr(last_error, "limit", False) and provider == "claude":
            # Claude limits are account-wide: other Claude models would hit the same wall, so skip them.
            while nxt_index < len(candidates) and candidates[nxt_index][0] == "claude":
                nxt_index += 1
        if nxt_index >= len(candidates) or not _can_fall_back(provider, last_error, touched):
            if provider == "local" and touched and last_error is not None:
                last_error = WorkerError(
                    f"Local model couldn't finish ({clean_reason(last_error)[:160]}). It already ran "
                    f"{', '.join(dict.fromkeys(touched_tools))}, so I did not hand this to another agent, which could do it "
                    "twice. Check the result, then ask again."
                )
            break
        nxt = candidates[nxt_index]
        if touched:
            run_task = task + HANDOFF_NOTE.format(who=f"{provider}/{model}", why=str(last_error)[:120])
        index = nxt_index
        pinned = provider == "local" and str(project.get("pinned_model") or "").lower() == "local"
        await _emit(emit, Event("warning", _warning_text(provider, model, last_error, nxt, pinned), {"provider": nxt[0], "model": nxt[1]}))
    if local_google and last_error is not None and not touched:
        text = (f"The local model couldn't do this ({clean_reason(last_error)[:160]}). Try spelling it out, e.g. "
                "\"email bob@x.com subject: Lunch body: see you at noon\", or start your message with \"use claude\" to have Claude do it.")
        await _emit(emit, Event("final", text))
        return TurnResult(provider, model, text, route, time.monotonic() - started, fallbacks_used=[])
    if last_error is not None and provider == "local" and not touched:
        raise WorkerError(f"Local model couldn't do this ({clean_reason(last_error)[:200]}).")
    raise last_error or WorkerError("No provider could run the request")
