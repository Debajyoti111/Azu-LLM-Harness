"""Local filesystem and web tools for the Ollama tool-calling loop."""

import html
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from critical_notify import is_critical_action, send_alert

MAX_TEXT_CHARS = 12000

TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List files and folders inside a directory.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Directory path (relative to project root or absolute)."}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read the text contents of a file.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "File path to read."}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a file with the given content.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path to write."},
                    "content": {"type": "string", "description": "Full text content to write."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace exact target text in an existing file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path to edit."},
                    "target": {"type": "string", "description": "Exact existing text to replace."},
                    "replacement": {"type": "string", "description": "New replacement text."},
                },
                "required": ["path", "target", "replacement"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "Fetch text content from an HTTP or HTTPS URL.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string", "description": "The http:// or https:// URL to fetch."}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web for documentation, CLI flags, or setup guides and return top result snippets and URLs.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Search query."}},
                "required": ["query"],
            },
        },
    },
]


def _resolve_scoped(raw_path: str, project_dir: Path, allowed_root: Path) -> Path:
    """Resolve a path relative to project_dir and enforce allowed_root access."""
    candidate = Path(raw_path)
    resolved = (candidate if candidate.is_absolute() else (project_dir / candidate)).resolve()
    try:
        resolved.relative_to(allowed_root.resolve())
    except ValueError as exc:
        send_alert(
            "Local model requested path outside E:\\Personal_Projects",
            f"Path: {resolved}",
        )
        raise PermissionError(f"Path '{resolved}' is outside {allowed_root}; approval alert sent.") from exc
    return resolved


def _strip_html(raw: str) -> str:
    no_scripts = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw)
    text = re.sub(r"(?s)<[^>]+>", " ", no_scripts)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def execute_local_tool(name: str, args: dict, project_dir: Path, allowed_root: Path) -> str:
    """Execute one local tool call safely and return a string result."""
    try:
        if name == "list_dir":
            target = _resolve_scoped(str(args.get("path", ".")), project_dir, allowed_root)
            if not target.is_dir():
                return f"Error: not a directory: {target}"
            entries = sorted(
                f"{'[DIR]' if p.is_dir() else '[FILE]'} {p.name}"
                for p in target.iterdir()
                if not p.name.startswith(".")
            )
            return "\n".join(entries[:100]) or "(empty directory)"

        if name == "read_file":
            target = _resolve_scoped(str(args.get("path", "")), project_dir, allowed_root)
            if not target.is_file():
                return f"Error: file not found: {target}"
            return target.read_text(encoding="utf-8", errors="replace")[:MAX_TEXT_CHARS]

        if name in {"write_file", "edit_file"}:
            target = _resolve_scoped(str(args.get("path", "")), project_dir, allowed_root)
            critical, reason = is_critical_action(name, {"path": str(target)})
            if critical:
                send_alert(f"Local model blocked ({name})", f"Reason: {reason}\nPath: {target}")
                return f"Blocked: {reason}"

            if name == "write_file":
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(args.get("content", "")), encoding="utf-8")
                return f"Wrote {target}"

            if not target.is_file():
                return f"Error: file not found: {target}"
            old_text = target.read_text(encoding="utf-8")
            snippet = str(args.get("target", ""))
            if snippet not in old_text:
                return "Error: target text not found in file."
            target.write_text(old_text.replace(snippet, str(args.get("replacement", "")), 1), encoding="utf-8")
            return f"Edited {target}"

        if name == "fetch_url":
            url = str(args.get("url", "")).strip()
            if not url.startswith(("http://", "https://")):
                return "Error: URL must start with http:// or https://"
            req = urllib.request.Request(url, headers={"User-Agent": "LLM-Orchestrator/1.0"})
            try:
                import certifi
                ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            except ImportError:
                ssl_ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=15, context=ssl_ctx) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                ctype = resp.headers.get("Content-Type", "")
                cleaned = raw if "json" in ctype.lower() else _strip_html(raw)
                return cleaned[:MAX_TEXT_CHARS]

        if name == "web_search":
            query = str(args.get("query", "")).strip()
            if not query:
                return "Error: empty search query."
            search_url = (
                "https://api.duckduckgo.com/?q="
                f"{urllib.parse.quote_plus(query)}&format=json&no_html=1&skip_disambig=1"
            )
            req = urllib.request.Request(search_url, headers={"User-Agent": "LLM-Orchestrator/1.0"})
            try:
                import certifi
                ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            except ImportError:
                ssl_ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=15, context=ssl_ctx) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            lines: list[str] = []
            if data.get("AbstractText"):
                lines.append(f"Summary ({data.get('AbstractURL', '')}): {data['AbstractText']}")
            for topic in data.get("RelatedTopics", [])[:5]:
                if isinstance(topic, dict) and topic.get("Text"):
                    lines.append(f"- {topic['Text']} ({topic.get('FirstURL', '')})")
            return "\n".join(lines)[:MAX_TEXT_CHARS] or "No instant results; use fetch_url on the official docs URL or escalate to Claude."

        return f"Error: unknown tool '{name}'"
    except Exception as exc:
        return f"Error: {exc}"
