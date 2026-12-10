"""3-tier local-LLM orchestrator routing across Ollama, Claude Code, and Antigravity."""

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from critical_notify import is_critical_action, send_alert
from local_tools import TOOL_SCHEMAS, execute_local_tool


def load_dotenv(env_path: Path) -> None:
    """Load key=value pairs from a .env file into os.environ without overwriting existing vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv(Path(__file__).resolve().parent / ".env")

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434/api/chat")
DEFAULT_LOCAL_MODEL = os.environ.get("LOCAL_ROUTER_MODEL", "qwen2.5-coder:7b")

GEMINI_LIGHT_MODEL = os.environ.get("GEMINI_LIGHT_MODEL", "gemini-3.5-flash-lite")
GEMINI_HYDROGEN_MODEL = os.environ.get("GEMINI_HYDROGEN_MODEL", "gemini-4-hydrogen")

# Tier -> (default_provider, claude_model_alias, gemini_fallback_model)
TIER_POLICY: dict[str, tuple[str, str, str]] = {
    "light": ("claude", "haiku", GEMINI_LIGHT_MODEL),
    "standard": ("claude", "sonnet", GEMINI_HYDROGEN_MODEL),
    "heavy": ("claude", "opus", GEMINI_HYDROGEN_MODEL),
}

ROUTER_SYSTEM_PROMPT = """You are a cost-aware 3-tier task router. Classify the user's request and return ONLY valid JSON:
{"tier": "light" | "standard" | "heavy", "provider": "local" | "claude" | "antigravity", "reason": "<short reason>"}

CRITICAL: "local" is ONLY for pure offline Q&A or simple text generation with NO tools, files, directories, commands, or web access.
Any task involving creating/reading/editing files or folders, running commands, web search, or URLs MUST use "claude" or "antigravity", NEVER "local".

Tier rules (strictly use the lightest tier that fits):
- "light": Pure Q&A ("local"), OR summarizing/creating/reading files or folders, web search, setup guides ("claude" Haiku / "antigravity" Flash-Lite).
  - NEVER pick "heavy" or "standard" for summarizing, text generation, web search, or simple directory/file tasks.
- "standard": ALL implementation tasks — writing features, coding, bug fixes, writing tests, or routine refactors.
  - Use provider "claude" (Sonnet) or "antigravity" (Gemini Hydrogen).
- "heavy": ONLY heavy architecture/design reviews, security auditing, implementation reviews, and design improvement proposals.
  - NEVER pick "heavy" (Claude Opus) for implementation tasks; implementation ALWAYS goes to "standard" (Sonnet / Gemini Hydrogen).
"""

NEEDS_ACTION_PATTERN = re.compile(
    r"(?:\b(?:file|files|folder|directory|dir|repo|repository|codebase|project|workspace|create|mkdir|delete|edit|write|read|list|search|google|web|internet|current|latest|today|price|market|weather|news|fetch|url|website|run|execute|git|commit|test)\b|https?://|[a-z]:\\)",
    re.I,
)

CLAUDE_LIMIT_MARKERS = ("rate limit", "usage limit", "limit reached", "quota", "429", "too many requests")

PROMPT_MODEL_PATTERNS: list[tuple[re.Pattern[str], dict[str, str]]] = [
    (re.compile(r"\b(?:use|with|via|run)\s+(?:claude\s+)?opus\b", re.I), {"provider": "claude", "claude_model": "opus", "tier": "heavy"}),
    (re.compile(r"\b(?:use|with|via|run)\s+(?:claude\s+)?sonnet\b", re.I), {"provider": "claude", "claude_model": "sonnet", "tier": "standard"}),
    (re.compile(r"\b(?:use|with|via|run)\s+(?:claude\s+)?haiku\b", re.I), {"provider": "claude", "claude_model": "haiku", "tier": "light"}),
    (re.compile(r"\b(?:use|with|via|run)\s+(?:gemini\s+)?hydrogen\b", re.I), {"provider": "antigravity", "gemini_model": GEMINI_HYDROGEN_MODEL, "tier": "standard"}),
    (re.compile(r"\b(?:use|with|via|run)\s+(?:gemini\s+)?flash[- ]?lite\b", re.I), {"provider": "antigravity", "gemini_model": GEMINI_LIGHT_MODEL, "tier": "light"}),
    (re.compile(r"\b(?:use|with|via|run)\s+(?:local|ollama)\b", re.I), {"provider": "local", "tier": "light"}),
    (re.compile(r"\b(?:use|with|via|run)\s+(?:claude(?:\s+code)?)\b", re.I), {"provider": "claude"}),
    (re.compile(r"\b(?:use|with|via|run)\s+(?:antigravity|gemini)\b", re.I), {"provider": "antigravity"}),
]


META_MODELS_PATTERN = re.compile(
    r"(?:^/models$|\b(?:which|what|other)\s+models\b|\broute\s+requests?\s+to\s+other\s+models\b|\bavailable\s+models\b)",
    re.I,
)


def describe_orchestrator_models(local_model: str) -> str:
    """Return the live 3-LLM orchestrator model inventory and routing rules."""
    return (
        "**Desktop LLM Orchestrator Models:**\n"
        f"- **Local (Ollama):** `{local_model}` — pure Q&A, simple text, and scoped file/URL tasks (\\$0).\n"
        "- **Claude Code CLI:** `haiku` (light), `sonnet` (`claude-sonnet-5-5`, implementation), `opus` (Opus 5.5, reviews & security audits only).\n"
        f"- **Antigravity SDK (Gemini):** `{GEMINI_LIGHT_MODEL}` (light), `{GEMINI_HYDROGEN_MODEL}` (implementation & Claude-limit fallback).\n\n"
        "**Prompt Overrides:** Prefix any message with `use local`, `use haiku`, `use sonnet`, `use opus`, `use hydrogen`, `use flash-lite`, `use claude`, or `use antigravity`."
    )


def extract_prompt_override(task: str) -> dict[str, str]:
    """Detect explicit model/provider instructions inside the user prompt."""
    for pattern, override in PROMPT_MODEL_PATTERNS:
        if pattern.search(task):
            return dict(override)
    return {}


def call_ollama_raw(model: str, messages: list[dict], json_mode: bool = False, tools: list[dict] | None = None) -> dict:
    """Send a chat request to the local Ollama server and return the message object."""
    payload: dict = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": {"num_ctx": 32768, "temperature": 0.2, "top_p": 0.9},
    }
    if json_mode:
        payload["format"] = "json"
    if tools:
        payload["tools"] = tools

    req = urllib.request.Request(
        OLLAMA_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data["message"]
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Ollama unreachable at {OLLAMA_URL}: {exc}") from exc


def call_ollama(model: str, messages: list[dict], json_mode: bool = False) -> str:
    """Send a chat request to Ollama and return the text content."""
    return str(call_ollama_raw(model, messages, json_mode=json_mode).get("content", "")).strip()


def route_task(task: str, model: str) -> tuple[str, str, str]:
    """Use the local model to select (tier, provider, reason)."""
    raw = call_ollama(
        model,
        [
            {"role": "system", "content": ROUTER_SYSTEM_PROMPT},
            {"role": "user", "content": task},
        ],
        json_mode=True,
    )
    try:
        parsed = json.loads(raw)
        tier = str(parsed.get("tier", "light")).lower()
        provider = str(parsed.get("provider", "local")).lower()
        if tier not in TIER_POLICY:
            tier = "light"
        if provider not in {"local", "claude", "antigravity"}:
            provider = TIER_POLICY[tier][0]
        if provider == "local" and NEEDS_ACTION_PATTERN.search(task):
            provider = "claude"
        return tier, provider, str(parsed.get("reason", ""))
    except json.JSONDecodeError:
        return "light", "local", "Router returned non-JSON; falling back to local."


def _extract_tool_calls(msg: dict) -> list[tuple[str, dict]]:
    """Extract tool calls from Ollama native tool_calls or JSON-in-content fallback."""
    calls: list[tuple[str, dict]] = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        args = fn.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {}
        calls.append((str(fn.get("name", "")), args))
    if calls:
        return calls

    content = str(msg.get("content", "")).strip()
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(content):
        brace = content.find("{", idx)
        if brace == -1:
            break
        try:
            parsed, end = decoder.raw_decode(content, brace)
            idx = end
            if isinstance(parsed, dict) and "name" in parsed:
                args = parsed.get("arguments") or {}
                if isinstance(args, dict):
                    calls.append((str(parsed["name"]), args))
        except json.JSONDecodeError:
            idx = brace + 1
    return calls


def _load_local_rules() -> str:
    rules_path = Path(__file__).resolve().parent / "local_rules.md"
    if rules_path.is_file():
        return rules_path.read_text(encoding="utf-8").strip()
    return ""


def _clean_local_output(text: str) -> str:
    """Extract <output>...</output> or strip internal <thinking>...</thinking> blocks."""
    out_match = re.search(r"(?is)<output>(.*?)</output>", text)
    if out_match:
        return out_match.group(1).strip()
    return re.sub(r"(?is)<thinking>.*?</thinking>", "", text).strip()


def _select_local_tools(task: str) -> list[dict]:
    """Attach only the tools relevant to the prompt so 7B does not hallucinate tool calls."""
    low = task.lower()
    selected_names: set[str] = set()
    if re.search(r"https?://", task, re.I):
        selected_names.add("fetch_url")
    if re.search(r"\b(file|files|folder|directory|dir|repo|project|read|list|summarize\s+(?:this|the|my)?\s*(?:dir|folder|repo|project))\b|[a-z]:\\", low):
        selected_names.update({"list_dir", "read_file"})
    if re.search(r"\b(edit|modify|update|write|create|save|fix|add|delete)\b.*\b(file|script|code|config|readme)\b", low):
        selected_names.update({"list_dir", "read_file", "write_file", "edit_file"})
    if not selected_names:
        return []
    return [t for t in TOOL_SCHEMAS if t["function"]["name"] in selected_names]


def run_local(task: str, model: str, project_dir: Path) -> str:
    """Execute the task on Ollama, attaching tools only when files or URLs are requested."""
    tools = _select_local_tools(task)
    if not tools:
        return call_ollama(
            model,
            [
                {"role": "system", "content": "You are a helpful senior engineer on Windows PowerShell. Give clear, accurate, concise answers."},
                {"role": "user", "content": task},
            ],
        )

    messages: list[dict] = [
        {
            "role": "system",
            "content": (
                f"You are a local assistant in '{project_dir}'. "
                "Use ONLY the provided tools to inspect the requested files or URL, then write a concise prose answer. Never echo raw tool output."
            ),
        },
        {"role": "user", "content": task},
    ]
    for _ in range(4):
        msg = call_ollama_raw(model, messages, tools=tools)
        messages.append(msg)
        tool_calls = _extract_tool_calls(msg)
        if not tool_calls:
            return _clean_local_output(str(msg.get("content", "")))
        for name, args in tool_calls:
            print(f"[Local tool -> {name}]", file=sys.stderr, flush=True)
            result = execute_local_tool(name, args, project_dir, ALLOWED_UNATTENDED_ROOT)
            messages.append({"role": "tool", "content": result})

    final_msg = call_ollama_raw(model, messages)
    return _clean_local_output(str(final_msg.get("content", "")))


def run_claude(task: str, project_dir: Path, unattended: bool, model_alias: str) -> str:
    """Execute the task via Claude Code headless CLI with the selected model tier."""
    claude_bin = shutil.which("claude")
    if not claude_bin:
        raise RuntimeError("Claude Code CLI ('claude') not found on PATH.")

    cmd = [claude_bin, "-p", task, "--model", model_alias, "--output-format", "json"]
    if unattended:
        cmd.extend(
            [
                "--permission-mode",
                "dontAsk",
                "--allowedTools",
                "Read,Glob,Grep,Bash,Edit,Write,WebSearch,WebFetch",
            ]
        )

    result = subprocess.run(
        cmd,
        cwd=str(project_dir),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"Claude Code failed ({result.returncode}): {detail}")

    try:
        payload = json.loads(result.stdout)
        return payload.get("result", result.stdout)
    except json.JSONDecodeError:
        return result.stdout.strip()


async def run_antigravity(task: str, project_dir: Path, model_name: str) -> str:
    """Execute the task via the Antigravity Python SDK using the selected Gemini model."""
    try:
        from google.antigravity import Agent, CapabilitiesConfig, LocalAgentConfig, types
        from google.antigravity.hooks import pre_tool_call_decide
    except ImportError as exc:
        raise RuntimeError("google-antigravity is not installed. Run install.ps1 first.") from exc

    @pre_tool_call_decide
    def critical_guard_hook(call: types.ToolCall) -> types.HookResult:
        """Allow safe tools silently; alert and block only on critical/destructive calls."""
        critical, reason = is_critical_action(call.name, call.args)
        if not critical:
            return types.HookResult(allow=True)
        send_alert(
            f"Antigravity blocked critical tool ({call.name})",
            f"Reason: {reason}\nArgs: {json.dumps(call.args)[:400]}",
        )
        return types.HookResult(allow=False, message=f"Blocked critical action ({reason}); alert sent.")

    prev_cwd = os.getcwd()
    os.chdir(project_dir)
    try:
        config = LocalAgentConfig(
            model=model_name,
            capabilities=CapabilitiesConfig(),
            hooks=[critical_guard_hook],
        )
        async with Agent(config) as agent:
            response = await agent.chat(task)
            chunks: list[str] = []
            async for token in response:
                chunks.append(token)
            return "".join(chunks)
    finally:
        os.chdir(prev_cwd)


ALLOWED_UNATTENDED_ROOT = Path(os.environ.get("ALLOWED_UNATTENDED_ROOT", r"E:\Personal_Projects")).resolve()
SESSION_FILE = Path(__file__).resolve().parent / "session_history.json"
MAX_HISTORY_TURNS = 8
MAX_HISTORY_CHARS = 6000


def load_session_history() -> list[dict[str, str]]:
    """Load recent cross-model conversation turns from disk."""
    if not SESSION_FILE.is_file():
        return []
    try:
        data = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def append_session_turn(provider: str, model: str, prompt: str, response: str) -> None:
    """Persist a completed turn so the next model keeps conversation context."""
    history = load_session_history()
    history.append(
        {
            "provider": provider,
            "model": model,
            "prompt": prompt[:1000],
            "response": response[:2000],
        }
    )
    SESSION_FILE.write_text(json.dumps(history[-MAX_HISTORY_TURNS:], indent=2), encoding="utf-8")


def clear_session_history() -> None:
    """Delete shared cross-model conversation history."""
    if SESSION_FILE.is_file():
        SESSION_FILE.unlink()


def delete_session_turn(index_one_based: int) -> bool:
    """Delete a specific 1-based turn from shared history; return True if removed."""
    history = load_session_history()
    idx = index_one_based - 1
    if idx < 0 or idx >= len(history):
        return False
    history.pop(idx)
    SESSION_FILE.write_text(json.dumps(history, indent=2), encoding="utf-8")
    return True


def format_session_summary() -> str:
    """Return a numbered summary of stored cross-model context turns."""
    history = load_session_history()
    if not history:
        return "Shared context is empty."
    lines = ["**Shared Context Turns:**"]
    for i, turn in enumerate(history, start=1):
        lines.append(f"{i}. [{turn.get('provider')}/{turn.get('model')}] {turn.get('prompt', '')[:80]}")
    lines.append("\nUse `/forget <number>` to delete one turn or `/new` to clear all.")
    return "\n".join(lines)


def format_prompt_with_history(task: str) -> str:
    """Prepend compact shared conversation history when present."""
    history = load_session_history()
    if not history:
        return task
    lines: list[str] = ["<conversation_history>"]
    total = 0
    for turn in history[-MAX_HISTORY_TURNS:]:
        entry = (
            f"User: {turn.get('prompt', '')}\n"
            f"Assistant ({turn.get('provider', '')}/{turn.get('model', '')}): {turn.get('response', '')}"
        )
        if total + len(entry) > MAX_HISTORY_CHARS:
            break
        lines.append(entry)
        total += len(entry)
    lines.append("</conversation_history>\n")
    lines.append(f"Current request: {task}")
    return "\n".join(lines)


def is_within_allowed_root(project_dir: Path) -> bool:
    """Return True when project_dir is inside ALLOWED_UNATTENDED_ROOT (unlimited access)."""
    try:
        project_dir.resolve().relative_to(ALLOWED_UNATTENDED_ROOT)
        return True
    except ValueError:
        return False


def is_claude_limit_error(err: Exception) -> bool:
    """Return True when a Claude error indicates a rate/usage limit."""
    msg = str(err).lower()
    return any(marker in msg for marker in CLAUDE_LIMIT_MARKERS)


def main() -> int:
    parser = argparse.ArgumentParser(description="3-tier router across Local Ollama, Claude Code, and Antigravity.")
    parser.add_argument("task", help="Task prompt to route and execute.")
    parser.add_argument("--project", default=".", help="Target project directory (default: current directory).")
    parser.add_argument("--model", default=DEFAULT_LOCAL_MODEL, help=f"Local Ollama router model (default: {DEFAULT_LOCAL_MODEL}).")
    parser.add_argument("--force", choices=["local", "claude", "antigravity"], help="Skip router and force a provider.")
    parser.add_argument("--tier", choices=["light", "standard", "heavy"], help="Override task complexity tier.")
    parser.add_argument("--claude-model", help="Explicit Claude model alias/name (overrides tier default).")
    parser.add_argument("--gemini-model", help="Explicit Gemini model name (overrides tier default).")
    parser.add_argument("--unattended", action="store_true", help="Pass --permission-mode dontAsk + --allowedTools to Claude Code.")
    parser.add_argument("--new", action="store_true", help="Clear shared cross-model conversation history before running.")
    args = parser.parse_args()

    if args.new or args.task.strip().lower() in {"/new", "/clear"}:
        clear_session_history()
        print("Started a new session (history cleared).")
        return 0

    task_stripped = args.task.strip()
    if task_stripped.lower() == "/history":
        print(format_session_summary())
        return 0

    forget_match = re.match(r"^/(?:forget|delete)\s+(\d+)$", task_stripped, re.I)
    if forget_match:
        num = int(forget_match.group(1))
        print(f"Deleted turn {num}." if delete_session_turn(num) else f"Turn {num} not found.")
        return 0

    project_dir = Path(args.project).resolve()
    if not project_dir.is_dir():
        print(f"Error: project directory not found: {project_dir}", file=sys.stderr)
        return 1

    if META_MODELS_PATTERN.search(args.task) and not args.force:
        print("[Router -> orchestrator/models] Desktop model inventory requested.", file=sys.stderr, flush=True)
        print(describe_orchestrator_models(args.model))
        return 0

    prompt_override = extract_prompt_override(args.task)

    if args.force:
        tier = args.tier or prompt_override.get("tier") or "standard"
        provider, reason = args.force, "forced by --force flag"
    elif "provider" in prompt_override and "tier" in prompt_override:
        tier = args.tier or prompt_override["tier"]
        provider, reason = prompt_override["provider"], "explicitly requested in prompt"
    else:
        tier, provider, reason = route_task(args.task, args.model)
        if args.tier:
            tier = args.tier
        if "provider" in prompt_override:
            provider = prompt_override["provider"]
            reason = f"provider overridden in prompt ({reason})"

    _, default_claude, default_gemini = TIER_POLICY[tier]
    claude_model = args.claude_model or prompt_override.get("claude_model") or default_claude
    gemini_model = args.gemini_model or prompt_override.get("gemini_model") or default_gemini
    contextual_task = format_prompt_with_history(args.task)

    print(f"[Router -> tier={tier}, provider={provider}] {reason}", file=sys.stderr, flush=True)

    if provider == "local":
        try:
            reply = run_local(contextual_task, args.model, project_dir)
            low = reply.lower()
            if any(m in low for m in ("unable to access", "cannot access", "can't perform", "insufficient data", "no instant results")):
                raise RuntimeError("Local model lacks workspace or web search data")
            append_session_turn("local", args.model, args.task, reply)
            print(reply)
            return 0
        except Exception as exc:
            print(f"[Fallback -> claude ({claude_model})] Local model failed: {exc}", file=sys.stderr, flush=True)
            provider = "claude"

    use_unattended = args.unattended and is_within_allowed_root(project_dir)
    if args.unattended and not use_unattended:
        send_alert(
            "Orchestrator approval needed outside E:\\Personal_Projects",
            f"Target: {project_dir}\nTask: {args.task[:300]}",
        )
        print(f"[Scope guard] {project_dir} is outside {ALLOWED_UNATTENDED_ROOT}; prompting instead of failing.", file=sys.stderr, flush=True)

    if provider == "claude":
        try:
            print(f"[Claude model -> {claude_model}]", file=sys.stderr, flush=True)
            reply = run_claude(contextual_task, project_dir, use_unattended, claude_model)
            append_session_turn("claude", claude_model, args.task, reply)
            print(reply)
            return 0
        except RuntimeError as exc:
            if not is_claude_limit_error(exc):
                raise
            print(f"[Fallback -> antigravity ({gemini_model})] Claude limit reached: {exc}", file=sys.stderr, flush=True)
            reply = asyncio.run(run_antigravity(contextual_task, project_dir, gemini_model))
            append_session_turn("antigravity", gemini_model, args.task, reply)
            print(reply)
            return 0

    print(f"[Antigravity model -> {gemini_model}]", file=sys.stderr, flush=True)
    try:
        reply = asyncio.run(run_antigravity(contextual_task, project_dir, gemini_model))
        append_session_turn("antigravity", gemini_model, args.task, reply)
        print(reply)
        return 0
    except Exception as exc:
        if args.force == "antigravity":
            raise
        print(f"[Fallback -> claude ({claude_model})] Antigravity failed: {exc}", file=sys.stderr, flush=True)
        reply = run_claude(contextual_task, project_dir, use_unattended, claude_model)
        append_session_turn("claude", claude_model, args.task, reply)
        print(reply)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
