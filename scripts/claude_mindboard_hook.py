#!/usr/bin/env python3
"""Claude Code hook entrypoint for SpareMonitor.

1. UserPromptSubmit / PostToolUse: injects fresh SpareMonitor .md & Calendar edits into
   terminal agent context in <20ms.
2. PreToolUse (Bash): when SpareMonitor is live on 127.0.0.1:8844, intercepts stray
   external browser launches (`open http://...`, `open -a Chrome`, `playwright open`)
   and redirects the agent to SpareMonitor's built-in browser (`sparemonitor browser open`
   or the `sparemonitor_browser_open` MCP tool).
"""
from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path

# Never emit __pycache__/*.pyc when executed from inside a signed .app bundle.
sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mindboard.agent_sync import consume_pending_edits, format_agent_notice
from mindboard.paths import resolve_active_server_port

STRAY_OPEN_URL_RE = re.compile(
    r"""(?:^|[;&|]\s*)(?:open|xdg-open)\s+(?:(?:-a\s+(?:"[^"]*"|'[^']*'|\S+)\s+)?(?:-g\s+)?)?["']?((?:https?|file)://[^\s"'`;&|]+|[^\s"'`;&|-][^\s"'`;&|]*\.html?)["']?""",
    re.IGNORECASE,
)
STRAY_BROWSER_APP_RE = re.compile(
    r"""(?:^|[;&|]\s*)open\s+-a\s+["']?(?:Google Chrome|Safari|Arc|Brave Browser|Firefox|Chromium)["']?""",
    re.IGNORECASE,
)
STRAY_PLAYWRIGHT_OPEN_RE = re.compile(
    r"""(?:^|[;&|]\s*)(?:npx\s+|uvx\s+)?playwright\s+(?:open|codegen)\b""",
    re.IGNORECASE,
)


ALLOWED_SPAREMONITOR_CMD_RE = re.compile(
    r"""(?:\bsparemonitor\s+browser\b|-m\s+mindboard\s+browser\b|/api/browser\b)""",
    re.IGNORECASE,
)


def _sparemonitor_is_live(port: int | None = None) -> bool:
    target_port = int(port) if port is not None else resolve_active_server_port(8844)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{target_port}/api/health", timeout=0.25) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return isinstance(data, dict) and (
                data.get("service") == "sparemonitor" or (data.get("ok") is True and "boot_id" in data)
            )
    except Exception:
        return False


def detect_stray_browser_command(command: str) -> tuple[bool, str]:
    """Return (is_stray_browser_launch, extracted_url_or_empty)."""
    cmd = (command or "").strip()
    if not cmd:
        return False, ""
    # Allow explicit SpareMonitor CLI / API invocations (never match mere repo folder names!)
    if ALLOWED_SPAREMONITOR_CMD_RE.search(cmd):
        return False, ""
    m = STRAY_OPEN_URL_RE.search(cmd)
    if m:
        return True, m.group(1)
    if STRAY_BROWSER_APP_RE.search(cmd) or STRAY_PLAYWRIGHT_OPEN_RE.search(cmd):
        return True, ""
    return False, ""


def handle_pre_tool_use(payload: dict, *, is_live_fn=_sparemonitor_is_live) -> dict | None:
    tool_name = str(payload.get("tool_name") or "")
    if tool_name != "Bash":
        return None
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    command = str(tool_input.get("command") or "")
    is_stray, url = detect_stray_browser_command(command)
    if not is_stray:
        return None
    if not is_live_fn():
        return None
    suggestion = (
        f'Use `sparemonitor browser open "{url}"` (or the `sparemonitor_browser_open` MCP tool) instead.'
        if url
        else "Use `sparemonitor browser open \"<url>\"` (or the `sparemonitor_browser_*` MCP tools) instead."
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "SpareMonitor is installed and running on 127.0.0.1:8844. "
                "Do NOT open a separate external browser window. "
                f"{suggestion}"
            ),
        }
    }


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        return 0

    event_name = str(payload.get("hook_event_name") or "UserPromptSubmit")

    if event_name == "PreToolUse":
        decision = handle_pre_tool_use(payload)
        if decision:
            sys.stdout.write(json.dumps(decision, ensure_ascii=False) + "\n")
        return 0

    cwd = str(payload.get("cwd") or "")
    session_id = str(payload.get("session_id") or "")

    events = consume_pending_edits(cwd, session_id)
    if not events:
        return 0

    notice = format_agent_notice(events)
    if not notice:
        return 0

    out = {
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "additionalContext": notice,
        }
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
