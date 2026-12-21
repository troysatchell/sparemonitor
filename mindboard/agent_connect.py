"""One-command, idempotent agent integration for SpareMonitor.

Wires SpareMonitor's built-in Real Browser as the default browser for every major
local coding agent (Claude Code, Antigravity, Cursor, Codex, Devin / Windsurf, VS Code) so agents stop opening
stray Chrome, Safari, or Playwright windows when SpareMonitor is installed:

  1. Global `sparemonitor` CLI shim on PATH (~/.local/bin/sparemonitor, plus
     /usr/local/bin/sparemonitor when writable)
  2. Native stdio MCP server (`sparemonitor mcp`) registered in Claude Code,
     Cursor, Antigravity, Codex, Devin Desktop (~/.config/devin/mcp_config.json),
     legacy Windsurf (~/.codeium/windsurf/mcp_config.json), and VS Code configs
  3. Idempotent managed browser-first rule blocks in ~/.claude/CLAUDE.md,
     ~/.codex/AGENTS.md, ~/.gemini/GEMINI.md, ~/.config/devin/AGENTS.md,
     ~/.cursor/rules/sparemonitor-browser.mdc,
     ~/.codeium/windsurf/memories/global_rules.md, VS Code User prompts, and
     cross-agent Skill ~/.agents/skills/sparemonitor-browser/SKILL.md
  4. Claude Code hooks (UserPromptSubmit + PostToolUse .md sync, plus PreToolUse
     Bash guardrail blocking stray `open http://...` while SpareMonitor :8844 is live)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

RULE_START = "<!-- SPAREMONITOR:START -->"
RULE_END = "<!-- SPAREMONITOR:END -->"
TOML_START = "# SPAREMONITOR:START"
TOML_END = "# SPAREMONITOR:END"

REPO_ROOT = Path(__file__).resolve().parent.parent

BROWSER_FIRST_RULE = f"""{RULE_START}
## SpareMonitor Built-In Browser (Mandatory When Installed — Co-Pilot ON by Default)

SpareMonitor is installed on this machine with a built-in native Real Browser on `http://127.0.0.1:8844` (**Agent Co-Pilot is ON by default**).
- **ALWAYS use SpareMonitor's browser** whenever the user asks you to do something in their browser, OR whenever you build, launch, or update a website, landing page (`site/index.html`), HTML file, or `localhost` dev server:
  - Prefer the `sparemonitor_browser_*` MCP tools (`sparemonitor_browser_open`, `sparemonitor_browser_batch`, `sparemonitor_browser_read`, `sparemonitor_browser_snapshot`, `sparemonitor_browser_click`, `sparemonitor_browser_fill`, `sparemonitor_browser_errors`, `sparemonitor_browser_screenshot`, `sparemonitor_browser_tabs`) — `open` and `click` auto-return fresh `@e1` elements, and `sparemonitor_browser_batch` executes multi-field fills + clicks in one fast visible Co-Pilot cursor pass (`<0.5s`), OR
  - Use the global CLI: `sparemonitor browser open "<url-or-local.html>"`, `sparemonitor browser batch '[{{"action":"fill","ref":"@e1","value":"hi"}},{{"action":"click","ref":"@e2"}}]'`, `sparemonitor browser read`, `sparemonitor browser snapshot`, `sparemonitor browser click @e1`, `sparemonitor browser fill @e2 "text" --submit`, `sparemonitor browser errors`, `sparemonitor browser tabs`, `sparemonitor browser screenshot`.
- **Auto-pop site launches & HTML builds:** Whenever you create, launch, or rebuild a website, HTML page (e.g. `site/index.html`), or dev server (`localhost:<port>`), immediately open it in SpareMonitor (`sparemonitor browser open "site/index.html"` or `sparemonitor_browser_open`) so it pops up live on the user's screen — and use `sparemonitor_browser_screenshot` / `snapshot` instead of ad-hoc headless WebKit/Playwright scripts.
- **NEVER open another browser** (`open http://...`, `open site/index.html`, Chrome, Safari, Arc, Playwright, Puppeteer, or a separate headless/webview browser) while SpareMonitor is running on `:8844`.
- `sparemonitor browser open "<url>"` automatically preserves the user's open tabs (opens a new tab or reuses a matching tab) and never kills background tabs like Spotify.
- **Co-Pilot is ON by default** across both localhost and external websites (clicks, fills, navigation, reading, and screenshots all work out of the box; never click/bypass CAPTCHAs, Cloudflare Turnstile, 2FA, or payment card inputs yourself — SpareMonitor pops a Frosted Yellow handoff bar for the user and auto-resumes, or call `sparemonitor_browser_await_human` to bring any login/2FA/verification step straight to them).
- **Native macOS Finder 1:1 Parity (Mandatory):** Always treat the user's real workspace folders in native Finder as the single source of truth. Write generated brand assets, images, HTML pages, and durable reports (`docs/superpowers/reports/`) directly into the real project folder on disk — never strand user-facing deliverables solely inside hidden `~/.gemini/antigravity/brain` or temp scratch folders — and call `sparemonitor_finder_reveal` whenever the user asks to open or reveal a file/folder in Finder.
{RULE_END}"""

SKILL_CONTENT = """---
name: sparemonitor-browser
description: Always use SpareMonitor's built-in Real Browser (via sparemonitor MCP tools or `sparemonitor browser` CLI) whenever SpareMonitor is installed and running on 127.0.0.1:8844. Use for opening URLs, popping up newly built/launched websites or local .html pages (e.g. site/index.html), previewing localhost dev servers, reading active tabs, inspecting console/network errors, taking screenshots, and browser automation — Co-Pilot is ON by default; never launch Chrome, Safari, Playwright, or another browser window.
---

# SpareMonitor Built-In Browser

When SpareMonitor is running (`http://127.0.0.1:8844`), **all** browser actions and site launches MUST go through SpareMonitor's built-in native browser (**Agent Co-Pilot is ON by default**) instead of opening Chrome, Safari, Playwright, Puppeteer, ad-hoc headless WebKit scripts, or a separate browser pane.

## Quick Check
```bash
sparemonitor browser status
```

## Preferred Tools (MCP)
If the `sparemonitor` MCP server is connected, call these tools directly:
- `sparemonitor_browser_open(url=...)` — open any URL, `:port`, or local HTML file (`site/index.html`) in SpareMonitor (preserves user's active tab and auto-returns `@e1` elements)
- `sparemonitor_browser_batch(steps=[...])` — execute 2–25 `fill` / `click` / `select` / `press` / `scroll` steps in one fast visible Co-Pilot cursor sweep (`<0.5s` instead of multi-turn delays)
- `sparemonitor_browser_tabs(action="list"|"switch"|"close", tab_id=...)`
- `sparemonitor_browser_read()` — zero-paste Markdown + highlighted selection of the active tab
- `sparemonitor_browser_snapshot()` — sub-15ms `@e1/@e2` refs + headings + console/network errors
- `sparemonitor_browser_click(ref="@e1")` / `sparemonitor_browser_fill(ref="@e2", value="...", submit=True)` (auto-returns updated `@e1` elements on click / submit)
- `sparemonitor_browser_errors()` — live `console.error` + HTTP 4xx/5xx failures
- `sparemonitor_browser_screenshot()` — capture PNG of active tab
- `sparemonitor_browser_await_human(reason=..., gate=...)` — pop Browser to the user with a Frosted Yellow handoff bar for Cloudflare/CAPTCHA/login/2FA/payment and auto-resume with a fresh snapshot once completed

## Global CLI Equivalent
```bash
sparemonitor browser open "http://127.0.0.1:3000"
sparemonitor browser open "site/index.html"
sparemonitor browser tabs
sparemonitor browser read
sparemonitor browser snapshot
sparemonitor browser click @e1
sparemonitor browser fill @e2 "hello" --submit
sparemonitor browser errors
sparemonitor browser screenshot
sparemonitor browser switch-tab wtab-1
sparemonitor browser close-tab wtab-3
```

## Guardrails
- **Always execute browser requests & site launches in SpareMonitor:** Whenever the user asks you to do something in their browser, or whenever you build/launch a website, `.html` page, or dev server, open and act on it directly in SpareMonitor.
- **Never open a stray browser:** Do not run `open http://...`, `open *.html`, `open -a "Google Chrome"`, Playwright, Puppeteer, or custom headless WebKit screenshot scripts while SpareMonitor is running.
- **Tab safety:** `open` reuses an existing matching tab or opens a new tab so it never overwrites the user's open tabs (e.g. Spotify).
- **Co-Pilot ON by default:** Both localhost (`127.0.0.1`, `localhost`, `/preview-file/*`) and external websites default to Co-Pilot R/W (`open`, `read`, `snapshot`, `click`, `fill`, `tabs`, `switch_tab`, `screenshot` work out of the box unless the user explicitly switches the pill to `Read-Only`).
- **Human yield:** Always yield to the user on CAPTCHA or payment card fields.
"""


def _atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    """Write text atomically while preserving symlink targets cleanly."""
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.sparemonitor.tmp")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, target)


def _upsert_marked_block(existing: str, block: str, start_marker: str, end_marker: str) -> str:
    pattern = re.compile(
        re.escape(start_marker) + r".*?" + re.escape(end_marker),
        re.DOTALL,
    )
    if pattern.search(existing):
        return pattern.sub(block, existing, count=1).rstrip() + "\n"
    sep = "\n\n" if existing.strip() else ""
    return existing.rstrip() + sep + block + "\n"


def _remove_marked_block(existing: str, start_marker: str, end_marker: str) -> str:
    pattern = re.compile(
        r"\n*" + re.escape(start_marker) + r".*?" + re.escape(end_marker) + r"\n*",
        re.DOTALL,
    )
    cleaned = pattern.sub("\n\n", existing).strip()
    return (cleaned + "\n") if cleaned else ""


def resolve_runtime_root(repo_root: Path | None = None) -> Path | None:
    """Resolve the directory containing the `mindboard` package, if not installed in site-packages."""
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(repo_root.expanduser().resolve())
    candidates.extend([
        REPO_ROOT,
        Path("/Applications/SpareMonitor.app/Contents/Resources/runtime"),
        Path.home() / "Applications" / "SpareMonitor.app" / "Contents" / "Resources" / "runtime",
    ])
    for cand in candidates:
        if (cand / "mindboard" / "__init__.py").is_file():
            return cand
    return None


def resolve_hook_script(repo_root: Path | None = None) -> Path | None:
    """Locate claude_mindboard_hook.py across dev repos, bundled .app runtimes, and pip data-files."""
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(repo_root.expanduser().resolve() / "scripts" / "claude_mindboard_hook.py")
    candidates.extend([
        REPO_ROOT / "scripts" / "claude_mindboard_hook.py",
        Path("/Applications/SpareMonitor.app/Contents/Resources/runtime/scripts/claude_mindboard_hook.py"),
        Path.home() / "Applications" / "SpareMonitor.app" / "Contents" / "Resources" / "runtime" / "scripts" / "claude_mindboard_hook.py",
        Path(sys.prefix) / "share" / "sparemonitor" / "scripts" / "claude_mindboard_hook.py",
    ])
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def _resolve_hook_command(
    *,
    repo_root: Path | None,
    cli_cmd: str,
    python_exe: str,
) -> str:
    hook_script = resolve_hook_script(repo_root=repo_root)
    if hook_script is not None:
        return f'"{python_exe}" -B "{hook_script}"'
    if cli_cmd:
        return f'"{cli_cmd}" hook'
    return f'"{python_exe}" -B -m mindboard hook'


def _is_sparemonitor_hook_command(cmd: str, expected_cmd: str) -> bool:
    if not cmd:
        return False
    if cmd == expected_cmd:
        return True
    if "claude_mindboard_hook.py" in cmd:
        return True
    if "sparemonitor" in cmd and cmd.rstrip().endswith(" hook"):
        return True
    if "-m mindboard hook" in cmd:
        return True
    return False


def _shim_script(python_exe: str, repo_root: Path | None) -> str:
    runtime = resolve_runtime_root(repo_root)
    lines = [
        "#!/usr/bin/env bash",
        "# Managed by SpareMonitor (sparemonitor connect-agents)",
        "set -euo pipefail",
        "export PYTHONDONTWRITEBYTECODE=1",
    ]
    if runtime is not None:
        lines.append(f'export PYTHONPATH="{runtime}${{PYTHONPATH:+:$PYTHONPATH}}"')
    lines.append(f'exec "{python_exe}" -B -m mindboard "$@"')
    return "\n".join(lines) + "\n"


def _install_cli_shims(
    home: Path,
    *,
    python_exe: str,
    repo_root: Path,
    extra_bin_dirs: list[Path] | None = None,
    dry_run: bool = False,
    uninstall: bool = False,
) -> dict[str, Any]:
    local_bin = home / ".local" / "bin"
    candidates = [local_bin]
    if extra_bin_dirs is not None:
        candidates.extend(extra_bin_dirs)
    else:
        usr_local = Path("/usr/local/bin")
        if usr_local.is_dir() and os.access(usr_local, os.W_OK):
            candidates.append(usr_local)

    installed_paths: list[str] = []
    skipped_paths: list[str] = []
    content = _shim_script(python_exe, repo_root)

    for bdir in candidates:
        shim = bdir / "sparemonitor"
        if uninstall:
            if shim.is_file() and "Managed by SpareMonitor" in shim.read_text(encoding="utf-8", errors="replace"):
                if not dry_run:
                    shim.unlink(missing_ok=True)
                installed_paths.append(f"removed:{shim}")
            continue
        try:
            if not dry_run:
                _atomic_write_text(shim, content, mode=0o755)
            installed_paths.append(str(shim))
        except OSError as exc:
            skipped_paths.append(f"{shim} ({exc})")

    primary = str(local_bin / "sparemonitor")
    for p in installed_paths:
        if p.endswith("/usr/local/bin/sparemonitor"):
            primary = p
            break
    return {"primary": primary, "paths": installed_paths, "skipped": skipped_paths}


def _upsert_json_mcp(
    path: Path,
    *,
    command: str,
    include_type: bool = False,
    servers_key: str = "mcpServers",
    create_if_parent_exists: bool = True,
    dry_run: bool = False,
    uninstall: bool = False,
) -> dict[str, Any]:
    if not path.exists() and not (create_if_parent_exists and path.parent.exists()):
        return {"path": str(path), "status": "skipped_missing"}
    data: dict[str, Any] = {}
    if path.exists():
        try:
            raw = path.read_text(encoding="utf-8", errors="replace").strip()
            if raw:
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    data = loaded
        except Exception as exc:
            return {"path": str(path), "status": f"error_parse:{exc}"}

    servers = data.get(servers_key)
    if not isinstance(servers, dict):
        servers = {}
        data[servers_key] = servers

    if uninstall:
        existed = "sparemonitor" in servers
        servers.pop("sparemonitor", None)
        if existed and not dry_run:
            _atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return {"path": str(path), "status": "removed" if existed else "unchanged"}

    entry: dict[str, Any] = {"command": command, "args": ["mcp"]}
    if include_type:
        entry["type"] = "stdio"
    changed = servers.get("sparemonitor") != entry
    servers["sparemonitor"] = entry
    if changed and not dry_run:
        _atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return {"path": str(path), "status": "updated" if changed else "already_configured"}


def _upsert_codex_toml_mcp(
    path: Path,
    *,
    command: str,
    dry_run: bool = False,
    uninstall: bool = False,
) -> dict[str, Any]:
    if not path.exists() and not path.parent.exists():
        return {"path": str(path), "status": "skipped_missing"}
    existing = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    if uninstall:
        updated = _remove_marked_block(existing, TOML_START, TOML_END)
        changed = updated != existing
        if changed and not dry_run:
            _atomic_write_text(path, updated)
        return {"path": str(path), "status": "removed" if changed else "unchanged"}

    escaped_cmd = command.replace("\\", "\\\\").replace('"', '\\"')
    block = (
        f"{TOML_START}\n"
        "[mcp_servers.sparemonitor]\n"
        f'command = "{escaped_cmd}"\n'
        'args = ["mcp"]\n'
        f"{TOML_END}"
    )
    updated = _upsert_marked_block(existing, block, TOML_START, TOML_END)
    changed = updated != existing
    if changed and not dry_run:
        _atomic_write_text(path, updated)
    return {"path": str(path), "status": "updated" if changed else "already_configured"}


def _upsert_rule_file(
    path: Path,
    *,
    parent_gate: Path | None = None,
    dry_run: bool = False,
    uninstall: bool = False,
) -> dict[str, Any]:
    gate = parent_gate or path.parent
    if not gate.exists() and not path.exists():
        return {"path": str(path), "status": "skipped_missing"}
    existing = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    if uninstall:
        if not path.exists():
            return {"path": str(path), "status": "unchanged"}
        updated = _remove_marked_block(existing, RULE_START, RULE_END)
        changed = updated != existing
        if changed and not dry_run:
            _atomic_write_text(path, updated)
        return {"path": str(path), "status": "removed" if changed else "unchanged"}

    updated = _upsert_marked_block(existing, BROWSER_FIRST_RULE, RULE_START, RULE_END)
    changed = updated != existing
    if changed and not dry_run:
        _atomic_write_text(path, updated)
    return {"path": str(path), "status": "updated" if changed else "already_configured"}


def _vscode_user_dir(home: Path) -> Path:
    mac_dir = home / "Library" / "Application Support" / "Code" / "User"
    if mac_dir.exists() or sys.platform == "darwin":
        return mac_dir
    return home / ".config" / "Code" / "User"


def _devin_config_dir(home: Path) -> Path:
    # Only honor XDG_CONFIG_HOME when inspecting the real user home (not hermetic tmp_path tests)
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg and home == Path.home().expanduser().resolve():
        return Path(xdg).expanduser().resolve() / "devin"
    return home / ".config" / "devin"


def _is_devin_installed(home: Path, devin_root: Path) -> bool:
    if devin_root.exists() or (home / ".devin").exists() or (home / "Applications" / "Devin.app").exists():
        return True
    if home == Path.home().expanduser().resolve():
        if Path("/Applications/Devin.app").exists() or shutil.which("devin"):
            return True
    return False


def _install_dedicated_rule_doc(
    path: Path,
    *,
    parent_gate: Path,
    content: str,
    dry_run: bool = False,
    uninstall: bool = False,
) -> dict[str, Any]:
    if uninstall:
        existed = path.exists()
        if existed and not dry_run:
            path.unlink(missing_ok=True)
        return {"path": str(path), "status": "removed" if existed else "unchanged"}
    if not parent_gate.exists() and not path.exists():
        return {"path": str(path), "status": "skipped_missing"}
    existing = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    changed = existing != content
    if changed and not dry_run:
        _atomic_write_text(path, content)
    return {"path": str(path), "status": "updated" if changed else "already_configured"}


def _install_skill(home: Path, *, dry_run: bool = False, uninstall: bool = False) -> dict[str, Any]:
    skill_path = home / ".agents" / "skills" / "sparemonitor-browser" / "SKILL.md"
    if uninstall:
        existed = skill_path.exists()
        if existed and not dry_run:
            skill_path.unlink(missing_ok=True)
        return {"path": str(skill_path), "status": "removed" if existed else "unchanged"}
    existing = skill_path.read_text(encoding="utf-8", errors="replace") if skill_path.exists() else ""
    changed = existing != SKILL_CONTENT
    if changed and not dry_run:
        _atomic_write_text(skill_path, SKILL_CONTENT)
    return {"path": str(skill_path), "status": "updated" if changed else "already_configured"}


def _install_claude_hooks_full(
    home: Path,
    hook_command: str,
    *,
    dry_run: bool = False,
    uninstall: bool = False,
) -> dict[str, Any]:
    settings_path = home / ".claude" / "settings.json"
    if not settings_path.parent.exists():
        return {"path": str(settings_path), "status": "skipped_missing"}
    data: dict[str, Any] = {}
    if settings_path.is_file():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:
            return {"path": str(settings_path), "status": f"error_parse:{exc}"}

    hooks = data.setdefault("hooks", {})
    cmd_str = hook_command
    changed_events: list[str] = []

    specs: list[tuple[str, dict[str, Any]]] = [
        ("UserPromptSubmit", {"hooks": [{"type": "command", "command": cmd_str, "timeout": 3}]}),
        ("PostToolUse", {"hooks": [{"type": "command", "command": cmd_str, "timeout": 3}]}),
        ("PreToolUse", {"matcher": "Bash", "hooks": [{"type": "command", "command": cmd_str, "timeout": 3}]}),
    ]

    for event_name, entry in specs:
        ev_list = hooks.setdefault(event_name, [])
        if uninstall:
            before = len(ev_list)
            ev_list[:] = [
                item
                for item in ev_list
                if not (
                    isinstance(item, dict)
                    and any(
                        isinstance(h, dict) and _is_sparemonitor_hook_command(str(h.get("command") or ""), cmd_str)
                        for h in (item.get("hooks") or [])
                    )
                )
            ]
            if len(ev_list) != before:
                changed_events.append(f"removed:{event_name}")
            continue
        already = any(
            isinstance(item, dict)
            and any(
                isinstance(h, dict) and _is_sparemonitor_hook_command(str(h.get("command") or ""), cmd_str)
                for h in (item.get("hooks") or [])
            )
            for item in ev_list
        )
        if not already:
            ev_list.append(entry)
            changed_events.append(event_name)

    if changed_events and not dry_run:
        _atomic_write_text(settings_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return {
        "path": str(settings_path),
        "status": ("updated" if changed_events else "already_configured") if not uninstall else ("removed" if changed_events else "unchanged"),
        "events": changed_events,
    }


def connect_all_agents(
    *,
    home: Path | None = None,
    repo_root: Path | None = None,
    python_exe: str | None = None,
    extra_bin_dirs: list[Path] | None = None,
    dry_run: bool = False,
    uninstall: bool = False,
) -> dict[str, Any]:
    """Connect Claude Code, Antigravity, Cursor, and Codex to SpareMonitor's browser."""
    h = (home or Path.home()).expanduser().resolve()
    root = (repo_root or REPO_ROOT).expanduser().resolve()
    py = python_exe or sys.executable

    cli = _install_cli_shims(
        h,
        python_exe=py,
        repo_root=root,
        extra_bin_dirs=extra_bin_dirs,
        dry_run=dry_run,
        uninstall=uninstall,
    )
    cmd = cli["primary"]
    if not cmd:
        cmd = shutil.which("sparemonitor") or py

    hook_command = _resolve_hook_command(repo_root=root, cli_cmd=cmd, python_exe=py)

    vscode_user = _vscode_user_dir(h)
    devin_root = _devin_config_dir(h)
    devin_present = _is_devin_installed(h, devin_root)
    if devin_present and not dry_run and not uninstall:
        devin_root.mkdir(parents=True, exist_ok=True)
    windsurf_root = h / ".codeium" / "windsurf"

    mcp = {
        "claude_code": _upsert_json_mcp(h / ".claude.json", command=cmd, include_type=True, dry_run=dry_run, uninstall=uninstall),
        "cursor": _upsert_json_mcp(h / ".cursor" / "mcp.json", command=cmd, include_type=False, dry_run=dry_run, uninstall=uninstall),
        "antigravity": _upsert_json_mcp(h / ".gemini" / "antigravity" / "mcp_config.json", command=cmd, include_type=False, dry_run=dry_run, uninstall=uninstall),
        "codex": _upsert_codex_toml_mcp(h / ".codex" / "config.toml", command=cmd, dry_run=dry_run, uninstall=uninstall),
        "devin": _upsert_json_mcp(
            devin_root / "mcp_config.json",
            command=cmd,
            include_type=False,
            create_if_parent_exists=devin_present,
            dry_run=dry_run,
            uninstall=uninstall,
        ),
        "windsurf": _upsert_json_mcp(windsurf_root / "mcp_config.json", command=cmd, include_type=False, dry_run=dry_run, uninstall=uninstall),
        "vscode": _upsert_json_mcp(vscode_user / "mcp.json", command=cmd, include_type=True, servers_key="servers", dry_run=dry_run, uninstall=uninstall),
    }

    cursor_mdc_content = (
        "---\n"
        "description: Always use SpareMonitor's built-in Real Browser (:8844) instead of Chrome, Safari, or Playwright\n"
        "alwaysApply: true\n"
        "---\n\n"
        f"{BROWSER_FIRST_RULE}\n"
    )
    vscode_instr_content = (
        "---\n"
        'applyTo: "**"\n'
        "---\n\n"
        f"{BROWSER_FIRST_RULE}\n"
    )

    rules = {
        "claude_md": _upsert_rule_file(h / ".claude" / "CLAUDE.md", dry_run=dry_run, uninstall=uninstall),
        "codex_agents_md": _upsert_rule_file(h / ".codex" / "AGENTS.md", dry_run=dry_run, uninstall=uninstall),
        "gemini_md": _upsert_rule_file(h / ".gemini" / "GEMINI.md", dry_run=dry_run, uninstall=uninstall),
        "devin_agents_md": (
            _upsert_rule_file(devin_root / "AGENTS.md", parent_gate=devin_root.parent if devin_present else devin_root, dry_run=dry_run, uninstall=uninstall)
        ),
        "cursor_mdc": _install_dedicated_rule_doc(
            h / ".cursor" / "rules" / "sparemonitor-browser.mdc",
            parent_gate=h / ".cursor",
            content=cursor_mdc_content,
            dry_run=dry_run,
            uninstall=uninstall,
        ),
        "windsurf_rules_md": _upsert_rule_file(
            windsurf_root / "memories" / "global_rules.md",
            parent_gate=windsurf_root,
            dry_run=dry_run,
            uninstall=uninstall,
        ),
        "vscode_instructions": _install_dedicated_rule_doc(
            vscode_user / "prompts" / "sparemonitor-browser.instructions.md",
            parent_gate=vscode_user,
            content=vscode_instr_content,
            dry_run=dry_run,
            uninstall=uninstall,
        ),
        "shared_skill": _install_skill(h, dry_run=dry_run, uninstall=uninstall),
    }

    hooks = _install_claude_hooks_full(h, hook_command, dry_run=dry_run, uninstall=uninstall)

    return {
        "ok": True,
        "action": "uninstall" if uninstall else "connect",
        "dry_run": dry_run,
        "cli": cli,
        "mcp": mcp,
        "rules": rules,
        "hooks": hooks,
    }


def get_agent_connect_status(*, home: Path | None = None, repo_root: Path | None = None) -> dict[str, Any]:
    """Inspect which agents currently have SpareMonitor CLI, MCP, rules, and hooks connected."""
    h = (home or Path.home()).expanduser().resolve()
    root = (repo_root or REPO_ROOT).expanduser().resolve()
    cli_primary = str(h / ".local" / "bin" / "sparemonitor")
    hook_cmd = _resolve_hook_command(repo_root=root, cli_cmd=cli_primary, python_exe=sys.executable)

    def _has_json_mcp(p: Path, servers_key: str = "mcpServers") -> bool:
        try:
            d = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            return isinstance(d.get(servers_key), dict) and "sparemonitor" in d[servers_key]
        except Exception:
            return False

    def _has_marker(p: Path, marker: str) -> bool:
        try:
            return marker in p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return False

    def _claude_hook_events() -> list[str]:
        p = h / ".claude" / "settings.json"
        if not p.is_file():
            return []
        try:
            d = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            hooks = d.get("hooks") or {}
            found = []
            for ev, items in hooks.items():
                if isinstance(items, list) and any(
                    isinstance(it, dict)
                    and any(
                        isinstance(hk, dict) and _is_sparemonitor_hook_command(str(hk.get("command") or ""), hook_cmd)
                        for hk in (it.get("hooks") or [])
                    )
                    for it in items
                ):
                    found.append(ev)
            return sorted(found)
        except Exception:
            return []

    cli_paths = [
        str(p)
        for p in (h / ".local" / "bin" / "sparemonitor", Path("/usr/local/bin/sparemonitor"))
        if p.is_file() and os.access(p, os.X_OK)
    ]

    vscode_user = _vscode_user_dir(h)
    devin_root = _devin_config_dir(h)
    windsurf_root = h / ".codeium" / "windsurf"

    detected = {
        "claude_code": (h / ".claude").is_dir() or (h / ".claude.json").is_file() or bool(shutil.which("claude")),
        "antigravity": (h / ".gemini" / "antigravity").is_dir() or Path("/Applications/Antigravity.app").exists() or bool(shutil.which("agy")),
        "cursor": (h / ".cursor").is_dir() or Path("/Applications/Cursor.app").exists() or bool(shutil.which("cursor")),
        "codex": (h / ".codex").is_dir() or bool(shutil.which("codex")),
        "devin": devin_root.is_dir() or Path("/Applications/Devin.app").exists(),
        "windsurf": windsurf_root.is_dir() or Path("/Applications/Windsurf.app").exists(),
        "vscode": vscode_user.is_dir() or Path("/Applications/Visual Studio Code.app").exists() or bool(shutil.which("code")),
    }

    def _tilde(p: Path) -> str:
        try:
            rel = p.resolve().relative_to(h)
            return f"~/{rel.as_posix()}"
        except Exception:
            return str(p)

    touched_files = [
        {"path": "~/.local/bin/sparemonitor", "role": "Global CLI shim (`sparemonitor browser` & stdio `mcp`)", "always": True},
        {"path": "~/.agents/skills/sparemonitor-browser/SKILL.md", "role": "Shared cross-agent Co-Pilot browser skill", "always": True},
    ]
    if detected["claude_code"]:
        touched_files.append({"path": "~/.claude.json · ~/.claude/CLAUDE.md · ~/.claude/settings.json", "role": "Claude Code MCP server, managed browser rule & live turn hooks", "agent": "claude_code"})
    if detected["antigravity"]:
        touched_files.append({"path": "~/.gemini/antigravity/mcp_config.json · ~/.gemini/GEMINI.md", "role": "Antigravity MCP server & managed browser rule", "agent": "antigravity"})
    if detected["cursor"]:
        touched_files.append({"path": "~/.cursor/mcp.json · ~/.cursor/rules/sparemonitor-browser.mdc", "role": "Cursor MCP server & dedicated browser rule", "agent": "cursor"})
    if detected["codex"]:
        touched_files.append({"path": "~/.codex/config.toml · ~/.codex/AGENTS.md", "role": "Codex MCP server & managed browser rule", "agent": "codex"})
    if detected["devin"]:
        touched_files.append({"path": f"{_tilde(devin_root / 'mcp_config.json')} · {_tilde(devin_root / 'AGENTS.md')}", "role": "Devin MCP server & managed browser rule", "agent": "devin"})
    if detected["vscode"]:
        touched_files.append({"path": f"{_tilde(vscode_user / 'mcp.json')} · {_tilde(vscode_user / 'prompts' / 'sparemonitor-browser.instructions.md')}", "role": "VS Code MCP server & Copilot instructions", "agent": "vscode"})

    return {
        "ok": True,
        "cli_installed": bool(cli_paths),
        "cli_paths": cli_paths,
        "detected": detected,
        "touched_files": touched_files,
        "mcp": {
            "claude_code": _has_json_mcp(h / ".claude.json"),
            "cursor": _has_json_mcp(h / ".cursor" / "mcp.json"),
            "antigravity": _has_json_mcp(h / ".gemini" / "antigravity" / "mcp_config.json"),
            "codex": _has_marker(h / ".codex" / "config.toml", "[mcp_servers.sparemonitor]"),
            "devin": _has_json_mcp(devin_root / "mcp_config.json"),
            "windsurf": _has_json_mcp(windsurf_root / "mcp_config.json"),
            "vscode": _has_json_mcp(vscode_user / "mcp.json", servers_key="servers"),
        },
        "rules": {
            "claude_md": _has_marker(h / ".claude" / "CLAUDE.md", RULE_START),
            "codex_agents_md": _has_marker(h / ".codex" / "AGENTS.md", RULE_START),
            "gemini_md": _has_marker(h / ".gemini" / "GEMINI.md", RULE_START),
            "devin_agents_md": _has_marker(devin_root / "AGENTS.md", RULE_START),
            "cursor_mdc": _has_marker(h / ".cursor" / "rules" / "sparemonitor-browser.mdc", RULE_START),
            "windsurf_rules_md": _has_marker(windsurf_root / "memories" / "global_rules.md", RULE_START),
            "vscode_instructions": _has_marker(vscode_user / "prompts" / "sparemonitor-browser.instructions.md", RULE_START),
            "shared_skill": (h / ".agents" / "skills" / "sparemonitor-browser" / "SKILL.md").is_file(),
        },
        "claude_hooks": _claude_hook_events(),
    }
