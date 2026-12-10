"""Task routing: explicit overrides first, cheap heuristics second, local LLM classifier last.

The old router called Ollama on every message and crashed the whole run if Ollama was down.
This one answers most messages in microseconds and degrades to heuristics on any error.
"""

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from harness import config, db

# Defaults; each can be changed from Telegram with /setmodel and is stored in SQLite.
MODEL_SETTING_DEFAULTS: dict[str, str] = {
    "light": "haiku",
    "standard": "sonnet",
    "heavy": "opus",
    "gemini-light": config.GEMINI_LIGHT_MODEL,
    "gemini": config.GEMINI_HYDROGEN_MODEL,
    "local": config.LOCAL_MODEL,
}


_SAFE_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-\[\]]{0,63}$")


def validate_model_setting(key: str, value: str) -> str | None:
    """Return an error message when value cannot be a model for this slot, else None."""
    if not _SAFE_MODEL_ID.match(value):
        return "Model ids may only contain letters, digits and . _ : - [ ]."
    if key in ("light", "standard", "heavy") and not (value in ("haiku", "sonnet", "opus") or value.startswith("claude-")):
        return "Claude slots take `haiku`, `sonnet`, `opus` or a full id starting with `claude-`."
    if key.startswith("gemini") and not value.startswith("gemini"):
        return "Gemini slots take an id starting with `gemini`."
    return None


def model_settings() -> dict[str, str]:
    """Current default models, with user overrides from /setmodel applied."""
    return {key: db.get_setting(f"model.{key}", default) or default for key, default in MODEL_SETTING_DEFAULTS.items()}


def apply_local_model_setting() -> None:
    config.LOCAL_MODEL = model_settings()["local"]


def tier_policy() -> dict[str, tuple[str, str, str]]:
    """tier -> (default_provider, claude_model, gemini_model)."""
    m = model_settings()
    return {
        "light": ("claude", m["light"], m["gemini-light"]),
        "standard": ("claude", m["standard"], m["gemini"]),
        "heavy": ("claude", m["heavy"], m["gemini"]),
    }


TIER_POLICY = tier_policy  # backwards-compatible name

BUILTIN_PROVIDERS = ("local", "claude", "antigravity")

ROUTER_SYSTEM_PROMPT = """You are a cost-aware 3-tier task router. Classify the user's request and return ONLY valid JSON:
{"tier": "light" | "standard" | "heavy", "provider": "local" | "claude" | "antigravity", "reason": "<short reason>"}

"local" is ONLY for pure offline Q&A or simple text generation with NO tools, files, directories, commands, or web access.
Any task involving files, folders, commands, web search, or URLs MUST use "claude" or "antigravity".
- "light": pure Q&A ("local"), or summarizing/reading files, web search, setup guides.
- "standard": implementation, coding, bug fixes, tests, routine refactors.
- "heavy": ONLY architecture/design reviews, security audits, implementation reviews.
"""

NEEDS_ACTION_PATTERN = re.compile(
    r"(?:\b(?:file|files|folder|directory|dir|repo|repository|codebase|project|workspace|create|mkdir|delete|edit|"
    r"write|read|list|search|google|web|internet|current|latest|today|price|market|weather|news|fetch|url|website|"
    r"run|execute|git|commit|test|tests|build|install|deploy|"
    r"mail|e-?mails?|gmail|inbox|calendar|schedule|meetings?|drive|attach(?:ed|ments?)?|upload|send)\b|https?://|[a-z]:\\)",
    re.I,
)
GOOGLE_PATTERN = re.compile(r"\b(?:mail|e-?mails?|gmail|inbox|calendar|meetings?|drive|schedule|events?)\b", re.I)
# Anything that changes something: the 7B local model must never be handed these.
WRITE_PATTERN = re.compile(
    r"\b(?:send|reply|forward|attach\w*|upload|create|block|book|invite|edit|update|modify|delete|remove|move|rename|"
    r"draft|write|add|cancel|reschedule|schedule (?:a|an|the)|set up|share|install|run|commit|fix|implement|refactor)\b",
    re.I,
)
_READ_WORDS = re.compile(r"\b(?:search|list|read|today|current|latest)\b", re.I)
MULTISTEP_PATTERN = re.compile(r"\b(?:and then|after that|afterwards|step[- ]by[- ]step)\b", re.I)


def google_read_only(task: str) -> bool:
    """A simple Google read ("what's on my calendar tomorrow") the local model's Google tools can do."""
    from harness import local_forms

    if not GOOGLE_PATTERN.search(task) or WRITE_PATTERN.search(task) or MULTISTEP_PATTERN.search(task):
        return False
    if local_forms.READ_CLAUDE_ONLY.search(task):  # summaries and long threads need a stronger model
        return False
    if NEEDS_ACTION_PATTERN.search(_READ_WORDS.sub("", GOOGLE_PATTERN.sub("", task))):
        return False
    from harness import google_auth

    return google_auth.is_configured()


def local_capable(task: str, pending: dict | None = None) -> tuple[bool, str]:
    """The explicit gate for Google requests: may the local model (Ollama) handle this one itself?

    Local: a simple email send/draft (to/cc/bcc, subject, text), a calendar time block, a free/busy check and
    plain calendar/mail/Drive reads, but only when Google is connected. Everything else (attachments, uploads,
    folders, Drive writes, summaries and long threads, multi-step plans, event updates/invites/reschedules,
    code, files, commands, web) goes to Claude. `pending` is the unfinished email from the previous turn
    (local_forms.pending_state_for), which lets "send it" or "also cc x@y.com" stay local.
    """
    from harness import google_auth, local_forms

    intent, why = local_forms.classify(task, pending)
    if why:
        return False, why
    if intent:
        if not google_auth.is_configured():
            return False, GOOGLE_SIGN_IN_LINE
        return True, f"form: {intent}"
    if google_read_only(task):
        return True, "simple Google read"
    return False, "not a simple Google request"


# Anything touching local files, code or commands is never a "web lookup", even if it says "latest" or "search".
_NOT_WEB_LOOKUP = re.compile(
    r"\b(?:file|files|folder|directory|dir|repo|repository|codebase|project|workspace|path|commit|git|run|execute|"
    r"install|deploy|build|test|tests|script|code)\b|[a-z]:\\|https?://",
    re.I,
)


def local_web_lookup(task: str) -> bool:
    """A simple web question the local model answers via harness.web_search (search, read 2-3 pages, short answer).

    Deep research, comparisons, code or file work, Google (mail/calendar/Drive) and anything that changes
    something go to Claude instead. A failed or empty search hands over to Claude automatically.
    """
    from harness import web_search

    if not web_search.is_web_question(task) or web_search.needs_deep_research(task):
        return False
    if _NOT_WEB_LOOKUP.search(task) or GOOGLE_PATTERN.search(task) or WRITE_PATTERN.search(task):
        return False
    return not MULTISTEP_PATTERN.search(task)


_MY_GOOGLE = re.compile(
    r"\b(?:gmail|google (?:calendar|drive)|(?:my|the user's) (?:e-?mails?|mail|inbox|calendar|drive|google drive|meetings|schedule)|inbox)\b",
    re.I,
)
def google_handover_enabled() -> bool:
    """LOCAL_GOOGLE_HANDOVER=on lets a failed local Gmail/Calendar/Docs/Sheets/Drive request go to Claude/Gemini.
    Default off: the local model does those itself, or says in one sentence what it needs."""
    return os.environ.get("LOCAL_GOOGLE_HANDOVER", "off").strip().lower() in ("on", "1", "true", "yes")


GOOGLE_SIGN_IN_LINE = "Google isn't signed in: run python -m harness.google_auth login"


def google_action(task: str, pending: dict | None = None) -> bool:
    """True when the request asks an agent to read or change the user's Gmail/Calendar/Drive (not a how-to question)."""
    from harness import local_forms

    intent, why = local_forms.classify(task, pending)
    if intent or why:
        return True
    return bool(_MY_GOOGLE.search(task))


def needs_action(task: str, pending: dict | None = None) -> bool:
    """True when the task needs tools/files/web/Google writes and so must not go to the local model."""
    capable, why = local_capable(task, pending)
    if why == GOOGLE_SIGN_IN_LINE:
        return True  # a Google write with no login: only Claude's own tooling can say so usefully
    if not capable and local_web_lookup(task):
        return False
    return bool(NEEDS_ACTION_PATTERN.search(task) or MULTISTEP_PATTERN.search(task)) and not capable


HEAVY_PATTERN = re.compile(r"\b(?:audit|architecture|architect|security review|threat model|design review|code review)\b", re.I)
STANDARD_PATTERN = re.compile(
    r"\b(?:implement|fix|bug|refactor|add (?:a |an )?(?:feature|test|endpoint)|write (?:a |the )?(?:test|function|script|code)|"
    r"build|debug|migrate|optimi[sz]e)\b",
    re.I,
)

_VERB = r"\b(?:use|with|via|run|ask)\s+"
PROMPT_MODEL_PATTERNS: list[tuple[re.Pattern[str], dict[str, str]]] = [
    (re.compile(_VERB + r"(?:claude\s+)?opus\b", re.I), {"provider": "claude", "claude_model": "opus", "tier": "heavy"}),
    (re.compile(_VERB + r"(?:claude\s+)?sonnet\b", re.I), {"provider": "claude", "claude_model": "sonnet", "tier": "standard"}),
    (re.compile(_VERB + r"(?:claude\s+)?haiku\b", re.I), {"provider": "claude", "claude_model": "haiku", "tier": "light"}),
    (re.compile(_VERB + r"(?:gemini\s+)?hydrogen\b", re.I), {"provider": "antigravity", "gemini_slot": "gemini", "tier": "standard"}),
    (re.compile(_VERB + r"(?:gemini\s+)?flash[- ]?lite\b", re.I),
     {"provider": "antigravity", "gemini_slot": "gemini-light", "tier": "light"}),
    (re.compile(_VERB + r"(?:local|ollama)\b", re.I), {"provider": "local", "tier": "light"}),
    (re.compile(_VERB + r"claude(?:\s+code)?\b", re.I), {"provider": "claude"}),
    (re.compile(_VERB + r"(?:antigravity|gemini)\b", re.I), {"provider": "antigravity"}),
]


@dataclass
class Route:
    """Where a task goes and why. fallbacks are (provider, model) pairs, safest first."""

    tier: str
    provider: str
    claude_model: str
    gemini_model: str
    reason: str
    fallbacks: list[tuple[str, str]] = field(default_factory=list)
    explicit: bool = False  # the user chose the model (pin or "use X")

    @property
    def model(self) -> str:
        return {"claude": self.claude_model, "antigravity": self.gemini_model, "local": config.LOCAL_MODEL}.get(
            self.provider, self.provider
        )

    def label(self) -> str:
        return f"{self.provider}/{self.model} ({self.tier})"


def extract_prompt_override(task: str, extra_agents: list[str] | None = None) -> dict[str, str]:
    """Detect explicit model/provider instructions inside the user prompt."""
    for name in extra_agents or []:
        if re.search(_VERB + re.escape(name) + r"\b", task, re.I):
            return {"provider": name}
    for pattern, override in PROMPT_MODEL_PATTERNS:
        if pattern.search(task):
            return dict(override)
    return {}


def heuristic_route(task: str, pending: dict | None = None) -> tuple[str, str, str]:
    """Classify without any model call. Returns (tier, provider, reason)."""
    form_ok, form_why = local_capable(task, pending)
    if form_ok and form_why.startswith("form"):  # a plain email/calendar/Docs form, even if it says "build" or "review"
        return "light", "local", f"heuristic: local form ({form_why.removeprefix('form: ')})"
    if HEAVY_PATTERN.search(task):
        return "heavy", "claude", "heuristic: review/audit keywords"
    if STANDARD_PATTERN.search(task):
        return "standard", "claude", "heuristic: implementation keywords"
    capable, why = local_capable(task, pending)
    if capable:
        if why.startswith("form"):
            return "light", "local", f"heuristic: local form ({why.removeprefix('form: ')})"
        return "light", "local", "heuristic: simple Google read"
    if local_web_lookup(task):
        return "light", "local", "heuristic: simple web lookup"
    if needs_action(task, pending):
        return "light", "claude", "heuristic: needs files, commands, web, mail or calendar"
    if len(task) < 400:
        return "light", "local", "heuristic: short offline question"
    return "light", "claude", "heuristic: long request"


def _ollama_json(system: str, user: str, timeout: int) -> dict:
    payload = {
        "model": config.LOCAL_MODEL,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "stream": False,
        "format": "json",
        "keep_alive": "30m",
        "options": {"temperature": 0.1, "num_ctx": 4096},
    }
    req = urllib.request.Request(
        config.OLLAMA_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        content = json.loads(resp.read().decode("utf-8"))["message"]["content"]
    return json.loads(content)


def llm_route(task: str) -> tuple[str, str, str]:
    """Ask the local model to classify. Raises on any failure so the caller can fall back."""
    parsed = _ollama_json(ROUTER_SYSTEM_PROMPT, task[:4000], config.ROUTER_TIMEOUT_S)
    tier = str(parsed.get("tier", "light")).lower()
    provider = str(parsed.get("provider", "claude")).lower()
    if tier not in ("light", "standard", "heavy"):
        tier = "light"
    if provider not in BUILTIN_PROVIDERS:
        provider = "claude"
    if provider == "local" and needs_action(task):
        provider = "claude"
    return tier, provider, str(parsed.get("reason", ""))[:160]


def decide(
    task: str,
    force: str | None = None,
    tier: str | None = None,
    claude_model: str | None = None,
    gemini_model: str | None = None,
    use_llm: bool = True,
    extra_agents: list[str] | None = None,
    pinned: str | None = None,
    pending: dict | None = None,
) -> Route:
    """Pick a route. Order: --force, "use X" in the prompt, project pin, heuristics, local LLM."""
    override = extract_prompt_override(task, extra_agents)
    pin_note = ""
    if not override and pinned:
        override = extract_prompt_override(f"use {pinned}", extra_agents)
        if override:
            override["_pinned"] = pinned
        else:
            pin_note = f" (pinned model '{pinned}' is no longer available; using auto)"
    policy = tier_policy()
    settings = model_settings()

    if force:
        chosen_tier = tier or override.get("tier") or "standard"
        provider, reason = force, "forced"
    elif "provider" in override:
        chosen_tier = tier or override.get("tier") or heuristic_route(task)[0]
        provider = override["provider"]
        reason = f"pinned to {override['_pinned']} for this project" if "_pinned" in override else "requested in prompt"
    else:
        h_tier, h_provider, h_reason = heuristic_route(task, pending)
        confident = h_reason.startswith(("heuristic: review", "heuristic: implementation", "heuristic: local form"))
        if confident or not use_llm:
            chosen_tier, provider, reason = h_tier, h_provider, h_reason
        else:
            try:
                chosen_tier, provider, reason = llm_route(task)
                reason = f"router: {reason}"
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError) as exc:
                chosen_tier, provider, reason = h_tier, h_provider, f"{h_reason} (router unavailable: {type(exc).__name__})"
        if tier:
            chosen_tier = tier

    _, default_claude, default_gemini = policy.get(chosen_tier, policy["standard"])
    claude_choice = override.get("claude_model")
    if claude_choice in ("haiku", "sonnet", "opus"):
        claude_choice = settings[{"haiku": "light", "sonnet": "standard", "opus": "heavy"}[claude_choice]]
    gemini_choice = settings[override["gemini_slot"]] if "gemini_slot" in override else None
    reason += pin_note
    route = Route(
        tier=chosen_tier,
        provider=provider,
        claude_model=claude_model or claude_choice or default_claude,
        gemini_model=gemini_model or gemini_choice or default_gemini,
        reason=reason,
        explicit=bool(force or "provider" in override),
    )
    route.fallbacks = [] if force else fallback_chain(route, needs_tools=needs_action(task, pending))
    return route


def fallback_chain(route: Route, needs_tools: bool = True) -> list[tuple[str, str]]:
    """Next-safest (provider, model) options after the chosen one fails or hits a usage limit.

    Stronger models fall back to the next strongest; the local model is only offered for
    plain questions, because it cannot edit files or run commands.
    """
    m = model_settings()
    claude_rank = [m["heavy"], m["standard"], m["light"]]
    chain: list[tuple[str, str]] = []
    if route.provider == "claude":
        model = route.claude_model
        if model == m["heavy"]:
            chain = [("claude", m["standard"]), ("antigravity", m["gemini"]), ("claude", m["light"])]
        elif model == m["light"]:
            chain = [("antigravity", m["gemini-light"]), ("antigravity", m["gemini"])]
        else:
            chain = [("antigravity", m["gemini"]), ("claude", m["light"]), ("antigravity", m["gemini-light"])]
    elif route.provider == "antigravity":
        if route.gemini_model == m["gemini-light"]:
            chain = [("claude", m["light"]), ("antigravity", m["gemini"])]
        else:
            chain = [("claude", m["standard"]), ("claude", m["light"])]
    elif route.provider == "local":
        chain = [("claude", m["light"]), ("antigravity", m["gemini-light"])]
    else:  # custom agent
        chain = [("claude", claude_rank[1]), ("antigravity", m["gemini"])]
    if not needs_tools and route.provider != "local":
        chain.append(("local", m["local"]))
    seen = {(route.provider, route.model)}
    out = []
    for item in chain:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out
