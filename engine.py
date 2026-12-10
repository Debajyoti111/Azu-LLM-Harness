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

import config
import db
import router
import workers
from critical_notify import send_alert
from workers import Event, WorkerError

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


def _model_for(provider: str, route: router.Route) -> str:
    return {"claude": route.claude_model, "antigravity": route.gemini_model, "local": config.LOCAL_MODEL}.get(provider, provider)


def _stream_for(
    provider: str, project: dict, task: str, route: router.Route, unattended: bool, registry: dict, db_path: Path
) -> tuple[AsyncIterator[Event], bool]:
    """Return (event stream, used_resume)."""
    cwd = Path(project["project_dir"])
    if provider == "claude":
        resume_id = project.get("claude_session_id")
        prompt = db.format_prompt_with_context(project["id"], task, db_path, since_provider="claude" if resume_id else None)
        return workers.stream_claude(prompt, cwd, route.claude_model, resume_id=resume_id, unattended=unattended), bool(resume_id)
    prompt = db.format_prompt_with_context(project["id"], task, db_path)
    if provider == "antigravity":
        return workers.stream_antigravity(prompt, cwd, route.gemini_model), False
    if provider == "local":
        return workers.stream_local(prompt, cwd), False
    if provider in registry:
        return workers.stream_cli_agent(provider, registry[provider], prompt, cwd), False
    raise WorkerError(f"Unknown agent '{provider}'")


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
    route = await asyncio.to_thread(
        router.decide, task, force, tier, claude_model, gemini_model, True, list(registry)
    )
    await _emit(emit, Event("status", f"Route: {route.label()} · {route.reason}", {"route": route.label()}))

    project_dir = Path(project["project_dir"])
    if not project_dir.is_dir():
        raise WorkerError(f"Project folder not found: {project_dir}")
    if unattended and not is_within_allowed_root(project_dir):
        unattended = False
        await asyncio.to_thread(
            send_alert, "Harness ran outside the allowed workspace", f"Target: {project_dir}\nTask: {task[:300]}"
        )
        await _emit(emit, Event("status", f"{project_dir} is outside {config.ALLOWED_ROOT}: tools that need approval are denied."))

    providers = [route.provider, *route.fallbacks]
    used: list[str] = []
    last_error: Exception | None = None
    for index, provider in enumerate(providers):
        if index > 0:
            await _emit(emit, Event("status", f"Falling back to {provider}: {last_error}"))
        used.append(provider)
        retried_fresh = False
        while True:
            used_resume = False
            try:
                stream, used_resume = _stream_for(provider, project, task, route, unattended, registry, db_path)
                final: Event | None = None
                async for event in stream:
                    if event.kind == "final":
                        final = event
                    else:
                        await _emit(emit, event)
                if final is None:
                    raise WorkerError(f"{provider} returned no result")
                model = _model_for(provider, route)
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
                    fallbacks_used=used[1:],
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
        can_fall_back = provider != "claude" or getattr(last_error, "limit", False) or "not found on PATH" in str(last_error)
        if not can_fall_back:
            break
    raise last_error or WorkerError("No provider could run the request")
