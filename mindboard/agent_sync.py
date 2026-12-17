"""Bi-directional terminal agent sync bridge for SpareMonitor.

Every time the user edits a Markdown doc in SpareMonitor (inline edit, checkbox click,
or sidebar AI prompt), SpareMonitor writes a compact unified diff to a local inbox
(~/.cache/mindboard/agent_inbox.jsonl). Terminal agents (Claude Code via
UserPromptSubmit / PostToolUse hooks) consume unacknowledged edits for their
working directory in <20ms and receive exact diffs directly in context.
"""
from __future__ import annotations

import difflib
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

CACHE_DIR = Path.home() / ".cache" / "mindboard"
INBOX_PATH = CACHE_DIR / "agent_inbox.jsonl"
CURSORS_PATH = CACHE_DIR / "agent_cursors.json"


def _ensure_private_cache_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _write_private_file(target: Path, content: str, suffix: str) -> None:
    _ensure_private_cache_dir(target.parent)
    tmp = target.with_suffix(suffix)
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(tmp, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def compute_compact_diff(rel_path: str, old_text: str, new_text: str, *, max_lines: int = 36) -> tuple[str, int, int]:
    """Return (compact_unified_diff, added_count, removed_count)."""
    old_lines = (old_text or "").splitlines(keepends=True)
    new_lines = (new_text or "").splitlines(keepends=True)
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            n=2,
        )
    )
    added = sum(1 for l in diff_lines if l.startswith("+") and not l.startswith("+++"))
    removed = sum(1 for l in diff_lines if l.startswith("-") and not l.startswith("---"))
    if len(diff_lines) > max_lines:
        diff_lines = diff_lines[:max_lines] + [f"... ({len(diff_lines) - max_lines} more diff lines)\n"]
    return "".join(diff_lines).strip(), added, removed


def record_mindboard_edit(
    workspace_root: str,
    rel_path: str,
    old_content: str,
    new_content: str,
    *,
    source: str = "mindboard_edit",
    inbox_path: Path | None = None,
) -> dict[str, Any] | None:
    """Append a structured unified-diff event when SpareMonitor edits a repo .md file."""
    if old_content == new_content:
        return None
    diff_text, added, removed = compute_compact_diff(rel_path, old_content, new_content)
    event = {
        "id": f"mb-{int(time.time() * 1000)}",
        "ts": time.time(),
        "at": _now_iso(),
        "workspace_root": str(Path(workspace_root).expanduser().resolve()),
        "rel_path": rel_path,
        "source": source,
        "added": added,
        "removed": removed,
        "diff": diff_text,
    }
    target = inbox_path or INBOX_PATH
    try:
        existing_lines: list[str] = []
        if target.is_file():
            existing_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()[-99:]
        existing_lines.append(json.dumps(event, ensure_ascii=False))
        _write_private_file(target, "\n".join(existing_lines) + "\n", ".jsonl.tmp")
    except OSError:
        pass
    return event


def record_calendar_completion(
    workspace_root: str,
    title: str,
    *,
    done: bool,
    rel_path: str = "",
    date_str: str = "",
    inbox_path: Path | None = None,
) -> dict[str, Any] | None:
    """Record an explicit Calendar done/reopened event into the terminal agent inbox."""
    if not workspace_root or not title:
        return None
    status_word = "DONE" if done else "REOPENED"
    date_tag = date_str or datetime.now().astimezone().strftime("%Y-%m-%d")
    event = {
        "id": f"mb-cal-{int(time.time() * 1000)}",
        "ts": time.time(),
        "at": _now_iso(),
        "workspace_root": str(Path(workspace_root).expanduser().resolve()),
        "rel_path": rel_path or "SpareMonitor Calendar",
        "source": "mindboard_calendar",
        "calendar_title": title,
        "calendar_done": bool(done),
        "calendar_date": date_tag,
        "added": 1 if done else 0,
        "removed": 0 if done else 1,
        "diff": f"{'+' if done else '-'} [{status_word} {date_tag}] {title}",
    }
    target = inbox_path or INBOX_PATH
    try:
        existing_lines: list[str] = []
        if target.is_file():
            existing_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()[-99:]
        existing_lines.append(json.dumps(event, ensure_ascii=False))
        _write_private_file(target, "\n".join(existing_lines) + "\n", ".jsonl.tmp")
    except OSError:
        pass
    return event


def _paths_match(cwd: str, workspace_root: str) -> bool:
    if not cwd or not workspace_root:
        return False
    try:
        c = Path(cwd).expanduser().resolve()
        w = Path(workspace_root).expanduser().resolve()
        return c == w or c.is_relative_to(w) or w.is_relative_to(c)
    except Exception:
        return False


def _load_cursors(path: Path) -> dict[str, float]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): float(v) for k, v in data.items()}
    except Exception:
        pass
    return {}


def _save_cursors(path: Path, cursors: dict[str, float]) -> None:
    try:
        # Prune oldest session cursors if huge
        if len(cursors) > 150:
            newest = sorted(cursors.items(), key=lambda kv: kv[1], reverse=True)[:120]
            cursors = dict(newest)
        _write_private_file(path, json.dumps(cursors, indent=2), ".json.tmp")
    except OSError:
        pass


def consume_pending_edits(
    cwd: str,
    session_id: str,
    *,
    inbox_path: Path | None = None,
    cursors_path: Path | None = None,
    max_age_seconds: int = 3600,
) -> list[dict[str, Any]]:
    """Return unacknowledged SpareMonitor edits for this workspace & advance this session's cursor."""
    inbox = inbox_path or INBOX_PATH
    cpath = cursors_path or CURSORS_PATH
    if not inbox.is_file() or not cwd:
        return []

    cursors = _load_cursors(cpath)
    sid = (session_id or "default").strip()
    now_ts = time.time()
    since_ts = cursors.get(sid, now_ts - max_age_seconds)

    matched: list[dict[str, Any]] = []
    max_seen_ts = since_ts
    try:
        for line in inbox.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = float(ev.get("ts") or 0.0)
            if ts <= since_ts:
                continue
            if _paths_match(cwd, str(ev.get("workspace_root") or "")):
                matched.append(ev)
                if ts > max_seen_ts:
                    max_seen_ts = ts
    except OSError:
        return []

    if matched:
        cursors[sid] = max_seen_ts
        _save_cursors(cpath, cursors)
    elif sid not in cursors:
        cursors[sid] = now_ts
        _save_cursors(cpath, cursors)

    return matched


def format_agent_notice(events: list[dict[str, Any]]) -> str:
    """Format SpareMonitor edits & Calendar completions as crisp system context for terminal agents."""
    if not events:
        return ""
    cal_events = [ev for ev in events if ev.get("source") == "mindboard_calendar" and ev.get("calendar_title")]
    file_events = [ev for ev in events if not (ev.get("source") == "mindboard_calendar" and ev.get("calendar_title"))]

    blocks: list[str] = []
    if cal_events:
        blocks.append(
            "[SpareMonitor Calendar Sync] The user updated task completion directly in SpareMonitor Calendar. "
            "Treat DONE items as ALREADY COMPLETED by the user — do NOT assume they are pending or ask the user to do them again:"
        )
        # Keep latest state per calendar title
        latest_cal: dict[str, dict[str, Any]] = {}
        for ev in cal_events:
            latest_cal[str(ev.get("calendar_title") or "")] = ev
        for title, ev in latest_cal.items():
            done = bool(ev.get("calendar_done"))
            dtag = ev.get("calendar_date") or ev.get("at", "")[:10]
            rel = ev.get("rel_path") or ""
            where = f" (synced to `{rel}`)" if rel and rel not in ("SpareMonitor Calendar", "Mindboard Calendar") else ""
            if done:
                blocks.append(f"- COMPLETED ({dtag}): \"{title}\"{where}")
            else:
                blocks.append(f"- REOPENED ({dtag}): \"{title}\"{where}")

    if file_events:
        if blocks:
            blocks.append("")
        blocks.append(
            "[SpareMonitor Live Sync] The user edited Markdown directly from SpareMonitor. "
            "Honor these updated files as the latest source of truth (re-read if needed):"
        )
        # Keep latest event per file if the user auto-saved multiple times in a row
        latest_by_file: dict[str, dict[str, Any]] = {}
        for ev in file_events:
            latest_by_file[str(ev.get("rel_path") or "")] = ev

        for rel, ev in latest_by_file.items():
            added = ev.get("added", 0)
            removed = ev.get("removed", 0)
            src = ev.get("source", "mindboard_edit")
            at = ev.get("at", "")
            blocks.append(f"\n- File: `{rel}` (+{added}/-{removed} lines via {src} at {at})")
            diff_txt = str(ev.get("diff") or "").strip()
            if diff_txt:
                blocks.append(f"```diff\n{diff_txt}\n```")
    return "\n".join(blocks)


def install_claude_hooks(
    hook_script_path: Path,
    *,
    settings_path: Path | None = None,
) -> dict[str, Any]:
    """Idempotently install SpareMonitor UserPromptSubmit + PostToolUse hooks into ~/.claude/settings.json."""
    target = settings_path or (Path.home() / ".claude" / "settings.json")
    data: dict[str, Any] = {}
    if target.is_file():
        data = json.loads(target.read_text(encoding="utf-8"))

    hooks = data.setdefault("hooks", {})
    cmd_str = str(hook_script_path.resolve())
    entry = {
        "hooks": [
            {
                "type": "command",
                "command": cmd_str,
                "timeout": 3,
            }
        ]
    }

    installed_events: list[str] = []
    for event_name in ("UserPromptSubmit", "PostToolUse"):
        ev_list = hooks.setdefault(event_name, [])
        already = any(
            isinstance(item, dict)
            and any(
                isinstance(h, dict) and h.get("command") == cmd_str
                for h in (item.get("hooks") or [])
            )
            for item in ev_list
        )
        if not already:
            ev_list.append(entry)
            installed_events.append(event_name)

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return {"ok": True, "settings_path": str(target), "installed": installed_events, "command": cmd_str}
