"""Telegram front door for every local agent: one chat, many projects, live progress.

- Never blocks: commands answer instantly while agent jobs run in the background.
- One job at a time per project (later messages queue), different projects run in parallel.
- Each job streams progress into one live message; the answer arrives as a new message.
- Messages with no project go to a new temporary project that the local LLM names.
"""

import asyncio
import os
import re
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import config
import db
import engine
import router
import workers
from telegram_api import LiveMessage, TelegramClient, TelegramError

STATE_DIR = config.BASE_DIR / ".harness"
OFFSET_FILE = STATE_DIR / "telegram_offset"

HELP_TEXT = """**One chat for all your agents.** Just type a request.

**Projects** (each keeps its own context and folder)
- No project selected? I start a temporary one, name it, and tell you.
- `#name your request` sends one message to another project.
- Mention a path under your workspace and I switch to that folder's project.
- `/projects` list · `/use <name|id>` switch · `/create <name> [folder]` new
- `/rename <name>` · `/keep` make a temp project permanent · `/end` deselect · `/delete <name|id>`

**Jobs**
- `/status` running and queued jobs · `/cancel` stop the current job · `/cancel all` also clear the queue

**Context**
- `/history` · `/forget <n>` · `/clear` (alias `/new`) wipes this project's context

**Agents**
- Say `use opus`, `use sonnet`, `use haiku`, `use local`, `use hydrogen`, `use flash-lite`, `use claude`, `use antigravity`, or the name of any agent from `/agents`.
- `/models` · `/agents` · `/help`"""


@dataclass
class Job:
    project: dict
    task: str
    reply_to: int | None
    created: float = field(default_factory=time.monotonic)
    runner: asyncio.Task | None = None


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

    def format_projects(self) -> str:
        sessions = db.list_sessions()
        if not sessions:
            return "No projects yet. Just send a request and I'll start one."
        lines = ["**Projects**"]
        for s in sessions[:30]:
            tags = []
            if s["is_active"]:
                tags.append("active")
            if s["is_temp"]:
                tags.append("temp")
            if s["id"] in self.current:
                tags.append("running")
            suffix = f" ({', '.join(tags)})" if tags else ""
            lines.append(f"- `{s['id']}` **{s['name']}**{suffix}")
        return "\n".join(lines)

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
        """Handle a slash command. Returns False when the text is not a known command."""
        cmd, _, arg = text.partition(" ")
        cmd = cmd.lower().split("@", 1)[0]
        arg = arg.strip()
        active = db.get_active_session()

        if cmd in {"/start", "/help"}:
            await self.say(HELP_TEXT)
        elif cmd in {"/projects", "/chats", "/list", "/sessions"}:
            await self.say(self.format_projects())
        elif cmd in {"/use", "/select"}:
            s = db.select_session(arg) if arg else None
            await self.say(f"Switched to **{s['name']}** (`{s['id']}`)." if s else f"Project `{arg}` not found.\n\n{self.format_projects()}")
        elif cmd in {"/create", "/newproject"}:
            await self.cmd_create(arg)
        elif cmd in {"/end", "/close"}:
            ended = db.end_active_session()
            await self.say(f"Deselected **{ended['name']}**. Your next request starts a temporary project." if ended else "No active project.")
        elif cmd == "/rename":
            if not active or not arg:
                await self.say("Usage: `/rename <new name>` (renames the active project).")
            else:
                s = db.rename_session(active["id"], arg)
                await self.say(f"Renamed to **{s['name']}**.")
        elif cmd == "/keep":
            if not active:
                await self.say("No active project.")
            else:
                db.promote_session(active["id"])
                await self.say(f"**{active['name']}** is now a permanent project. Its folder stays at {active['project_dir']}.")
        elif cmd == "/delete":
            if self.is_busy_name(arg):
                await self.say("That project has a running job. `/cancel` it first.")
            else:
                removed = db.delete_session(arg) if arg else None
                await self.say(f"Deleted **{removed['name']}** and its history (files on disk were not touched)." if removed else f"Project `{arg}` not found.")
        elif cmd in {"/history", "/forget", "/clear", "/new"}:
            await self.cmd_context(cmd, arg, active)
        elif cmd == "/status":
            await self.say(self.format_status())
        elif cmd in {"/cancel", "/stop"}:
            await self.cmd_cancel(arg, active)
        elif cmd == "/models":
            await self.say(describe_models())
        elif cmd == "/agents":
            await self.say(describe_agents())
        else:
            return False
        return True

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
            guess = config.ALLOWED_ROOT / name
            folder = guess if guess.is_dir() else config.DEFAULT_PROJECT_DIR
        if not folder.is_dir():
            await self.say(f"Folder not found: {folder}")
            return
        if not engine.is_within_allowed_root(folder):
            await self.say(f"{folder} is outside {config.ALLOWED_ROOT}. Agents there run without write/Bash approval.")
        s = db.create_session(name, str(folder), activate=True)
        await self.say(f"Created and selected **{s['name']}** (`{s['id']}`) in {folder}.")

    async def cmd_context(self, cmd: str, arg: str, active: dict | None) -> None:
        if not active:
            await self.say("No active project. `/use` one first.")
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
        if job.runner:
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
            await self.say(
                f"Queued in **{job.project['name']}** (position {len(queue)}). `/cancel` stops the current job.",
                reply_to=job.reply_to,
            )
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

    async def run_job(self, job: Job) -> None:
        name = job.project["name"]
        live = LiveMessage(self.client, self.chat_id, f"⏳ **{name}**", interval=config.LIVE_EDIT_INTERVAL_S, reply_to=job.reply_to)
        try:
            await live.start()
        except Exception as exc:  # noqa: BLE001 - still run the job without a live message
            log(f"[live message failed] {exc}")

        def on_event(event: workers.Event) -> None:
            if event.kind == "text":
                live.add_text(event.text)
            elif event.kind == "tool":
                live.add_activity(f"🔧 {event.text}")
            elif event.kind == "status":
                live.add_activity(event.text)
                if event.data.get("route"):
                    live.set_header(f"⏳ **{job.project['name']}** · {event.data['route']}")
            log(f"[{name}] {event.kind}: {event.text[:160]}")

        try:
            result = await engine.run_turn(job.project, job.task, emit=on_event)
        except asyncio.CancelledError:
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

    # ------------------------------------------------------------------ loop

    async def run(self) -> None:
        offset = read_offset()
        backoff = 1.0
        while True:
            try:
                res = await self.client.call("getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message"]}, timeout=35, retries=0)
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
    return (
        "**Models**\n"
        f"- Local (Ollama): `{config.LOCAL_MODEL}` for routing, naming and offline Q&A\n"
        "- Claude Code: `haiku` (light), `sonnet` (implementation), `opus` (reviews and audits)\n"
        f"- Antigravity: `{config.GEMINI_LIGHT_MODEL}` (light), `{config.GEMINI_HYDROGEN_MODEL}` (implementation, Claude-limit fallback)\n\n"
        "Say `use <model>` in any message to pick one."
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
