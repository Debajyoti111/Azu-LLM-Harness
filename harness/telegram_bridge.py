"""Telegram front door for every local agent: one chat, many projects, live progress.

- Never blocks: commands answer instantly while agent jobs run in the background.
- One job at a time per project (later messages queue), different projects run in parallel.
- Each job streams progress into one live message; the answer arrives as a new message.
- Messages with no project go to a new temporary project that the local LLM names.
"""

import asyncio
import json
import os
import re
import secrets
import sys
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from harness import config, db, approvals, engine, google_auth, google_tools, router, workers
from harness.telegram_api import LiveMessage, TelegramClient, TelegramError

STATE_DIR = config.BASE_DIR / ".harness"

_UNSAFE_FOLDER_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def project_folder_for(name: str) -> tuple[Path | None, str]:
    """Folder for `/create <name>`: PROJECTS_ROOT/<name>. Returns (None, reason) when the name is unsafe."""
    raw = name.strip()
    if not raw or ".." in raw or "/" in raw or "\\" in raw or ":" in raw:
        return None, f"`{name}` can't be used as a folder name under {config.PROJECTS_ROOT} (no `..`, slashes or drive letters)."
    folder_name = _UNSAFE_FOLDER_CHARS.sub("-", raw).strip(" .")
    if not folder_name:
        return None, f"`{name}` can't be used as a folder name."
    folder = (config.PROJECTS_ROOT / folder_name).resolve()
    try:
        rel = folder.relative_to(config.PROJECTS_ROOT)
    except ValueError:
        rel = None
    if rel is None or len(rel.parts) != 1:
        return None, f"`{name}` would land outside {config.PROJECTS_ROOT}."
    return folder, ""
OFFSET_FILE = STATE_DIR / "telegram_offset"

HELP_INTRO = """**One chat for all your agents.** Just type a request.

**Projects** (each keeps its own context and folder)
- No project selected? I start a temporary one, name it, and tell you.
- `#name your request` sends one message to another project.
- Mention a path under your workspace and I switch to that folder's project.
- `/projects` shows a button per project: tap one to switch. `/switch <name>` also takes part of a name.
- `/delete` asks whether to delete or archive, then asks separately before wiping saved context.

**Jobs**
- Message sent while a job runs? It is queued, and buttons let you interrupt the job and fold the new message into its context, keep it queued, or drop it.

**Safety**
- Risky actions (deleting files, secrets, paths outside your workspace) pause and ask you with Allow / Deny buttons. No answer in 10 minutes counts as Deny.
- Sending mail and creating or changing events, files, Docs or Sheets always asks you first.

**Agents**
- Default is **auto**: the router picks the cheapest model that fits each request.
- `/model <opus|sonnet|haiku|hydrogen|flash-lite|local|claude|antigravity|agent>` pins this project, `/model auto` goes back to automatic.
- `/setmodel <light|standard|heavy|gemini-light|gemini|local> <model id>` changes a default (`reset` restores it).
- A pinned model is always used. If it hits a usage limit or fails, I warn you and fall back to the next safest option.
- One-off: say `use opus` etc. in a message."""


@dataclass
class Job:
    project: dict
    task: str
    reply_to: int | None
    created: float = field(default_factory=time.monotonic)
    runner: asyncio.Task | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    partial: list[str] = field(default_factory=list)  # streamed text so far, kept if the job is interrupted
    provider: str = "?"
    interrupted: bool = False
    finishing: bool = False  # run_turn returned; the answer is being sent, too late to cancel


APPROVAL_FOOTER = "Allow this?"


@dataclass(frozen=True)
class Command:
    """One bot command. This table drives the dispatcher, /help and the Telegram menu (setMyCommands)."""

    name: str  # primary name, shown in the menu: lowercase a-z, 0-9, _ ; at most 32 characters
    description: str  # one line, at most 256 characters
    handler: str  # Harness method: async def (self, arg, active, msg_id)
    aliases: tuple[str, ...] = ()


COMMANDS: tuple[Command, ...] = (
    Command("projects", "List projects with switch buttons (/projects all includes archived)", "cmd_projects", ("chats", "list", "sessions")),
    Command("switch", "Switch project: /switch <name|id>, part of a name works", "cmd_switch", ("use", "select")),
    Command("current", "Show the active project", "cmd_current", ("where",)),
    Command("create", "Create a project: /create <name> [folder]", "cmd_create_command", ("newproject",)),
    Command("rename", "Rename the active project: /rename <new name>", "cmd_rename"),
    Command("keep", "Make the temporary project permanent", "cmd_keep"),
    Command("end", "Deselect the active project", "cmd_end", ("close",)),
    Command("delete", "Delete or archive a project: /delete [name|id]", "cmd_delete_command"),
    Command("status", "Running and queued jobs", "cmd_status"),
    Command("cancel", "Stop the current job (/cancel all also clears the queue)", "cmd_cancel_command", ("stop",)),
    Command("history", "Show this project's saved turns", "cmd_history"),
    Command("forget", "Remove one saved turn: /forget <n>", "cmd_forget"),
    Command("clear", "Wipe this project's saved context", "cmd_clear", ("new",)),
    Command("model", "Show or pin this project's model (/model auto to unpin)", "cmd_model_command"),
    Command("setmodel", "Show or change the default models", "cmd_setmodel_command"),
    Command("models", "List the models", "cmd_models"),
    Command("agents", "List the agents", "cmd_agents"),
    Command("google", "Google connection status and missing permissions", "cmd_google_command"),
    Command("help", "How to use this bot", "cmd_help", ("start",)),
)
COMMAND_LOOKUP: dict[str, Command] = {n: c for c in COMMANDS for n in (c.name, *c.aliases)}


def help_text() -> str:
    lines = [HELP_INTRO, "", "**Commands**"]
    for c in COMMANDS:
        alias = f" (also {', '.join('/' + a for a in c.aliases)})" if c.aliases else ""
        lines.append(f"- `/{c.name}`{alias}: {c.description}")
    return "\n".join(lines)


HELP_TEXT = help_text()


def menu_commands() -> list[dict]:
    """The setMyCommands payload: primary names only, in table order."""
    return [{"command": c.name, "description": c.description[:256]} for c in COMMANDS][:100]


class Harness:
    def __init__(self, client: TelegramClient, chat_id: str, user_id: str = ""):
        self.client = client
        self.chat_id = chat_id
        self.user_id = user_id
        self.queues: dict[str, deque[Job]] = {}
        self.drainers: dict[str, asyncio.Task] = {}
        self.current: dict[str, Job] = {}
        self.slots = asyncio.Semaphore(max(1, config.MAX_PARALLEL_JOBS))
        self.awaiting_name = False
        self.background: set[asyncio.Task] = set()
        self.approvals: dict[str, asyncio.Future] = {}
        self.approval_meta: dict[str, tuple[str, int | None, str]] = {}  # id -> (cwd, message id, title)
        self.approval_server: asyncio.AbstractServer | None = None
        self.approval_token = secrets.token_hex(16)

    # ------------------------------------------------------------------ utils

    async def say(self, text: str, reply_to: int | None = None) -> None:
        try:
            await self.client.send(self.chat_id, text, reply_to=reply_to)
        except Exception as exc:  # noqa: BLE001
            log(f"[send failed] {exc}")

    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    def authorized(self, msg: dict) -> bool:
        chat_ok = str((msg.get("chat") or {}).get("id", "")) == self.chat_id
        user_ok = not self.user_id or str((msg.get("from") or {}).get("id", "")) == self.user_id
        return chat_ok and user_ok

    # --------------------------------------------------------------- commands

    def format_status(self) -> str:
        if not self.current and not any(self.queues.values()):
            return "Nothing running."
        lines = ["**Jobs**"]
        for pid, job in self.current.items():
            age = int(time.monotonic() - job.created)
            lines.append(f"- ⏳ **{job.project['name']}** · {age}s · {job.task[:60]}")
            for queued in self.queues.get(pid, []):
                lines.append(f"  - queued: {queued.task[:60]}")
        return "\n".join(lines)

    async def handle_command(self, text: str, msg_id: int | None) -> bool:
        """Handle a slash command from the COMMANDS table. Returns False when the text is not a known command."""
        cmd, _, arg = text.partition(" ")
        command = COMMAND_LOOKUP.get(cmd.lower().lstrip("/").split("@", 1)[0])
        if command is None:
            return False
        await getattr(self, command.handler)(arg.strip(), db.get_active_session(), msg_id)
        return True

    async def cmd_help(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.say(HELP_TEXT)

    async def cmd_create_command(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.cmd_create(arg)

    async def cmd_end(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        ended = db.end_active_session()
        await self.say(f"Deselected **{ended['name']}**. Your next request starts a temporary project." if ended else "No active project.")

    async def cmd_rename(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        if not active or not arg:
            await self.say("Usage: `/rename <new name>` (renames the active project).")
            return
        s = db.rename_session(active["id"], arg)
        await self.say(f"Renamed to **{s['name']}**.")

    async def cmd_keep(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        if not active:
            await self.say("No active project.")
            return
        db.promote_session(active["id"])
        await self.say(
            f"**{active['name']}** is now a permanent project. Its folder stays at {active['project_dir']}"
            f" (new `/create` projects go under {config.PROJECTS_ROOT})."
        )

    async def cmd_delete_command(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.cmd_delete(arg, active)

    async def cmd_model_command(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.cmd_model(arg, active)

    async def cmd_setmodel_command(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.cmd_setmodel(arg)

    async def cmd_google_command(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.cmd_google()

    async def cmd_history(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.cmd_context("/history", arg, active)

    async def cmd_forget(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.cmd_context("/forget", arg, active)

    async def cmd_clear(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.cmd_context("/clear", arg, active)

    async def cmd_status(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.say(self.format_status())

    async def cmd_cancel_command(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.cmd_cancel(arg, active)

    async def cmd_models(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.say(describe_models())

    async def cmd_agents(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        await self.say(describe_agents())

    # ------------------------------------------------------- project switching

    def job_summary(self, pid: str) -> str:
        queued = len(self.queues.get(pid, ()))
        running = pid in self.current
        if running and queued:
            return f"1 job running, {queued} queued"
        if running:
            return "1 job running"
        return f"{queued} queued" if queued else "no jobs running"

    def project_card(self, s: dict, head: str) -> str:
        model = s.get("pinned_model") or "auto"
        tags = " (temporary)" if s.get("is_temp") else ""
        return f"{head} **{s['name']}** (`{s['id']}`){tags}\nFolder: {s['project_dir']}\nModel: {model} · {self.job_summary(s['id'])}"

    def project_buttons(self, sessions: list[dict]) -> list[list[tuple[str, str]]]:
        """Two buttons per row; ✅ active, ⏳ running, 🕓 temporary, 📦 archived. callback_data 'sw:<id>' (< 64 bytes)."""
        buttons = []
        for s in sessions[:40]:
            mark = "✅ " if s.get("is_active") else "⏳ " if s["id"] in self.current else ""
            tail = " 📦" if s.get("archived") else " 🕓" if s.get("is_temp") else ""
            label = f"{mark}{s['name'][:28]}{tail}"
            buttons.append((label, f"sw:{s['id']}"[:64]))
        return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]

    async def show_project_buttons(self, text: str, include_archived: bool = False, sessions: list[dict] | None = None) -> None:
        if sessions is None:
            sessions = db.list_sessions(include_archived=include_archived)
        if not sessions:
            await self.say(f"{text}\nNo projects yet. Just send a request and I'll start one.".strip())
            return
        await self.ask(text, self.project_buttons(sessions))

    async def cmd_projects(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        show_all = arg.lower() in ("all", "archived")
        head = "**Projects**" + (" (including archived)" if show_all else "") + ". Tap one to switch."
        legend = "✅ active · ⏳ running · 🕓 temporary" + (" · 📦 archived" if show_all else "")
        await self.show_project_buttons(f"{head}\n{legend}", include_archived=show_all)

    @staticmethod
    def match_projects(query: str, sessions: list[dict]) -> list[dict]:
        """Exact id, exact name, unique prefix (name or id), then substring of the name. Several hits = ambiguous."""
        q = query.strip().lower()
        if not q:
            return []
        for rule in (
            lambda s: s["id"].lower() == q,
            lambda s: s["name"].lower() == q,
            lambda s: s["name"].lower().startswith(q) or s["id"].lower().startswith(q),
            lambda s: q in s["name"].lower(),
        ):
            hits = [s for s in sessions if rule(s)]
            if hits:
                return hits
        return []

    async def switch_to(self, pid: str) -> str:
        s = db.select_session(pid) if db.get_session(pid) else None
        if not s:
            return "That project no longer exists."
        return self.project_card(db.get_session(s["id"]) or s, "Switched to")

    async def cmd_switch(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        if not arg:
            await self.show_project_buttons("Which project? Tap one to switch.")
            return
        hits = self.match_projects(arg, db.list_sessions(include_archived=True))
        if len(hits) == 1:
            await self.say(await self.switch_to(hits[0]["id"]))
        elif hits:
            await self.show_project_buttons(f"Several projects match `{arg}`. Tap the one you mean.", sessions=hits)
        else:
            await self.show_project_buttons(f"No project matches `{arg}`. Tap one to switch.")

    async def cmd_current(self, arg: str, active: dict | None, msg_id: int | None) -> None:
        if not active:
            await self.say("No active project. Your next request starts a temporary one; `/switch` picks one.")
            return
        await self.say(self.project_card(active, "Active:"))

    def handle_switch_choice(self, pid: str) -> tuple[str, str]:
        if not db.get_session(pid):
            return "Not found", "That project no longer exists."
        s = db.select_session(pid)
        return f"Switched to {s['name']}"[:180], self.project_card(db.get_session(pid) or s, "Switched to")

    async def cmd_google(self) -> None:
        info = google_auth.status()
        login_hint = "Log in on the PC: `python -m harness.google_auth login` (setup: docs/GOOGLE_SETUP.md)."
        if not info["logged_in"]:
            await self.say(f"Google is **not connected**.\n{login_hint}")
            return
        scopes = ", ".join(google_auth.short_scope(s) for s in info["scopes"]) or "unknown"
        missing = [google_auth.short_scope(s) for s in google_auth.SCOPES if info["scopes"] and s not in info["scopes"]]
        if missing:
            scopes += f"\n⚠️ Missing: {', '.join(missing)}. Sign in again on the PC to add them: `python -m harness.google_auth login`"
        try:  # network call: keep it off the event loop and short
            email = await asyncio.wait_for(asyncio.to_thread(google_tools.account_email), 8)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001 - status must never fail the command
            email = None
        who = f"**{email}**" if email else "(account address unavailable; the token may have expired)"
        extra = "" if email else f"\nIf it stopped working: {login_hint}"
        await self.say(
            f"Google is **connected** as {who}.\nScopes: {scopes}\n"
            f"Writes (send mail, create/update events, create files) need your Allow tap; limit {google_tools.max_writes_per_hour()}/hour.{extra}"
        )

    async def cmd_delete(self, arg: str, active: dict | None) -> None:
        target = db.find_session(arg) if arg else active
        if not target:
            await self.say(f"Project `{arg}` not found." if arg else "No active project. Use `/delete <name|id>`.")
            return
        if self.project_busy(target["id"]):
            await self.say("That project has a running or queued job. `/cancel all` it first, then `/delete` again.")
            return
        count = db.count_messages(target["id"])
        pid = target["id"]
        await self.ask(
            f"🗑 Delete project **{target['name']}** (`{pid}`)?\n"
            f"It has {count} saved context turn(s). Files in {target['project_dir']} are never touched.",
            [[("🗑 Delete…", f"del:{pid}:d"), ("📦 Archive (keep context)", f"del:{pid}:a")], [("Cancel", f"del:{pid}:c")]],
        )

    async def cmd_model(self, arg: str, active: dict | None) -> None:
        if not active:
            await self.say("No active project. `/switch` to one first, or say `use opus` etc. inside a message for a one-off choice.")
            return
        choice = arg.strip().lower()
        if not choice:
            pin = active.get("pinned_model")
            state = f"pinned to `{pin}`" if pin else "**auto** (the router picks per request)"
            await self.say(f"**{active['name']}** is {state}.\n\n{describe_models()}")
            return
        if choice in {"auto", "default", "off"}:
            db.set_pinned_model(active["id"], None)
            await self.say(f"**{active['name']}** is back on **auto** routing.")
            return
        if not router.extract_prompt_override(f"use {choice}", list(workers.load_agent_registry())):
            await self.say(f"Unknown model `{choice}`.\n\n{describe_models()}")
            return
        db.set_pinned_model(active["id"], choice)
        await self.say(
            f"**{active['name']}** now always uses `{choice}`. If it hits a usage limit or fails, I'll warn you and fall back "
            "to the next safest option. `/model auto` undoes this."
        )

    async def cmd_setmodel(self, arg: str) -> None:
        parts = arg.split()
        keys = router.MODEL_SETTING_DEFAULTS
        if len(parts) != 2:
            current = router.model_settings()
            lines = ["**Default models** (used by auto routing)"]
            lines += [f"- `{k}`: `{current[k]}`" + ("" if current[k] == keys[k] else f" (default `{keys[k]}`)") for k in keys]
            lines.append("\nChange: `/setmodel <key> <model id>` · restore: `/setmodel <key> reset`")
            await self.say("\n".join(lines))
            return
        key, value = parts[0].lower(), parts[1]
        if key not in keys:
            await self.say(f"Unknown key `{key}`. Keys: {', '.join(f'`{k}`' for k in keys)}.")
            return
        problem = None if value.lower() == "reset" else router.validate_model_setting(key, value)
        if problem:
            await self.say(f"Not changed: {problem}")
            return
        if value.lower() == "reset":
            db.set_setting(f"model.{key}", None)
            value = keys[key]
        else:
            db.set_setting(f"model.{key}", value)
        router.apply_local_model_setting()
        await self.say(f"`{key}` is now `{value}`.")

    async def ask(self, text: str, buttons: list[list[tuple[str, str]]]) -> int | None:
        try:
            return await self.client.send_buttons(self.chat_id, text, buttons)
        except Exception as exc:  # noqa: BLE001
            log(f"[send failed] {exc}")
            return None

    def project_busy(self, pid: str) -> bool:
        return pid in self.current or bool(self.queues.get(pid))

    def is_busy_name(self, ident: str) -> bool:
        s = db.find_session(ident) if ident else None
        return bool(s and s["id"] in self.current)

    async def cmd_create(self, arg: str) -> None:
        if not arg:
            self.awaiting_name = True
            await self.say("Name for the new project?")
            return
        self.awaiting_name = False
        name, folder = arg, None
        match = re.match(r"^(\S+)\s+(.+)$", arg)
        if match and re.match(r"^(?:[A-Za-z]:\\|/)", match.group(2)):
            name, folder = match.group(1), Path(match.group(2).strip())
        if folder is None:
            folder, problem = project_folder_for(name)
            if folder is None:
                await self.say(problem)
                return
            folder.mkdir(parents=True, exist_ok=True)
        if not folder.is_dir():
            await self.say(f"Folder not found: {folder}")
            return
        if not engine.is_within_allowed_root(folder):
            await self.say(f"{folder} is outside {config.ALLOWED_ROOT}. Agents there run without write/Bash approval.")
        s = db.create_session(name, str(folder), activate=True)
        await self.say(f"Created and selected **{s['name']}** (`{s['id']}`) in {folder}.")

    async def cmd_context(self, cmd: str, arg: str, active: dict | None) -> None:
        if not active:
            await self.say("No active project. `/switch` to one first.")
            return
        if cmd == "/history":
            msgs = db.get_messages(active["id"], limit=50)
            if not msgs:
                await self.say(f"**{active['name']}** has no history yet.")
                return
            lines = [f"**{active['name']}** history"]
            lines += [f"{i}. [{m['provider']}/{m['model']}] {m['prompt'][:80]}" for i, m in enumerate(msgs, 1)]
            lines.append("\n`/forget <n>` removes one turn, `/clear` removes all.")
            await self.say("\n".join(lines))
        elif cmd == "/forget":
            if not arg.isdigit():
                await self.say("Usage: `/forget <n>` (see `/history`).")
            else:
                ok = db.delete_message_by_position(active["id"], int(arg))
                await self.say(f"Forgot turn {arg}." if ok else f"Turn {arg} not found.")
        else:
            count = db.clear_session_messages(active["id"])
            await self.say(f"Cleared {count} turns from **{active['name']}**. Agents start fresh here.")

    async def cmd_cancel(self, arg: str, active: dict | None) -> None:
        clear_queue = arg.lower() == "all"
        target = active if (not arg or clear_queue) else db.find_session(arg)
        if not target and len(self.current) == 1:
            target = next(iter(self.current.values())).project
        if not target or target["id"] not in self.current:
            await self.say("Nothing running there. `/status` shows all jobs.")
            return
        if clear_queue:
            self.queues.get(target["id"], deque()).clear()
        job = self.current[target["id"]]
        if job.runner and not job.finishing:
            job.runner.cancel()

    # ------------------------------------------------------------------ jobs

    async def handle_message(self, msg: dict) -> None:
        text = (msg.get("text") or msg.get("caption") or "").strip()
        msg_id = msg.get("message_id")
        if not text:
            return
        log(f"[telegram <-] {text[:200]}")

        if text.startswith("/") and await self.handle_command(text, msg_id):
            return
        if self.awaiting_name and not text.startswith("/"):
            await self.cmd_create(text)
            return

        resolution = await asyncio.to_thread(engine.resolve_project, text)
        if resolution.error:
            await self.say(resolution.error, reply_to=msg_id)
            return
        if resolution.notice:
            await self.say(resolution.notice, reply_to=msg_id)
        if resolution.created_temp:
            self.spawn(self.name_temp_project(resolution.project, resolution.task))
        await self.enqueue(Job(resolution.project, resolution.task, msg_id))

    async def name_temp_project(self, project: dict, task: str) -> None:
        renamed = await engine.auto_name_project(project, task)
        if renamed:
            # Keep queued/running jobs showing the new name.
            for job in [self.current.get(project["id"]), *self.queues.get(project["id"], [])]:
                if job:
                    job.project = {**job.project, "name": renamed["name"]}
            await self.say(f"Named the temporary project **{renamed['name']}** (`{renamed['id']}`).")

    async def enqueue(self, job: Job) -> None:
        pid = job.project["id"]
        queue = self.queues.setdefault(pid, deque())
        queue.append(job)
        if pid in self.current:
            running = self.current[pid]
            try:
                await self.client.send_buttons(
                    self.chat_id,
                    f"Queued in **{job.project['name']}** (position {len(queue)}) behind: {running.task[:80]}\n"
                    "Stop the current job and add your new message to its context, or let it finish first?",
                    [[("⏹ Interrupt & combine", f"q:{job.id}:i")], [("Keep queued", f"q:{job.id}:k"), ("Drop it", f"q:{job.id}:d")]],
                    reply_to=job.reply_to,
                )
            except Exception as exc:  # noqa: BLE001
                log(f"[send failed] {exc}")
        drainer = self.drainers.get(pid)
        if drainer is None or drainer.done():
            self.drainers[pid] = asyncio.create_task(self.drain(pid))

    async def drain(self, pid: str) -> None:
        queue = self.queues[pid]
        while queue:
            job = queue.popleft()
            self.current[pid] = job
            try:
                async with self.slots:
                    job.runner = asyncio.create_task(self.run_job(job))
                    await asyncio.wait([job.runner])
            finally:
                self.current.pop(pid, None)
                self.deny_approvals_for(job.project["project_dir"])

    async def run_job(self, job: Job) -> None:
        name = job.project["name"]
        live = LiveMessage(self.client, self.chat_id, f"⏳ **{name}**", interval=config.LIVE_EDIT_INTERVAL_S, reply_to=job.reply_to)
        try:
            await live.start()
        except Exception as exc:  # noqa: BLE001 - still run the job without a live message
            log(f"[live message failed] {exc}")

        def on_event(event: workers.Event) -> None:
            if event.kind == "text":
                job.partial.append(event.text)
                live.add_text(event.text)
            elif event.kind == "warning":
                live.add_activity(event.text)
                self.spawn(self.say(event.text, reply_to=job.reply_to))
            elif event.kind == "tool":
                live.add_activity(f"🔧 {event.text}")
            elif event.kind == "status":
                live.add_activity(event.text)
                job.provider = event.data.get("provider", job.provider)
                if event.data.get("route"):
                    live.set_header(f"⏳ **{job.project['name']}** · {event.data['route']}")
            log(f"[{name}] {event.kind}: {event.text[:160]}")

        try:
            result = await engine.run_turn(job.project, job.task, emit=on_event)
            job.finishing = True
        except asyncio.CancelledError:
            if job.interrupted:
                await live.finish(f"⏹ **{job.project['name']}** · interrupted")
                partial = "".join(job.partial).strip()
                if partial:
                    # Keep what the agent had produced so the combined request sees it as context.
                    db.append_message(
                        job.project["id"], job.provider, "interrupted", job.task, f"{partial}\n\n[interrupted by the user before finishing]"
                    )
                await self.say("Interrupted. Running your new message with the earlier request as context.")
                return
            await live.finish(f"🛑 **{job.project['name']}** · cancelled")
            await self.say("Stopped.", reply_to=job.reply_to)
            return
        except Exception as exc:  # noqa: BLE001 - report every failure to the chat
            await live.finish(f"❌ **{job.project['name']}** · failed")
            await self.say(f"❌ **{job.project['name']}** failed: {str(exc)[:1500]}", reply_to=job.reply_to)
            return

        cost = f" · ${result.cost_usd:.3f}" if result.cost_usd else ""
        via = f" (after {', '.join(result.fallbacks_used)} failed)" if result.fallbacks_used else ""
        meta = f"{result.provider}/{result.model}{via} · {int(result.elapsed_s)}s{cost}"
        await live.finish(f"✅ **{job.project['name']}** · {meta}")
        await self.say(f"**{job.project['name']}** · {meta}\n\n{result.text}", reply_to=job.reply_to)

    # ------------------------------------------------------------ approvals

    async def start_approval_server(self) -> None:
        """Local HTTP endpoint that agent hooks call to ask you for permission."""
        self.approval_server = await asyncio.start_server(self._serve_approval, "127.0.0.1", 0)
        port = self.approval_server.sockets[0].getsockname()[1]
        os.environ["HARNESS_APPROVAL_URL"] = f"http://127.0.0.1:{port}/approve"
        os.environ["HARNESS_APPROVAL_TOKEN"] = self.approval_token

    async def _serve_approval(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        allow = False
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            match = re.search(rb"content-length:\s*(\d+)", head, re.I)
            length = int(match.group(1)) if match else 0
            if length > 100_000:
                raise ValueError("too large")
            body = json.loads(await asyncio.wait_for(reader.readexactly(length), 10))
            if secrets.compare_digest(str(body.get("token", "")), self.approval_token):
                allow = await self.request_approval(
                    str(body.get("title", "Action"))[:200], str(body.get("detail", "")), str(body.get("cwd", "")), int(body.get("timeout") or approvals.APPROVAL_TIMEOUT_S)
                )
        except Exception as exc:  # noqa: BLE001 - malformed request: deny
            log(f"[approval] {type(exc).__name__}: {exc}")
        try:
            data = json.dumps({"allow": allow}).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data)
            await writer.drain()
            writer.close()
        except Exception:  # noqa: BLE001
            pass

    async def request_approval(self, title: str, detail: str, cwd: str, timeout_s: int) -> bool:
        """Show Allow/Deny buttons and wait. No answer in time means deny."""
        if cwd and not self.job_running_in(cwd):
            return False  # the job that wanted this is gone (cancelled or finished): never act for it
        approval_id = uuid.uuid4().hex[:8]
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.approvals[approval_id] = future
        where = f"\nProject folder: {cwd}" if cwd else ""
        text = f"🔐 **Approval needed:** {title}\n\n```\n{detail.replace('```', chr(39) * 3)[:1500]}\n```{where}\n{APPROVAL_FOOTER}"
        msg_id = await self.ask(text, [[("✅ Allow", f"ap:{approval_id}:y"), ("⛔ Deny", f"ap:{approval_id}:n")]])
        self.approval_meta[approval_id] = (cwd, msg_id, title)
        try:
            allowed = await asyncio.wait_for(future, timeout_s)
        except asyncio.TimeoutError:
            allowed = False
            if msg_id:
                await self.edit_quiet(msg_id, f"⌛ **{title}**: no answer in time, denied.")
        finally:
            self.approvals.pop(approval_id, None)
            self.approval_meta.pop(approval_id, None)
        return allowed

    @staticmethod
    def _inside(cwd: str, folder: str) -> bool:
        a, b = cwd.replace("\\", "/").rstrip("/").lower(), folder.replace("\\", "/").rstrip("/").lower()
        return a == b or a.startswith(b + "/")

    def job_running_in(self, cwd: str) -> bool:
        return any(self._inside(cwd, job.project["project_dir"]) for job in self.current.values())

    def deny_approvals_for(self, project_dir: str) -> None:
        """A job ended: any Allow/Deny still pending for it is answered Deny and its buttons are removed."""
        for approval_id, (cwd, msg_id, title) in list(self.approval_meta.items()):
            future = self.approvals.get(approval_id)
            if cwd and future and not future.done() and self._inside(cwd, project_dir):
                future.set_result(False)
                self.spawn(self.edit_quiet(msg_id, f"⛔ **{title}**: denied because the job ended."))

    async def edit_quiet(self, msg_id: int | None, text: str) -> None:
        if not msg_id:
            return
        try:
            await self.client.edit(self.chat_id, msg_id, text)  # editing without a keyboard removes the buttons
        except Exception as exc:  # noqa: BLE001
            log(f"[edit failed] {exc}")

    async def handle_callback(self, cb: dict) -> None:
        message = cb.get("message") or {}
        if not self.authorized({"chat": message.get("chat"), "from": cb.get("from")}):
            return
        msg_id = message.get("message_id")
        kind, _, rest = (cb.get("data") or "").partition(":")
        ident, _, action = rest.partition(":")
        toast, final = "", None
        if kind == "ap":
            future = self.approvals.get(ident)
            if future is None or future.done():
                toast, final = "Expired", "⌛ This request already ended."
            else:
                future.set_result(action == "y")
                toast = final = "✅ Allowed" if action == "y" else "⛔ Denied"
        elif kind == "q":
            toast, final = self.handle_queue_choice(ident, action)
        elif kind == "del":
            toast, final = await self.handle_delete_choice(ident, action, msg_id)
        elif kind == "delw":
            toast, final = await self.handle_wipe_choice(ident, action)
        elif kind == "sw":
            toast, final = self.handle_switch_choice(ident)
        await self.client.answer_callback(cb.get("id", ""), toast)
        if final:
            await self.edit_quiet(msg_id, final)

    def find_queued(self, job_id: str) -> tuple[str, Job] | None:
        for pid, queue in self.queues.items():
            for job in queue:
                if job.id == job_id:
                    return pid, job
        return None

    def handle_queue_choice(self, job_id: str, action: str) -> tuple[str, str]:
        found = self.find_queued(job_id)
        if not found:
            return "Already started", "That message already started running."
        pid, job = found
        queue = self.queues[pid]
        if action == "d":
            queue.remove(job)
            return "Dropped", "🗑 Dropped the queued message."
        if action == "k":
            return "Kept", f"⏳ Queued in **{job.project['name']}**; it runs after the current job."
        running = self.current.get(pid)
        if running is None or running.runner is None or running.finishing:
            return "Nothing to interrupt", "The previous job just finished; your message runs next."
        if running.interrupted:
            return "Already interrupting", "⏹ Already interrupting the current job."
        queue.remove(job)
        queue.appendleft(job)
        job.task = (
            f"{job.task}\n\n[Context: your previous task was interrupted by this message: \"{running.task[:400]}\". "
            "Keep that unfinished work in mind and combine it with this new instruction where relevant.]"
        )
        running.interrupted = True
        running.runner.cancel()
        return "Interrupting", "⏹ Interrupting the current job and combining it with your new message."

    async def handle_delete_choice(self, pid: str, action: str, msg_id: int | None) -> tuple[str, str | None]:
        project = db.get_session(pid)
        if not project:
            return "Not found", "That project no longer exists."
        if self.project_busy(pid):
            return "Busy", "That project has a running or queued job. `/cancel all` it first, then `/delete` again."
        if action == "c":
            return "Cancelled", "Cancelled. Nothing was deleted."
        if action == "a":
            db.archive_session(pid)
            return "Archived", f"📦 Archived **{project['name']}**. Its context is kept; `/switch {project['id']}` restores it."
        count = db.count_messages(pid)
        await self.ask(
            f"⚠️ Also wipe the saved context of **{project['name']}** from SQLite?\n"
            f"That removes {count} turn(s) and the Claude session link for good.",
            [[("🗑 Yes, wipe everything", f"delw:{pid}:y")], [("No, archive instead", f"delw:{pid}:n"), ("Cancel", f"delw:{pid}:c")]],
        )
        return "Asking…", f"Delete **{project['name']}**: waiting for your answer on its saved context."

    async def handle_wipe_choice(self, pid: str, action: str) -> tuple[str, str | None]:
        project = db.get_session(pid)
        if not project:
            return "Not found", "That project no longer exists."
        if self.project_busy(pid):
            return "Busy", "That project has a running or queued job. `/cancel all` it first."
        if action == "y":
            db.clear_session_messages(pid)
            db.delete_session(pid)
            return "Deleted", f"🗑 Deleted **{project['name']}** and wiped its saved context. Files on disk were not touched."
        if action == "n":
            db.archive_session(pid)
            return "Archived", f"📦 Archived **{project['name']}** instead. Context kept; `/switch {project['id']}` restores it."
        return "Cancelled", "Cancelled. Nothing was deleted."

    # ------------------------------------------------------------------ loop

    async def guarded_callback(self, cb: dict) -> None:
        try:
            await self.handle_callback(cb)
        except Exception as exc:  # noqa: BLE001
            log(f"[callback error] {type(exc).__name__}: {exc}")

    async def sync_commands(self) -> int:
        """Make Telegram's menu list exactly COMMANDS. Never raises: a failure is logged and startup goes on."""
        scopes = [{"type": "all_private_chats"}, {"type": "chat", "chat_id": self.chat_id}]
        for scope in scopes:  # more specific stale lists (BotFather/OpenClaw) would override the default one
            try:
                await self.client.call("deleteMyCommands", {"scope": scope, "language_code": ""}, retries=1)
            except Exception as exc:  # noqa: BLE001
                log(f"[commands] deleteMyCommands {scope['type']} failed: {exc}")
        count = 0
        try:
            commands = menu_commands()
            await self.client.call("setMyCommands", {"commands": commands, "scope": {"type": "default"}, "language_code": ""}, retries=1)
            count = len(commands)
            log(f"[commands] registered {count} bot commands in the Telegram menu")
        except Exception as exc:  # noqa: BLE001
            log(f"[commands] setMyCommands failed: {exc}")
        try:
            await self.client.call("setChatMenuButton", {"chat_id": self.chat_id, "menu_button": {"type": "commands"}}, retries=1)
        except Exception as exc:  # noqa: BLE001
            log(f"[commands] setChatMenuButton failed: {exc}")
        return count

    async def run(self) -> None:
        if self.approval_server is None:
            await self.start_approval_server()
        await self.sync_commands()
        offset = read_offset()
        backoff = 1.0
        while True:
            try:
                res = await self.client.call("getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]}, timeout=35, retries=0)
                backoff = 1.0
            except TelegramError as exc:
                if exc.code == 409:
                    log("[telegram] 409 Conflict: another process is polling this bot token (OpenClaw gateway?). Stop it.")
                else:
                    log(f"[telegram] {exc}")
                await asyncio.sleep(min(backoff := backoff * 2, 30))
                continue
            except Exception as exc:  # noqa: BLE001 - network blips
                log(f"[telegram network] {type(exc).__name__}: {exc}")
                await asyncio.sleep(min(backoff := backoff * 2, 30))
                continue
            for update in res.get("result", []):
                offset = update["update_id"] + 1
                write_offset(offset)
                if update.get("callback_query"):
                    self.spawn(self.guarded_callback(update["callback_query"]))
                    continue
                msg = update.get("message") or {}
                if not self.authorized(msg):
                    continue
                try:
                    await self.handle_message(msg)
                except Exception as exc:  # noqa: BLE001 - one bad message must not stop the bot
                    log(f"[handler error] {type(exc).__name__}: {exc}")
                    await self.say(f"Error: {exc}")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def log(line: str) -> None:
    print(time.strftime("%H:%M:%S"), line, flush=True)


def read_offset() -> int:
    try:
        return int(OFFSET_FILE.read_text().strip())
    except (OSError, ValueError):
        return 0


def write_offset(offset: int) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    OFFSET_FILE.write_text(str(offset))


def describe_models() -> str:
    m = router.model_settings()
    return (
        "**Models** (default routing is automatic)\n"
        f"- Local (Ollama): `{m['local']}` for routing, naming and offline Q&A\n"
        f"- Claude Code: `haiku`=`{m['light']}` (light), `sonnet`=`{m['standard']}` (implementation), `opus`=`{m['heavy']}` (reviews and audits)\n"
        f"- Antigravity: `flash-lite`=`{m['gemini-light']}` (light), `hydrogen`=`{m['gemini']}` (implementation, Claude-limit fallback)\n\n"
        "`/model <name>` pins this project, `/setmodel` changes the defaults, `use <model>` in a message is a one-off."
    )


def describe_agents() -> str:
    lines = ["**Agents**", "- `claude`, `antigravity`, `local` (built in)"]
    for name, spec in workers.load_agent_registry().items():
        lines.append(f"- `{name}`: {spec.get('description', ' '.join(spec['cmd'][:2]))}")
    lines.append(f"\nAdd more in `{config.AGENTS_FILE.name}` (see agents.example.json). Say `use <agent>` to pick one.")
    return "\n".join(lines)


async def warm_local_model() -> None:
    """Load the router model into memory so the first message is not slowed by a cold start."""
    try:
        await asyncio.to_thread(router.llm_route, "warm up")
    except Exception:  # noqa: BLE001
        pass


async def amain() -> int:
    if not config.TELEGRAM_BOT_TOKEN or not config.TELEGRAM_CHAT_ID:
        print("Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env", file=sys.stderr)
        return 1
    db.init_db()
    router.apply_local_model_setting()
    removed = engine.prune_stale_temp_projects(int(os.environ.get("TEMP_PROJECT_TTL_DAYS", "0") or 0))
    if removed:
        log(f"Pruned stale temporary projects: {', '.join(removed)}")
    harness = Harness(TelegramClient(config.TELEGRAM_BOT_TOKEN), config.TELEGRAM_CHAT_ID, config.TELEGRAM_USER_ID)
    asyncio.create_task(warm_local_model())
    log(f"Harness listening (chat {config.TELEGRAM_CHAT_ID}, workspace {config.ALLOWED_ROOT}, max {config.MAX_PARALLEL_JOBS} parallel jobs)")
    await harness.run()
    return 0


def main() -> int:
    try:
        return asyncio.run(amain())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
