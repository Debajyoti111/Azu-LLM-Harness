"""Task routing: explicit overrides first, cheap heuristics second, local LLM classifier last.

The old router called Ollama on every message and crashed the whole run if Ollama was down.
This one answers most messages in microseconds and degrades to heuristics on any error.
"""

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field

import config

TIER_POLICY: dict[str, tuple[str, str, str]] = {
    # tier -> (default_provider, claude_model_alias, gemini_fallback_model)
    "light": ("claude", "haiku", config.GEMINI_LIGHT_MODEL),
    "standard": ("claude", "sonnet", config.GEMINI_HYDROGEN_MODEL),
    "heavy": ("claude", "opus", config.GEMINI_HYDROGEN_MODEL),
}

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
    r"run|execute|git|commit|test|tests|build|install|deploy)\b|https?://|[a-z]:\\)",
    re.I,
)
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
    (re.compile(_VERB + r"(?:gemini\s+)?hydrogen\b", re.I),
     {"provider": "antigravity", "gemini_model": config.GEMINI_HYDROGEN_MODEL, "tier": "standard"}),
    (re.compile(_VERB + r"(?:gemini\s+)?flash[- ]?lite\b", re.I),
     {"provider": "antigravity", "gemini_model": config.GEMINI_LIGHT_MODEL, "tier": "light"}),
    (re.compile(_VERB + r"(?:local|ollama)\b", re.I), {"provider": "local", "tier": "light"}),
    (re.compile(_VERB + r"claude(?:\s+code)?\b", re.I), {"provider": "claude"}),
    (re.compile(_VERB + r"(?:antigravity|gemini)\b", re.I), {"provider": "antigravity"}),
]


@dataclass
class Route:
    """Where a task goes and why."""

    tier: str
    provider: str
    claude_model: str
    gemini_model: str
    reason: str
    fallbacks: list[str] = field(default_factory=list)

    def label(self) -> str:
        model = {"claude": self.claude_model, "antigravity": self.gemini_model, "local": config.LOCAL_MODEL}.get(
            self.provider, self.provider
        )
        return f"{self.provider}/{model} ({self.tier})"


def extract_prompt_override(task: str, extra_agents: list[str] | None = None) -> dict[str, str]:
    """Detect explicit model/provider instructions inside the user prompt."""
    for name in extra_agents or []:
        if re.search(_VERB + re.escape(name) + r"\b", task, re.I):
            return {"provider": name}
    for pattern, override in PROMPT_MODEL_PATTERNS:
        if pattern.search(task):
            return dict(override)
    return {}


def heuristic_route(task: str) -> tuple[str, str, str]:
    """Classify without any model call. Returns (tier, provider, reason)."""
    if HEAVY_PATTERN.search(task):
        return "heavy", "claude", "heuristic: review/audit keywords"
    if STANDARD_PATTERN.search(task):
        return "standard", "claude", "heuristic: implementation keywords"
    if NEEDS_ACTION_PATTERN.search(task):
        return "light", "claude", "heuristic: needs files, commands or web"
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
    if tier not in TIER_POLICY:
        tier = "light"
    if provider not in BUILTIN_PROVIDERS:
        provider = TIER_POLICY[tier][0]
    if provider == "local" and NEEDS_ACTION_PATTERN.search(task):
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
) -> Route:
    """Pick a route. Order: --force, prompt override, heuristic (if confident), local LLM, heuristic."""
    override = extract_prompt_override(task, extra_agents)

    if force:
        chosen_tier = tier or override.get("tier") or "standard"
        provider, reason = force, "forced"
    elif "provider" in override:
        chosen_tier = tier or override.get("tier") or heuristic_route(task)[0]
        provider, reason = override["provider"], "requested in prompt"
    else:
        h_tier, h_provider, h_reason = heuristic_route(task)
        confident = h_reason.startswith("heuristic: review") or h_reason.startswith("heuristic: implementation")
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

    _, default_claude, default_gemini = TIER_POLICY.get(chosen_tier, TIER_POLICY["standard"])
    route = Route(
        tier=chosen_tier,
        provider=provider,
        claude_model=claude_model or override.get("claude_model") or default_claude,
        gemini_model=gemini_model or override.get("gemini_model") or default_gemini,
        reason=reason,
    )
    route.fallbacks = fallback_chain(route.provider, forced=bool(force))
    return route


def fallback_chain(provider: str, forced: bool = False) -> list[str]:
    """Providers to try, in order, after the first one fails."""
    if forced:
        return []
    return {
        "local": ["claude", "antigravity"],
        "claude": ["antigravity"],
        "antigravity": ["claude"],
    }.get(provider, ["claude"])
