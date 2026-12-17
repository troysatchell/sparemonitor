"""Live Project Calendar & Timeline Engine for SpareMonitor.

Combines:
1. Auto-extracted project dates, multi-day stage timelines, targets, and checkboxes
   straight from active repo Markdown files (ROADMAP.md, HANDOFF.md, etc.) — so
   your calendar never goes stale when you plan in chat.
2. Founder-created manual dates, project timelines, and to-dos persisted atomically
   in `~/.mindboard/.mindboard-calendar.json`.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

from mindboard.agent_sync import record_calendar_completion
from mindboard.store import write_workspace_doc

_TIMELINE_FILE_CACHE_LOCK = threading.Lock()
_TIMELINE_FILE_CACHE: dict[tuple[str, str], tuple[int, int, list[dict[str, Any]]]] = {}
_LOCAL_USER_FIRST_NAME_LOCK = threading.Lock()
_LOCAL_USER_FIRST_NAME: str | None = None


def _get_local_user_first_name() -> str:
    """Derive the local git user's first name once (cached) for human-owner detection."""
    global _LOCAL_USER_FIRST_NAME
    if _LOCAL_USER_FIRST_NAME is not None:
        return _LOCAL_USER_FIRST_NAME
    with _LOCAL_USER_FIRST_NAME_LOCK:
        if _LOCAL_USER_FIRST_NAME is not None:
            return _LOCAL_USER_FIRST_NAME
        first = ""
        try:
            res = subprocess.run(
                ["git", "config", "--get", "user.name"],
                capture_output=True,
                text=True,
                timeout=1.0,
                check=False,
            )
            raw_name = (res.stdout or "").strip()
            if raw_name:
                tok = re.sub(r"[^a-zA-Z0-9_-]", "", raw_name.split()[0]).lower()
                if len(tok) >= 2:
                    first = tok
        except Exception:
            first = ""
        _LOCAL_USER_FIRST_NAME = first
        return first


def _build_human_only_patterns() -> tuple[re.Pattern[str], re.Pattern[str]]:
    first = _get_local_user_first_name()
    extra = f"|{re.escape(first)}" if first else ""
    extra_only = f"|{re.escape(first)} only" if first else ""
    owner_re = re.compile(rf"\b(founder|owner|human|you|me|manual|only i{extra})\b", re.I)
    only_re = re.compile(rf"\b(human only|founder only|owner only|only you|manual only|manual{extra_only})\b", re.I)
    return owner_re, only_re

MONTH_MAP: dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

WEEKDAY_RE = r"(?:Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun)"
MONTH_RE = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"


def _clean_md(text: str) -> str:
    s = (text or "").strip()
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _detect_base_year_month(raw_md: str, today: date) -> tuple[int, int]:
    """Infer the document's anchor (year, month) from headers like 'Locked 2026-12-11' or 'Fri 19 Dec'."""
    m_iso = re.search(r"\b(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b", raw_md[:1200])
    if m_iso:
        return (int(m_iso.group(1)), int(m_iso.group(2)))
    m_mon = re.search(rf"\b\d{{1,2}}\s+({MONTH_RE})\b|\b({MONTH_RE})\s+\d{{1,2}}\b", raw_md[:1200], re.I)
    if m_mon:
        mon_tok = (m_mon.group(1) or m_mon.group(2) or "").lower()
        if mon_tok in MONTH_MAP:
            return (today.year, MONTH_MAP[mon_tok])
    return (today.year, today.month)


def _parse_date_expression(expr: str, base_year: int, base_month: int) -> list[tuple[date, date]]:
    """Parse expressions like 'Fri 12 – Mon 15', 'Fri 19 →', 'Mon 22, Mon 29', 'Thu 18 Dec', '2026-12-19'.

    Returns a list of (start_date, end_date) spans.
    """
    s = _clean_md(expr)
    if not s:
        return []

    # Comma-separated multiple dates like "Mon 22, Mon 29"
    if "," in s and not re.search(r"\d{4}", s):
        parts = [p.strip() for p in s.split(",") if p.strip()]
        if len(parts) >= 2:
            spans: list[tuple[date, date]] = []
            for p in parts:
                spans.extend(_parse_date_expression(p, base_year, base_month))
            if spans:
                return spans

    # ISO range or single ISO date: 2026-12-15 or 2026-12-15 – 2026-12-19
    iso_matches = re.findall(r"\b(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b", s)
    if iso_matches:
        d1 = _safe_date(int(iso_matches[0][0]), int(iso_matches[0][1]), int(iso_matches[0][2]))
        if d1:
            if len(iso_matches) >= 2:
                d2 = _safe_date(int(iso_matches[1][0]), int(iso_matches[1][1]), int(iso_matches[1][2]))
                return [(d1, d2 if d2 and d2 >= d1 else d1)]
            return [(d1, d1)]

    # Range with dash/en-dash: "Thu 11 – Fri 12" / "Sat 13 – Tue 16" / "Dec 13 - Dec 16"
    m_range = re.split(r"\s*[–—-]\s*", s, maxsplit=1)
    if len(m_range) == 2 and m_range[0] and m_range[1]:
        left = _parse_single_date(m_range[0], base_year, base_month)
        right = _parse_single_date(m_range[1], base_year, left.month if left else base_month)
        if left and right:
            if right < left:
                # Month wrap (e.g. Dec 30 – Jan 2)
                ny = left.year + (1 if left.month == 12 else 0)
                nm = 1 if left.month == 12 else left.month + 1
                wrapped = _safe_date(ny, nm, right.day)
                if wrapped:
                    right = wrapped
            return [(left, max(left, right))]

    single = _parse_single_date(s, base_year, base_month)
    if single:
        return [(single, single)]
    return []


def _parse_single_date(token: str, base_year: int, base_month: int) -> date | None:
    s = re.sub(r"[→←•]+", "", token or "").strip()
    if not s:
        return None
    # "Thu 18 Dec" or "18 Dec 2026" or "18 Dec"
    m_dm = re.search(rf"\b(\d{{1,2}})\s+({MONTH_RE})(?:\s+(20\d{{2}}))?\b", s, re.I)
    if m_dm:
        day = int(m_dm.group(1))
        mon = MONTH_MAP.get(m_dm.group(2).lower(), base_month)
        yr = int(m_dm.group(3)) if m_dm.group(3) else base_year
        return _safe_date(yr, mon, day)
    # "Dec 18" or "Dec 18, 2026"
    m_md = re.search(rf"\b({MONTH_RE})\s+(\d{{1,2}})(?:,?\s+(20\d{{2}}))?\b", s, re.I)
    if m_md:
        mon = MONTH_MAP.get(m_md.group(1).lower(), base_month)
        day = int(m_md.group(2))
        yr = int(m_md.group(3)) if m_md.group(3) else base_year
        return _safe_date(yr, mon, day)
    # "Fri 19" / "Mon 15" (weekday + day using anchor month)
    m_wd = re.search(rf"\b{WEEKDAY_RE}\.?\s+(\d{{1,2}})\b", s, re.I)
    if m_wd:
        return _safe_date(base_year, base_month, int(m_wd.group(1)))
    return None


def _project_label_for_root(root: Path) -> str:
    name = root.name.strip().lower()
    if name in ("mindboard", "sparemonitor"):
        return "SpareMonitor"
    return root.name.strip() or "project"


def _doc_bubble_id(root: Path, rel_path: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", rel_path.lower()).strip("-")[:56]
    proj = _project_label_for_root(root).lower()
    return f"{re.sub(r'[^a-z0-9]+', '-', proj)}-md-{slug}"


def _classify_owner(owner_text: str, title_text: str = "") -> tuple[str, bool, str]:
    """Classify task ownership into (owner, human_only, owner_label).

    - ("me", True, "Only you"): strictly founder/human work agents cannot do
    - ("shared", False, "You + agents"): founder gate/pick paired with agent prep
    - ("agent", False, "Agent"): background coding/build work owned by agents
    """
    raw = f"{owner_text or ''}".strip().lower()
    t_low = f"{title_text or ''}".strip().lower()
    human_owner_re, human_only_re = _build_human_only_patterns()
    has_human = bool(human_owner_re.search(raw))
    has_agent = bool(re.search(r"\b(agents?|claude|antigravity|codex|ai|bot|overnight)\b", raw))

    if has_human and not has_agent:
        return ("me", True, "Only you")
    if has_human and has_agent:
        return ("shared", False, "You + agents")
    if has_agent and not has_human:
        return ("agent", False, "Agent")

    # Fallback: check title cues
    if human_only_re.search(t_low):
        return ("me", True, "Only you")
    if re.search(r"\b(agents? overnight|agent build|automated)\b", t_low):
        return ("agent", False, "Agent")
    return ("shared", False, "Milestone")


def _parse_repo_timeline_file(
    fpath: Path,
    root: Path,
    rel: str,
    proj: str,
    today: date,
) -> list[dict[str, Any]]:
    """Parse a single planning Markdown file with an `(mtime_ns, size)` cache."""
    try:
        st = fpath.stat()
    except OSError:
        return []
    cache_key = (str(fpath), today.isoformat())
    with _TIMELINE_FILE_CACHE_LOCK:
        hit = _TIMELINE_FILE_CACHE.get(cache_key)
        if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
            return [dict(it) for it in hit[2]]

    try:
        raw = fpath.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    file_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    base_year, base_month = _detect_base_year_month(raw, today)
    bubble_id = _doc_bubble_id(root, rel)
    lines = raw.splitlines()
    _, human_only_re = _build_human_only_patterns()

    # 1. Parse Markdown tables containing Dates / By columns (ROADMAP stages & targets!)
    i = 0
    while i < len(lines):
        ln = lines[i].strip()
        if ln.startswith("|") and ln.endswith("|") and i + 2 < len(lines) and re.match(r"^\|[\s:|-]+\|$", lines[i + 1].strip()):
            headers = [_clean_md(c).lower() for c in ln.strip("|").split("|")]
            date_col = -1
            for idx, h in enumerate(headers):
                if h in ("dates", "date", "by", "when", "due", "deadline", "target date"):
                    date_col = idx
                    break
            if date_col >= 0:
                j = i + 2
                while j < len(lines) and lines[j].strip().startswith("|") and lines[j].strip().endswith("|"):
                    cells = [_clean_md(c) for c in lines[j].strip("|").split("|")]
                    if date_col < len(cells):
                        spans = _parse_date_expression(cells[date_col], base_year, base_month)
                        if spans:
                            # Build crisp human title & detail from row columns
                            is_target = headers[date_col] == "by"
                            stage_col = headers.index("stage") if "stage" in headers else -1
                            num_col = headers.index("#") if "#" in headers else -1
                            done_col = headers.index("done when") if "done when" in headers else -1
                            note_col = headers.index("note") if "note" in headers else -1
                            owner_col = headers.index("owner") if "owner" in headers else -1
                            owner_raw = cells[owner_col] if (owner_col >= 0 and owner_col < len(cells)) else ""

                            if stage_col >= 0 and stage_col < len(cells):
                                raw_stage_cell = cells[stage_col]
                                row_done = "✅" in raw_stage_cell or "[DONE" in raw_stage_cell.upper()
                                clean_stage_cell = re.sub(r"^\s*(?:✅\s*|\[DONE[^\]]*\]\s*)+", "", raw_stage_cell, flags=re.I).strip()
                                stage_name = re.sub(r"\s*\([^)]*\)\s*", " ", clean_stage_cell).strip()
                                num_prefix = f"Stage {cells[num_col]} · " if (num_col >= 0 and num_col < len(cells) and cells[num_col].isdigit()) else ""
                                title = f"{num_prefix}{stage_name}"
                                detail = cells[done_col] if (done_col >= 0 and done_col < len(cells)) else ""
                                kind = "launch" if "launch" in stage_name.lower() else "stage"
                                owner, human_only, owner_label = _classify_owner(owner_raw, f"{clean_stage_cell} {detail}")
                                src_match = stage_name
                            elif is_target:
                                parts = [f"{cells[k]} {headers[k]}" for k in range(len(cells)) if k != date_col and k != note_col and cells[k] and cells[k] not in ("—", "-", "0")]
                                raw_note = cells[note_col] if (note_col >= 0 and note_col < len(cells)) else ""
                                row_done = "✅" in raw_note or "[DONE" in raw_note.upper() or any("✅" in c for c in cells)
                                note = re.sub(r"^\s*(?:✅\s*|\[DONE[^\]]*\]\s*)+", "", raw_note, flags=re.I).strip()
                                title = note if note else (" + ".join(parts) or "Target milestone")
                                if note and parts:
                                    title = f"{note.capitalize()} ({', '.join(parts)})"
                                detail = " · ".join(parts)
                                kind = "launch" if "first paying" in title.lower() else "target"
                                owner, human_only, owner_label = ("shared", False, "Target")
                                src_match = cells[date_col]
                            else:
                                other = [cells[k] for k in range(len(cells)) if k != date_col and cells[k]]
                                raw_first = other[0] if other else cells[date_col]
                                row_done = "✅" in raw_first or "[DONE" in raw_first.upper()
                                title = re.sub(r"^\s*(?:✅\s*|\[DONE[^\]]*\]\s*)+", "", raw_first, flags=re.I).strip()
                                detail = " · ".join(other[1:]) if len(other) > 1 else ""
                                kind = "milestone"
                                owner, human_only, owner_label = _classify_owner(owner_raw, f"{title} {detail}")
                                src_match = title

                            for s_idx, (d_start, d_end) in enumerate(spans):
                                raw_key = f"{proj}:{rel}:{title}:{d_start.isoformat()}:{s_idx}"
                                item_id = f"auto-{hashlib.sha1(raw_key.encode('utf-8')).hexdigest()[:10]}"
                                if item_id in seen_ids:
                                    continue
                                seen_ids.add(item_id)
                                file_items.append(
                                    {
                                        "id": item_id,
                                        "title": title,
                                        "detail": detail,
                                        "start_date": d_start.isoformat(),
                                        "end_date": d_end.isoformat(),
                                        "kind": kind,
                                        "owner": owner,
                                        "human_only": human_only,
                                        "owner_label": owner_label,
                                        "project": proj,
                                        "source": "roadmap" if "roadmap" in rel.lower() else "doc",
                                        "source_kind": "table_row",
                                        "source_key": src_match,
                                        "doc_path": rel,
                                        "doc_root": str(root),
                                        "bubble_id": bubble_id,
                                        "done": row_done,
                                        "editable": False,
                                    }
                                )
                    j += 1
                i = j
                continue
        i += 1

    # 2. Extract explicit human-only ("Only you" / "Founder only" / local git user only) action bullets!
    in_human_only_sec = False
    human_sec_name = ""
    for ln in lines:
        s = ln.strip()
        m_hdr = re.match(r"^#{2,4}\s+(.+)$", s)
        if m_hdr:
            h_txt = _clean_md(m_hdr.group(1))
            in_human_only_sec = bool(human_only_re.search(h_txt))
            human_sec_name = h_txt
            continue
        if not in_human_only_sec:
            continue
        m_hbul = re.match(r"^[-*+]\s+\*\*([^*:]+):?\*\*:?\s*(.+)$", s)
        if not m_hbul:
            continue
        label = _clean_md(m_hbul.group(1)).rstrip(":")
        raw_body = _clean_md(m_hbul.group(2))
        explicit_done = bool(re.search(r"(?:^\[DONE[^\]]*\]|✅)", raw_body, re.I))
        body = re.sub(r"^\s*(?:✅\s*|\[DONE[^\]]*\]\s*)+", "", raw_body, flags=re.I).strip()
        low_body = body.lower()
        # Detect already-completed items like "locked & bought 2026-12-11" unless there's still a remaining action
        is_done = explicit_done or (
            bool(re.search(r"\b(locked\s*&\s*bought|already bought|completed|done)\b", low_body))
            and not bool(re.search(r"\b(match on|apply now|email them|still|todo)\b", low_body))
        )
        first_sent = re.split(r"(?<=[.!?])\s+", body)[0][:110]
        todo_title = f"{label}: {first_sent}" if len(first_sent) <= 78 else f"{label}: {first_sent[:75].rsplit(' ', 1)[0]}…"
        raw_key = f"{proj}:{rel}:human:{label.lower()}"
        item_id = f"auto-{hashlib.sha1(raw_key.encode('utf-8')).hexdigest()[:10]}"
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)
        file_items.append(
            {
                "id": item_id,
                "title": todo_title,
                "detail": f"{human_sec_name} — {body}",
                "start_date": today.isoformat(),
                "end_date": today.isoformat(),
                "kind": "todo",
                "owner": "me",
                "human_only": True,
                "owner_label": "Only you",
                "project": proj,
                "source": "roadmap" if "roadmap" in rel.lower() else "doc",
                "source_kind": "human_bullet",
                "source_key": label,
                "doc_path": rel,
                "doc_root": str(root),
                "bubble_id": bubble_id,
                "done": is_done,
                "editable": False,
            }
        )

    # 3. Parse explicit Markdown checkboxes with dates (e.g. "- [ ] Ship staging by Dec 15")
    for ln in lines:
        m_chk = re.match(r"^\s*[-*+]\s+\[([ xX])\]\s+(.+)$", ln)
        if not m_chk:
            continue
        done = m_chk.group(1).lower() == "x"
        body = _clean_md(m_chk.group(2))
        spans = _parse_date_expression(body, base_year, base_month)
        if not spans:
            continue
        d_start, d_end = spans[0]
        owner, human_only, owner_label = _classify_owner(body, body)
        if owner == "shared":
            owner, human_only, owner_label = ("me", True, "Only you")
        raw_key = f"{proj}:{rel}:chk:{body[:60]}:{d_start.isoformat()}"
        item_id = f"auto-{hashlib.sha1(raw_key.encode('utf-8')).hexdigest()[:10]}"
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)
        file_items.append(
            {
                "id": item_id,
                "title": body[:120],
                "detail": f"From {rel}",
                "start_date": d_start.isoformat(),
                "end_date": d_end.isoformat(),
                "kind": "todo",
                "owner": owner,
                "human_only": human_only,
                "owner_label": owner_label,
                "project": proj,
                "source": "doc",
                "source_kind": "checkbox",
                "source_key": body[:80],
                "doc_path": rel,
                "doc_root": str(root),
                "bubble_id": bubble_id,
                "done": done,
                "editable": False,
            }
        )

    with _TIMELINE_FILE_CACHE_LOCK:
        if len(_TIMELINE_FILE_CACHE) > 256:
            _TIMELINE_FILE_CACHE.clear()
        _TIMELINE_FILE_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, file_items)
    return [dict(it) for it in file_items]


def extract_repo_timeline_items(workspaces: list[str], *, today: date | None = None) -> list[dict[str, Any]]:
    """Scan key planning Markdown files across workspaces for real dates, stages, targets & todos."""
    today = today or date.today()
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    candidate_rels = (
        "docs/ROADMAP.md",
        "ROADMAP.md",
        "docs/HANDOFF.md",
        "HANDOFF.md",
        "docs/guides/clip-pipeline.md",
        "docs/LAUNCH_STORY.md",
    )

    for ws_str in workspaces:
        root = Path(ws_str).expanduser().resolve()
        if not root.is_dir():
            continue
        proj = _project_label_for_root(root)

        for rel in candidate_rels:
            fpath = root / rel
            if not fpath.is_file():
                continue
            for it in _parse_repo_timeline_file(fpath, root, rel, proj, today):
                iid = str(it.get("id") or "")
                if iid and iid not in seen_ids:
                    seen_ids.add(iid)
                    items.append(it)

    return items


class CalendarStore:
    """Thread-safe atomic JSON persistence for manual calendar events, timelines, and to-dos."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def _load(self) -> dict[str, Any]:
        with self._lock:
            if not self.path.is_file():
                return {"items": [], "auto_done": {}, "auto_hidden": []}
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("items", [])
                    data.setdefault("auto_done", {})
                    data.setdefault("auto_hidden", [])
                    return data
            except Exception:
                pass
            return {"items": [], "auto_done": {}, "auto_hidden": []}

    def _save(self, data: dict[str, Any]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)

    def add_item(
        self,
        *,
        title: str,
        start_date: str,
        end_date: str = "",
        kind: str = "event",
        project: str = "",
        detail: str = "",
    ) -> dict[str, Any]:
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("title is required")
        # Validate ISO date format
        s_date = date.fromisoformat((start_date or date.today().isoformat()).strip()[:10])
        e_date = s_date
        if (end_date or "").strip():
            parsed_end = date.fromisoformat(end_date.strip()[:10])
            if parsed_end >= s_date:
                e_date = parsed_end
        valid_kinds = ("event", "todo", "milestone", "deadline", "launch", "stage")
        clean_kind = kind.strip().lower() if (kind or "").strip().lower() in valid_kinds else "event"
        item = {
            "id": f"cal-{uuid.uuid4().hex[:8]}",
            "title": clean_title[:140],
            "detail": (detail or "").strip()[:320],
            "start_date": s_date.isoformat(),
            "end_date": e_date.isoformat(),
            "kind": clean_kind,
            "owner": "me",
            "human_only": True,
            "owner_label": "Only you",
            "project": (project or "").strip()[:40],
            "source": "manual",
            "doc_path": "",
            "doc_root": "",
            "bubble_id": "",
            "done": False,
            "editable": True,
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        with self._lock:
            data = self._load()
            data["items"].append(item)
            self._save(data)
        return item

    def update_item(self, item_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            data = self._load()
            for it in data["items"]:
                if it.get("id") == item_id:
                    if "title" in patch and str(patch["title"]).strip():
                        it["title"] = str(patch["title"]).strip()[:140]
                    if "detail" in patch:
                        it["detail"] = str(patch["detail"] or "").strip()[:320]
                    if "done" in patch:
                        it["done"] = bool(patch["done"])
                    if "start_date" in patch and str(patch["start_date"]).strip():
                        sd = date.fromisoformat(str(patch["start_date"]).strip()[:10])
                        it["start_date"] = sd.isoformat()
                        if it.get("end_date", "") < it["start_date"]:
                            it["end_date"] = it["start_date"]
                    if "end_date" in patch and str(patch["end_date"]).strip():
                        ed = date.fromisoformat(str(patch["end_date"]).strip()[:10])
                        if ed.isoformat() >= it.get("start_date", ""):
                            it["end_date"] = ed.isoformat()
                    if "kind" in patch and str(patch["kind"]).strip().lower() in ("event", "todo", "milestone", "deadline", "launch", "stage"):
                        it["kind"] = str(patch["kind"]).strip().lower()
                    self._save(data)
                    return it
            # Allow toggling completion state on auto-extracted roadmap/doc items!
            if item_id.startswith("auto-") and "done" in patch:
                data["auto_done"][item_id] = bool(patch["done"])
                self._save(data)
                return {"id": item_id, "done": bool(patch["done"])}
        return None

    def delete_item(self, item_id: str) -> bool:
        with self._lock:
            data = self._load()
            before = len(data["items"])
            data["items"] = [it for it in data["items"] if it.get("id") != item_id]
            if len(data["items"]) != before:
                self._save(data)
                return True
            if item_id.startswith("auto-") and item_id not in data["auto_hidden"]:
                data["auto_hidden"].append(item_id)
                self._save(data)
                return True
        return False

    def build_payload(self, workspaces: list[str], *, today: date | None = None, include_auto: bool = True) -> dict[str, Any]:
        today = today or date.today()
        today_iso = today.isoformat()
        with self._lock:
            data = self._load()
            manual_items = []
            for raw_it in data.get("items", []):
                it = dict(raw_it)
                it.setdefault("owner", "me")
                it.setdefault("human_only", True)
                it.setdefault("owner_label", "Only you")
                manual_items.append(it)
            auto_done = dict(data.get("auto_done", {}))
            auto_hidden = set(data.get("auto_hidden", []))

        auto_items = []
        if include_auto:
            for it in extract_repo_timeline_items(workspaces, today=today):
                if it["id"] in auto_hidden:
                    continue
                if it["id"] in auto_done:
                    it["done"] = bool(auto_done[it["id"]])
                auto_items.append(it)

        all_items = manual_items + auto_items
        # Sort: undone active/upcoming chronologically first, then done items
        all_items.sort(key=lambda x: (bool(x.get("done")), x.get("start_date", "9999-12-31"), x.get("end_date", "9999-12-31"), x.get("title", "")))

        active_today = sum(
            1 for it in all_items
            if not it.get("done") and it.get("start_date", "") <= today_iso <= it.get("end_date", "")
        )
        upcoming_count = sum(
            1 for it in all_items
            if not it.get("done") and it.get("end_date", "") >= today_iso
        )
        open_todos = sum(
            1 for it in all_items
            if not it.get("done") and it.get("kind") in ("todo", "deadline")
        )

        return {
            "ok": True,
            "today": today_iso,
            "items": all_items,
            "counts": {
                "today": active_today,
                "upcoming": upcoming_count,
                "open_todos": open_todos,
                "total": len(all_items),
            },
        }


def _resolve_workspace_for_project(project: str, workspaces: list[str]) -> str:
    proj_low = (project or "").strip().lower()
    for ws in workspaces:
        root = Path(ws).expanduser().resolve()
        if _project_label_for_root(root).lower() == proj_low:
            return str(root)
    return str(Path(workspaces[0]).expanduser().resolve()) if workspaces else ""


def _toggle_md_line_completion(raw_md: str, item: dict[str, Any], done: bool, today_iso: str) -> tuple[str, bool]:
    """Update the exact source line in a repo Markdown file when a Calendar item is checked/unchecked."""
    src_kind = str(item.get("source_kind") or "")
    src_key = str(item.get("source_key") or "").strip()
    if not src_key:
        return (raw_md, False)

    lines = raw_md.splitlines(keepends=True)
    changed = False

    if src_kind == "human_bullet":
        # Match `- **Stripe:** ...` (case-insensitive on label)
        pat = re.compile(rf"^(\s*[-*+]\s+\*\*{re.escape(src_key)}:?\*\*:?\s*)(.*)$", re.I)
        for idx, ln in enumerate(lines):
            nl = "\n" if ln.endswith("\n") else ""
            body_ln = ln.rstrip("\r\n")
            m = pat.match(body_ln)
            if not m:
                continue
            prefix, rest = m.group(1), m.group(2)
            cleaned_rest = re.sub(r"^(?:✅\s*|\[DONE[^\]]*\]\s*)+", "", rest, flags=re.I).strip()
            new_ln = f"{prefix}[DONE {today_iso}] {cleaned_rest}{nl}" if done else f"{prefix}{cleaned_rest}{nl}"
            if new_ln != ln:
                lines[idx] = new_ln
                changed = True
            break

    elif src_kind == "checkbox":
        needle = src_key.lower()[:48]
        for idx, ln in enumerate(lines):
            m = re.match(r"^(\s*[-*+]\s+\[)([ xX])(\]\s+)(.*)$", ln)
            if not m:
                continue
            if needle in _clean_md(m.group(4)).lower():
                mark = "x" if done else " "
                new_ln = f"{m.group(1)}{mark}{m.group(3)}{m.group(4)}"
                if ln.endswith("\n") and not new_ln.endswith("\n"):
                    new_ln += "\n"
                if new_ln != ln:
                    lines[idx] = new_ln
                    changed = True
                break

    elif src_kind == "table_row":
        needle = src_key.lower()
        for idx, ln in enumerate(lines):
            s = ln.strip()
            if not (s.startswith("|") and s.endswith("|")):
                continue
            nl = "\n" if ln.endswith("\n") else ""
            raw_cells = s.strip("|").split("|")
            # Find the cell containing the stage name or target note
            hit_col = -1
            for c_idx, c in enumerate(raw_cells):
                if needle in _clean_md(c).lower():
                    hit_col = c_idx
                    break
            if hit_col < 0:
                continue
            # Prefer toggling the Stage/Note cell (col 1 for stages, last col for targets if non-empty)
            target_col = hit_col
            if len(raw_cells) >= 4 and hit_col == 0:
                target_col = len(raw_cells) - 1 if raw_cells[-1].strip() else 1
            cell_txt = raw_cells[target_col].strip()
            clean_cell = re.sub(r"^(?:✅\s*|\[DONE[^\]]*\]\s*)+", "", cell_txt, flags=re.I).strip()
            raw_cells[target_col] = f" ✅ {clean_cell} " if done else f" {clean_cell} "
            new_ln = "|" + "|".join(raw_cells) + "|" + nl
            if new_ln != ln:
                lines[idx] = new_ln
                changed = True
            break

    return ("".join(lines), changed)


def sync_calendar_completion_to_agents(
    item: dict[str, Any],
    done: bool,
    workspaces: list[str],
    *,
    today: date | None = None,
    inbox_path: Path | None = None,
) -> dict[str, Any]:
    """Write a Calendar checkbox completion back to the source .md file AND notify live terminal agents."""
    today_iso = (today or date.today()).isoformat()
    doc_root = str(item.get("doc_root") or "").strip()
    doc_path = str(item.get("doc_path") or "").strip()
    title = str(item.get("title") or "").strip()

    synced_doc = ""
    target_ws = doc_root or _resolve_workspace_for_project(str(item.get("project") or ""), workspaces)

    # 1. Write directly back to the repo's real .md file (e.g. docs/ROADMAP.md) so ALL agents read the new truth!
    if doc_root and doc_path and doc_path.lower().endswith(".md"):
        abs_doc = Path(doc_root) / doc_path
        if abs_doc.is_file():
            try:
                old_md = abs_doc.read_text(encoding="utf-8", errors="replace")
                new_md, changed = _toggle_md_line_completion(old_md, item, done, today_iso)
                if changed:
                    write_workspace_doc(doc_root, doc_path, new_md, source="mindboard_calendar")
                    synced_doc = doc_path
            except Exception:
                pass

    # 2. Always drop an explicit high-priority Calendar Sync notice into the terminal agent inbox!
    notified = False
    if target_ws and title:
        ev = record_calendar_completion(
            target_ws,
            title,
            done=done,
            rel_path=synced_doc or doc_path,
            date_str=today_iso,
            inbox_path=inbox_path,
        )
        notified = bool(ev)

    return {
        "synced_doc": synced_doc,
        "workspace_root": target_ws,
        "agent_notified": notified,
    }

