"""Universal local Automations Queue, Natural Cadence Scheduler & Browser Auto-Publisher for SpareMonitor.

Allows any local agent (Antigravity, Claude Code, Codex, MCP client, or script) to:
1. Propose visual approval cards (text, playable video/image, dual on-screen + VO scripts,
   pre-flight checks) that surface live on Screen 2 in the Automations rail.
2. Let the human approve with 1 click using their preferred default (`natural_cadence`
   auto-spaces multiple posts per account cleanly across peak local windows, or `now`
   publishes immediately), or set an exact time (`Set time`) for any specific post.
3. Auto-publish approved X posts strictly sequentially through SpareMonitor's built-in
   Real Browser (`execute_command`), with active-handle verification, video upload wait,
   and automatic self-reply — and stage Reddit drafts with mandatory human confirmation.

All state is persisted atomically under `<data_dir>/automations.json` (`0o600`).
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from mindboard.paths import get_data_dir

VALID_ITEM_STATUSES = frozenset(
    {
        "pending_approval",
        "scheduled",
        "running",
        "published",
        "tweak_requested",
        "skipped",
        "failed",
    }
)
VALID_RUN_STATUSES = frozenset({"running", "idle", "done", "error"})
VALID_APPROVE_MODES = frozenset({"natural_cadence", "now"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: str) -> datetime | None:
    raw = str(ts or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _copy_clipboard(text: str) -> bool:
    if not text:
        return False
    try:
        res = subprocess.run(["pbcopy"], input=text, text=True, timeout=3, check=False)
        return res.returncode == 0
    except Exception:
        return False


def _sanitize_id(raw: str, prefix: str = "auto") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]", "-", str(raw or "").strip()).strip("-")
    if cleaned:
        return cleaned[:80]
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _deterministic_jitter_minutes(seed: str, lo: int = 7, hi: int = 49) -> int:
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    span = max(1, hi - lo + 1)
    return lo + (int.from_bytes(digest[:2], "big") % span)


def _next_natural_peak_utc(after_utc: datetime, seed: str, *, min_gap_hours: float = 16.0) -> datetime:
    """Pick the next organic local off-work peak (weeknights ~18:xx/20:xx, weekends ~10:xx/18:xx) at least `min_gap_hours` after `after_utc`."""
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    earliest_local = (after_utc + timedelta(hours=min_gap_hours)).astimezone(local_tz)
    minute = _deterministic_jitter_minutes(seed, lo=8, hi=47)

    base_day = earliest_local.replace(hour=0, minute=0, second=0, microsecond=0)
    for day_offset in range(0, 7):
        day = base_day + timedelta(days=day_offset)
        peak_hours = (10, 18) if day.weekday() >= 5 else (18, 20)
        for hr in peak_hours:
            cand = day.replace(hour=hr, minute=minute, second=0, microsecond=0)
            if cand >= earliest_local:
                return cand.astimezone(timezone.utc)
    return (earliest_local + timedelta(hours=2)).astimezone(timezone.utc)


class AutomationsStore:
    """Thread-safe atomic JSON store for SpareMonitor's Screen 2 Automations & Approval Queue."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (get_data_dir() / "automations.json")
        self._lock = threading.RLock()
        self._data: dict[str, Any] = self._load()

    def _empty(self) -> dict[str, Any]:
        return {
            "version": 1,
            "settings": {"default_approve_mode": "natural_cadence"},
            "items": [],
            "runs": [],
        }

    def _load(self) -> dict[str, Any]:
        try:
            if self.path.is_file():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    raw.setdefault("version", 1)
                    settings = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}
                    if settings.get("default_approve_mode") not in VALID_APPROVE_MODES:
                        settings["default_approve_mode"] = "natural_cadence"
                    raw["settings"] = settings
                    raw.setdefault("items", [])
                    raw.setdefault("runs", [])
                    return raw
        except Exception:
            pass
        return self._empty()

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".automations.", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._data.get("settings") or {"default_approve_mode": "natural_cadence"})

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            settings = self._data.setdefault("settings", {"default_approve_mode": "natural_cadence"})
            if "default_approve_mode" in patch:
                mode = str(patch["default_approve_mode"] or "").strip().lower()
                if mode not in VALID_APPROVE_MODES:
                    raise ValueError(f"Invalid default_approve_mode: {mode}")
                settings["default_approve_mode"] = mode
            self._save_locked()
            return dict(settings)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            items = list(self._data.get("items") or [])
            runs = list(self._data.get("runs") or [])
            settings = dict(self._data.get("settings") or {"default_approve_mode": "natural_cadence"})
            counts = {
                "pending_approval": sum(1 for i in items if i.get("status") in ("pending_approval", "tweak_requested")),
                "scheduled": sum(1 for i in items if i.get("status") == "scheduled"),
                "running": sum(1 for i in items if i.get("status") == "running")
                + sum(1 for r in runs if r.get("status") == "running"),
                "queued": sum(1 for i in items if i.get("status") in ("running", "scheduled")),
                "published": sum(1 for i in items if i.get("status") == "published"),
                "total": len(items),
            }
            return {
                "ok": True,
                "updated_at": _utc_iso(),
                "settings": settings,
                "counts": counts,
                "items": items,
                "runs": runs,
            }

    def get_item(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            for it in self._data.get("items") or []:
                if it.get("id") == item_id:
                    return dict(it)
        return None

    def compute_natural_cadence_slot(
        self,
        item: dict[str, Any],
        *,
        now: datetime | None = None,
        exclude_ids: set[str] | None = None,
    ) -> datetime | None:
        """Compute the next natural posting time for `item` (returns `None` if it should post NOW).

        Rules:
        - Quote-tweets (`format == 'quote_tweet'`): scheduled +22..+31 min after their partner root post
          (or NOW if partner already posted >20 min ago or none exists).
        - Standard posts for an account:
          - 1st post for that account (nothing running, scheduled, or published within last 14h) -> NOW (`None`).
          - Additional posts for that account -> next organic local off-work peak window (weeknights 18:xx/20:xx,
            weekends 10:xx/18:xx) at least 16h after the latest scheduled/running/recent post for that same account,
            avoiding exact collisions with other accounts' slots.
        """
        ref = now or _utc_now()
        skip = set(exclude_ids or set())
        skip.add(str(item.get("id") or ""))
        ch = str(item.get("channel") or "").strip().lower()
        acct = str(item.get("account") or "").strip().lower()
        fmt = str(item.get("format") or "").strip().lower()
        item_id = str(item.get("id") or "item")

        with self._lock:
            all_items = [dict(i) for i in (self._data.get("items") or []) if str(i.get("id") or "") not in skip]

        # 1. Quote-tweet pairing: follow ~25m after the matching release/root post on the main account
        if fmt == "quote_tweet":
            camp_base = re.sub(r"_qt$", "", str(item.get("campaign") or "").strip().lower())
            partner_dt: datetime | None = None
            for other in all_items:
                if str(other.get("channel") or "").lower() != ch:
                    continue
                if str(other.get("account") or "").strip().lower() == acct:
                    continue
                if other.get("status") not in ("running", "scheduled", "published"):
                    continue
                oc = str(other.get("campaign") or "").strip().lower()
                if camp_base and oc and not (oc == camp_base or oc.startswith(camp_base)):
                    continue
                if other.get("status") == "running":
                    cand_dt = ref
                elif other.get("status") == "scheduled":
                    cand_dt = _parse_iso(str(other.get("scheduled_at") or ""))
                else:
                    cand_dt = _parse_iso(str(other.get("published_at") or ""))
                if cand_dt is not None and (partner_dt is None or cand_dt > partner_dt):
                    partner_dt = cand_dt
            if partner_dt is not None:
                delay_m = _deterministic_jitter_minutes(item_id, lo=22, hi=32)
                target = partner_dt + timedelta(minutes=delay_m)
                return target if target > (ref + timedelta(seconds=30)) else None

        # 2. Check existing active/scheduled/recent slots for the SAME account
        same_acct_times: list[datetime] = []
        other_acct_times: list[datetime] = []
        recent_cutoff = ref - timedelta(hours=14)

        for other in all_items:
            if str(other.get("channel") or "").lower() != ch:
                continue
            st = str(other.get("status") or "")
            ts: datetime | None = None
            if st == "running":
                ts = ref
            elif st == "scheduled":
                ts = _parse_iso(str(other.get("scheduled_at") or ""))
            elif st == "published":
                pdt = _parse_iso(str(other.get("published_at") or ""))
                if pdt is not None and pdt >= recent_cutoff:
                    ts = pdt
            if ts is None:
                continue
            oacct = str(other.get("account") or "").strip().lower()
            if oacct == acct:
                same_acct_times.append(ts)
            else:
                other_acct_times.append(ts)

        if not same_acct_times:
            # First post for this account! If another account is scheduled right now (within 4m),
            # nudge by 8 min so browser turns feel spaced cleanly; otherwise post NOW!
            for ot in other_acct_times:
                if abs((ot - ref).total_seconds()) < 240:
                    return ref + timedelta(minutes=8)
            return None

        anchor = max(same_acct_times)
        if anchor < ref:
            anchor = ref
        cand = _next_natural_peak_utc(anchor, seed=f"{acct}:{item_id}:{len(same_acct_times)}", min_gap_hours=16.0)

        # Avoid overlapping within 60 minutes of another account's post
        for _ in range(6):
            if any(abs((cand - ot).total_seconds()) < 3600 for ot in other_acct_times):
                cand += timedelta(minutes=73)
            else:
                break
        return cand

    def rebalance_scheduled_cadence(
        self,
        *,
        now: datetime | None = None,
        start_first_now: bool = True,
    ) -> dict[str, Any]:
        """Re-space all currently `scheduled` items cleanly onto natural per-account cadence windows."""
        ref = now or _utc_now()
        with self._lock:
            items = self._data.get("items") or []
            scheduled = [it for it in items if it.get("status") == "scheduled"]

            def _priority(it: dict[str, Any]) -> tuple[int, int, str]:
                iid = str(it.get("id") or "").lower()
                fmt = str(it.get("format") or "").lower()
                # Release / pinned posts first, then their quote-tweet, then build-in-public clips
                if "v10" in iid and fmt != "quote_tweet":
                    tier = 0
                elif "pinned" in iid:
                    tier = 1
                elif fmt == "quote_tweet":
                    tier = 2
                else:
                    tier = 3
                acct_ord = 0 if str(it.get("account") or "").lower() == "@sparemonitor" else 1
                return (tier, acct_ord, iid)

            scheduled.sort(key=_priority)
            # Clear existing scheduled_at first so each slot computes against already-assigned slots cleanly
            remaining_ids = {str(it.get("id") or "") for it in scheduled}
            immediate_ids: list[str] = []
            plan_rows: list[dict[str, str]] = []

            for it in scheduled:
                iid = str(it.get("id") or "")
                slot = self.compute_natural_cadence_slot(it, now=ref, exclude_ids=remaining_ids)
                remaining_ids.discard(iid)
                if slot is None and start_first_now:
                    it["scheduled_at"] = _utc_iso(ref)
                    immediate_ids.append(iid)
                else:
                    eff = slot if slot is not None else (ref + timedelta(minutes=2))
                    it["scheduled_at"] = _utc_iso(eff)
                it["updated_at"] = _utc_iso(ref)
                plan_rows.append(
                    {
                        "id": iid,
                        "account": str(it.get("account") or ""),
                        "scheduled_at": str(it.get("scheduled_at") or ""),
                        "immediate": "yes" if iid in immediate_ids else "no",
                    }
                )
            self._save_locked()
            return {"ok": True, "immediate_ids": immediate_ids, "plan": plan_rows}

    def propose(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Upsert a rich approval card into the queue (preserves already-published items unless forced)."""
        now = _utc_iso()
        item_id = _sanitize_id(str(payload.get("id") or ""), prefix="card")
        force = bool(payload.get("force", False))

        with self._lock:
            items: list[dict[str, Any]] = self._data.setdefault("items", [])
            existing = next((it for it in items if it.get("id") == item_id), None)

            if existing and existing.get("status") == "published" and not force:
                return dict(existing)

            status = str(payload.get("status") or "pending_approval").strip().lower()
            if status not in VALID_ITEM_STATUSES:
                status = "pending_approval"

            lint_raw = payload.get("lint")
            if not isinstance(lint_raw, dict):
                lint_raw = {"ok": True, "errors": [], "warnings": []}

            title_val = str(payload.get("title") or (existing.get("title") if existing else "") or "Untitled automation item").strip()[:160]
            card: dict[str, Any] = {
                "id": item_id,
                "title": title_val,
                "kind": str(payload.get("kind") or "generic").strip().lower()[:40],
                "channel": str(payload.get("channel") or "generic").strip().lower()[:40],
                "account": str(payload.get("account") or "").strip()[:80],
                "subreddit": str(payload.get("subreddit") or "").lstrip("r/").strip()[:60],
                "flair": str(payload.get("flair") or "").strip()[:80],
                "campaign": str(payload.get("campaign") or "").strip()[:80],
                "format": str(payload.get("format") or "").strip()[:60],
                "target_url": str(payload.get("target_url") or "").strip()[:400],
                "rules_url": str(payload.get("rules_url") or "").strip()[:400],
                "subject": str(payload.get("subject") or "").strip()[:300],
                "body": str(payload.get("body") or "").strip(),
                "reply": str(payload.get("reply") or "").strip(),
                "media_path": str(payload.get("media_path") or "").strip(),
                "voice_mode": str(payload.get("voice_mode") or "off").strip().lower(),
                "script_on_screen": str(payload.get("script_on_screen") or "").strip(),
                "script_vo": str(payload.get("script_vo") or "").strip(),
                "notes": str(payload.get("notes") or "").strip()[:400],
                "publish_mode": str(payload.get("publish_mode") or "").strip().lower()
                or _default_publish_mode(str(payload.get("channel") or "")),
                "source_agent": str(payload.get("source_agent") or "automation").strip()[:80],
                "lint": {
                    "ok": bool(lint_raw.get("ok", True)),
                    "errors": [str(e) for e in (lint_raw.get("errors") or [])][:10],
                    "warnings": [str(w) for w in (lint_raw.get("warnings") or [])][:10],
                },
                "status": status,
                "scheduled_at": str(payload.get("scheduled_at") or (existing.get("scheduled_at") if existing else "") or "").strip(),
                "tweak_note": str(payload.get("tweak_note") or "").strip(),
                "published_url": str(payload.get("published_url") or (existing.get("published_url") if existing else "") or "").strip(),
                "published_at": str(payload.get("published_at") or (existing.get("published_at") if existing else "") or "").strip(),
                "last_error": str(payload.get("last_error") or "").strip(),
                "created_at": str((existing.get("created_at") if existing else "") or now),
                "updated_at": now,
            }

            if existing is not None:
                if existing.get("status") in ("scheduled", "running") and not force:
                    card["status"] = existing["status"]
                    card["scheduled_at"] = existing.get("scheduled_at", "")
                idx = items.index(existing)
                items[idx] = card
            else:
                items.insert(0, card)

            if len(items) > 120:
                active = [i for i in items if i.get("status") in ("pending_approval", "scheduled", "running", "tweak_requested")]
                hist = [i for i in items if i not in active][: max(20, 120 - len(active))]
                self._data["items"] = active + hist

            self._save_locked()
            return dict(card)

    def update_item(self, item_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            items: list[dict[str, Any]] = self._data.setdefault("items", [])
            target = next((it for it in items if it.get("id") == item_id), None)
            if target is None:
                raise KeyError(f"Automation item '{item_id}' not found")
            allowed_fields = (
                "status",
                "subject",
                "body",
                "reply",
                "scheduled_at",
                "tweak_note",
                "published_url",
                "published_at",
                "last_error",
                "notes",
                "lint",
            )
            for k in allowed_fields:
                if k in patch:
                    if k == "status":
                        st = str(patch[k] or "").strip().lower()
                        if st not in VALID_ITEM_STATUSES:
                            raise ValueError(f"Invalid status: {st}")
                        target[k] = st
                    else:
                        target[k] = patch[k]
            target["updated_at"] = _utc_iso()
            self._save_locked()
            return dict(target)

    def delete_item(self, item_id: str) -> bool:
        with self._lock:
            items: list[dict[str, Any]] = self._data.setdefault("items", [])
            before = len(items)
            self._data["items"] = [it for it in items if it.get("id") != item_id]
            if len(self._data["items"]) != before:
                self._save_locked()
                return True
            return False

    def heartbeat(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Record or update a live background automation job heartbeat."""
        now = _utc_iso()
        run_id = _sanitize_id(str(payload.get("id") or payload.get("name") or ""), prefix="run")
        status = str(payload.get("status") or "running").strip().lower()
        if status not in VALID_RUN_STATUSES:
            status = "running"

        with self._lock:
            runs: list[dict[str, Any]] = self._data.setdefault("runs", [])
            existing = next((r for r in runs if r.get("id") == run_id), None)
            rec = {
                "id": run_id,
                "name": str(payload.get("name") or (existing.get("name") if existing else run_id)).strip()[:100],
                "status": status,
                "step": str(payload.get("step") or "").strip()[:220],
                "summary": str(payload.get("summary") or "").strip()[:360],
                "schedule_label": str(payload.get("schedule_label") or (existing.get("schedule_label") if existing else "")).strip()[:80],
                "next_run_hint": str(payload.get("next_run_hint") or (existing.get("next_run_hint") if existing else "")).strip()[:80],
                "updated_at": now,
            }
            if existing is not None:
                runs[runs.index(existing)] = rec
            else:
                runs.insert(0, rec)
            if len(runs) > 40:
                self._data["runs"] = runs[:40]
            self._save_locked()
            return dict(rec)

    def due_scheduled_ids(self, now: datetime | None = None) -> list[str]:
        ref = now or _utc_now()
        due: list[tuple[datetime, str]] = []
        with self._lock:
            all_items = self._data.get("items") or []
            for it in all_items:
                if it.get("status") != "scheduled":
                    continue
                dt = _parse_iso(str(it.get("scheduled_at") or ""))
                if dt is None or dt > ref:
                    continue
                # Guard: never fire a quote-tweet before its partner campaign root post is published!
                if str(it.get("format") or "").lower() == "quote_tweet":
                    camp_base = re.sub(r"_qt$", "", str(it.get("campaign") or "").strip().lower())
                    if camp_base:
                        partner = next(
                            (
                                o
                                for o in all_items
                                if o.get("id") != it.get("id")
                                and str(o.get("campaign") or "").strip().lower() == camp_base
                            ),
                            None,
                        )
                        if partner is not None and partner.get("status") != "published":
                            p_dt = _parse_iso(str(partner.get("scheduled_at") or "")) or ref
                            defer_to = max(ref, p_dt) + timedelta(minutes=25)
                            it["scheduled_at"] = _utc_iso(defer_to)
                            it["updated_at"] = _utc_iso(ref)
                            self._save_locked()
                            continue
                due.append((dt, str(it.get("id"))))
        due.sort(key=lambda pair: pair[0])
        return [iid for _, iid in due]


def _default_publish_mode(channel: str) -> str:
    ch = channel.strip().lower()
    if ch == "x":
        return "browser_x"
    if ch == "reddit":
        return "browser_reddit"
    return "manual"


def _ref_num(ref: str) -> int:
    m = re.search(r"(\d+)$", str(ref or ""))
    return int(m.group(1)) if m else -1


def _find_element_ref(
    elements: list[dict[str, Any]],
    keywords: tuple[str, ...],
    tags: tuple[str, ...] = (),
    *,
    exact_labels: tuple[str, ...] = (),
    require_enabled: bool = False,
    prefer_last: bool = False,
    after_ref: str = "",
) -> str:
    min_num = _ref_num(after_ref) if after_ref else -1
    filtered = [el for el in (elements or []) if (min_num < 0 or _ref_num(str(el.get("ref") or "")) > min_num)]
    seq = list(reversed(filtered)) if prefer_last else filtered
    # Exact label pass first (prevents matching "Post text" when looking for the "Post" button)
    if exact_labels:
        exact_low = {s.lower() for s in exact_labels}
        for el in seq:
            if require_enabled and el.get("disabled"):
                continue
            tag = str(el.get("tag") or "").lower()
            if tags and tag not in tags:
                continue
            lbl = str(el.get("label") or el.get("text") or "").strip().lower()
            if lbl in exact_low and el.get("ref"):
                return str(el["ref"])
    for el in seq:
        if require_enabled and el.get("disabled"):
            continue
        tag = str(el.get("tag") or "").lower()
        if tags and tag not in tags:
            continue
        blob = " ".join(
            str(el.get(k) or "") for k in ("label", "placeholder", "name", "role", "aria_label", "text")
        ).lower()
        if any(kw in blob for kw in keywords):
            ref = str(el.get("ref") or "")
            if ref:
                return ref
    return ""


def _detect_x_handle_in_elements(elements: list[dict[str, Any]]) -> str:
    """Detect the currently signed-in @handle strictly from X's sidebar Profile link or Log-out menu item.

    Never reads random timeline mentions — only authoritative session controls:
    1. `<a label="Profile" href="https://x.com/<handle>">`
    2. `<a role="menuitem" label="Log out @<handle>">`
    """
    reserved = {"home", "explore", "notifications", "messages", "i", "compose", "settings", "search", "login", "logout"}
    for el in elements or []:
        tag = str(el.get("tag") or "").lower()
        lbl = str(el.get("label") or "").strip()
        href = str(el.get("href") or "").strip()
        if tag == "a" and lbl.lower() == "profile" and href:
            m = re.search(r"https?://(?:x|twitter)\.com/([A-Za-z0-9_]{1,20})(?:[/?#]|$)", href, re.I)
            if m and m.group(1).lower() not in reserved:
                return "@" + m.group(1).lower()
            if href.startswith("/"):
                seg = href.strip("/").split("/", 1)[0]
                if seg and re.fullmatch(r"[A-Za-z0-9_]{1,20}", seg) and seg.lower() not in reserved:
                    return "@" + seg.lower()
    for el in elements or []:
        role = str(el.get("role") or "").lower()
        lbl = str(el.get("label") or "").strip()
        if role == "menuitem" and lbl.lower().startswith("log out @"):
            m = re.search(r"@([A-Za-z0-9_]{1,20})", lbl)
            if m:
                return "@" + m.group(1).lower()
    return ""


def _find_x_switcher_menuitem(elements: list[dict[str, Any]], want_handle: str) -> str:
    """Find the target account switch item strictly inside X's Account Switcher menu (never timeline links)."""
    want = want_handle.lower()
    bare = want.lstrip("@")
    for el in elements or []:
        role = str(el.get("role") or "").lower()
        tag = str(el.get("tag") or "").lower()
        lbl = str(el.get("label") or "").strip()
        href = str(el.get("href") or "").strip().lower()
        if role != "menuitem" and not (tag == "button" and want in lbl.lower()):
            continue
        lbl_low = lbl.lower()
        if lbl_low.startswith("log out") or "add an existing account" in lbl_low:
            continue
        if href.endswith(f"/{bare}") and role != "menuitem":
            continue
        if want in lbl_low or re.search(rf"\b{re.escape(bare)}\b", lbl_low):
            ref = str(el.get("ref") or "")
            if ref:
                return ref
    return ""


def _bridge_call(
    browser_bridge: Any,
    broadcast_fn: Callable[[str, Any], None] | None,
    action: str,
    payload: dict[str, Any],
    *,
    timeout: float = 45.0,
) -> dict[str, Any]:
    """Call SpareMonitor's real `BrowserBridge.execute_command` safely (with test-double fallback)."""
    if hasattr(browser_bridge, "execute_command"):
        bfn = broadcast_fn or (lambda _ev, _data: None)
        res = browser_bridge.execute_command("web", action, payload, bfn, timeout=timeout)
        return res if isinstance(res, dict) else {"ok": False, "error": "Invalid browser bridge response"}
    if hasattr(browser_bridge, "act"):
        res = browser_bridge.act({"channel": "web", "action": action, **payload}, timeout=timeout)
        return res if isinstance(res, dict) else {"ok": False, "error": "Invalid browser bridge response"}
    return {"ok": False, "error": "Browser bridge unavailable"}


_X_COMPOSER_KEYWORDS = (
    "post text",
    "what's happening",
    "what’s happening",
    "what is happening",
    "happening",
    "add a comment",
    "compose",
    "textbox",
)


def _wait_for_x_snapshot(
    browser_bridge: Any,
    broadcast_fn: Callable[[str, Any], None] | None,
    *,
    want_handle: str = "",
    want_composer: bool = False,
    max_wait: float = 9.0,
    limit: int = 220,
) -> tuple[list[dict[str, Any]], str]:
    """Poll `snapshot` until X's React SPA finishes hydrating after navigation or account switch.

    If X stays stuck on its blank splash screen (`elements == []`) for ~4s, issues one cache-clearing
    `hard` reload (clearing only X's ServiceWorker/fetch cache while keeping login cookies intact).
    """
    started = time.time()
    deadline = started + max_wait
    last_els: list[dict[str, Any]] = []
    last_url = ""
    hard_reloaded = False
    while True:
        snap = _bridge_call(browser_bridge, broadcast_fn, "snapshot", {"limit": limit}, timeout=15.0)
        els = snap.get("elements") or []
        url = str(snap.get("url") or "")
        if els:
            last_els = els
        if url:
            last_url = url
        if want_handle:
            if _detect_x_handle_in_elements(els) == want_handle:
                return els, url
        elif want_composer:
            if _find_element_ref(els, _X_COMPOSER_KEYWORDS, ("div", "textarea"), prefer_last=True):
                return els, url
        else:
            if els and (
                _detect_x_handle_in_elements(els)
                or _find_element_ref(els, ("account menu",), ("button",), exact_labels=("Account menu",))
                or "login" in url.lower()
            ):
                return els, url
        if not els and not hard_reloaded and (time.time() - started) >= 3.8 and "x.com" in (url or "").lower():
            hard_reloaded = True
            _bridge_call(browser_bridge, broadcast_fn, "reload", {"hard": True}, timeout=25.0)
            deadline = max(deadline, time.time() + 5.5)
        if time.time() >= deadline:
            return last_els, last_url
        time.sleep(0.9)


def _ensure_x_account(
    browser_bridge: Any,
    broadcast_fn: Callable[[str, Any], None] | None,
    elements: list[dict[str, Any]],
    target_account: str,
    body_backup: str,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Fail-closed verification that the signed-in X session positively matches `target_account`.

    Refuses to post if active handle is unknown or mismatched — tries automatic switching via
    X's Account Menu on `https://x.com/home`, waits for X's full React SPA reload after switching,
    falls back to Frosted Yellow human handoff if unlinked, and RE-VERIFIES `Profile` href
    before ever returning ok=True.
    """
    if not target_account.startswith("@"):
        return True, elements, ""
    want = target_account.lower()
    # Never trust a pre-existing tab's cached React DOM without confirming live cookies via fresh home load
    active = _detect_x_handle_in_elements(elements)

    # Step 1: Always navigate to x.com/home and reload once so React DOM reflects the LIVE auth_token cookie
    # (prevents stale-DOM vs overwritten-cookie split-brain when another tab or cookie sync switched accounts).
    home_res = _bridge_call(browser_bridge, broadcast_fn, "navigate", {"url": "https://x.com/home"}, timeout=35.0)
    if home_res.get("ok"):
        reload_res = _bridge_call(browser_bridge, broadcast_fn, "reload", {}, timeout=35.0)
        home_els = (reload_res.get("elements") or []) if reload_res.get("ok") else []
    else:
        home_els = []
    if not _detect_x_handle_in_elements(home_els) and not _find_element_ref(home_els, ("account menu",), ("button",), exact_labels=("Account menu",)):
        home_els, _ = _wait_for_x_snapshot(browser_bridge, broadcast_fn, max_wait=9.0, limit=220)
    active = _detect_x_handle_in_elements(home_els)
    if active == want:
        return True, home_els, ""

    # Step 2: Open X's dedicated account switcher URL (`https://x.com/account/switch`) — works reliably
    # across both classic and newer X web layouts without relying on the sidebar popover.
    sw_nav = _bridge_call(browser_bridge, broadcast_fn, "navigate", {"url": "https://x.com/account/switch"}, timeout=35.0)
    time.sleep(2.0)
    menu_snap = _bridge_call(browser_bridge, broadcast_fn, "snapshot", {"limit": 240}, timeout=15.0)
    menu_els = menu_snap.get("elements") or ((sw_nav.get("elements") or []) if sw_nav.get("ok") else [])
    switch_ref = _find_x_switcher_menuitem(menu_els, want)
    if not switch_ref:
        # Fallback: try bottom-left Account menu popover on Home
        acct_btn = _find_element_ref(home_els, ("account menu",), ("button",), exact_labels=("Account menu",))
        if acct_btn:
            _bridge_call(browser_bridge, broadcast_fn, "navigate", {"url": "https://x.com/home"}, timeout=35.0)
            time.sleep(1.5)
            hsnap = _bridge_call(browser_bridge, broadcast_fn, "snapshot", {"limit": 240}, timeout=15.0)
            h_acct = _find_element_ref(hsnap.get("elements") or [], ("account menu",), ("button",), exact_labels=("Account menu",))
            if h_acct:
                _bridge_call(browser_bridge, broadcast_fn, "click", {"ref": h_acct, "user_initiated": True}, timeout=15.0)
                time.sleep(0.8)
                menu_snap = _bridge_call(browser_bridge, broadcast_fn, "snapshot", {"limit": 240}, timeout=15.0)
                switch_ref = _find_x_switcher_menuitem(menu_snap.get("elements") or [], want)
    if switch_ref:
        switched = _bridge_call(
            browser_bridge,
            broadcast_fn,
            "click",
            {"ref": switch_ref, "user_initiated": True},
            timeout=25.0,
        )
        if not switched.get("ok") and switched.get("status") == "stale_ref":
            retry_sw = _find_x_switcher_menuitem(switched.get("elements") or [], want)
            if retry_sw:
                switched = _bridge_call(
                    browser_bridge,
                    broadcast_fn,
                    "click",
                    {"ref": retry_sw, "user_initiated": True},
                    timeout=25.0,
                )
        if switched.get("ok"):
            # Switching X accounts triggers a full SPA reload (~3-12s); wait until Profile href confirms `want`
            time.sleep(2.5)
            verify_els, _ = _wait_for_x_snapshot(
                browser_bridge,
                broadcast_fn,
                want_handle=want,
                max_wait=18.0,
                limit=240,
            )
            active = _detect_x_handle_in_elements(verify_els) or active
            if active == want:
                return True, verify_els, ""
    else:
        _bridge_call(browser_bridge, broadcast_fn, "press", {"key": "Escape"}, timeout=8.0)

    # Step 3: Fail-closed human handoff (NEVER post on the wrong or unverified account!)
    _copy_clipboard(body_backup)
    cur_label = active or "an unverified account"
    handoff = _bridge_call(
        browser_bridge,
        broadcast_fn,
        "await_human",
        {
            "gate": "custom",
            "reason": (
                f"X is signed into {cur_label}, not {target_account}. "
                f"Click Account menu -> Add an existing account (or switch to {target_account}), then click Resume Agent."
            ),
            "human_timeout": 240,
        },
        timeout=250.0,
    )
    if not handoff.get("ok"):
        return False, home_els, f"Aborted: X is signed into {cur_label}, not {target_account} (account switch cancelled)."

    # Step 4: Mandatory post-resume re-verification (still fail-closed!)
    recheck_els, _ = _wait_for_x_snapshot(browser_bridge, broadcast_fn, want_handle=want, max_wait=6.0, limit=140)
    if not recheck_els:
        recheck_els = handoff.get("elements") or []
    final_active = _detect_x_handle_in_elements(recheck_els)
    if final_active != want:
        return (
            False,
            recheck_els,
            f"Aborted for safety: X is still signed into {final_active or 'unknown account'}, not {target_account}. Refused to post to wrong account.",
        )
    return True, recheck_els, ""


def execute_automation_item(
    item: dict[str, Any],
    *,
    browser_bridge: Any | None = None,
    broadcast_fn: Callable[[str, Any], None] | None = None,
    workspace_root: str = "",
) -> dict[str, Any]:
    """Execute an approved automation item using SpareMonitor's built-in Real Browser ($0)."""
    lint_info = item.get("lint") if isinstance(item.get("lint"), dict) else {}
    if lint_info.get("ok") is False:
        errs = lint_info.get("errors") or ["Pre-flight lint check failed"]
        return {"ok": False, "error": "; ".join(str(e) for e in errs)}

    mode = str(item.get("publish_mode") or _default_publish_mode(str(item.get("channel") or ""))).lower()
    body = str(item.get("body") or "").strip()
    reply = str(item.get("reply") or "").strip()
    subject = str(item.get("subject") or "").strip()
    media = str(item.get("media_path") or "").strip()

    if mode == "manual" or browser_bridge is None:
        _copy_clipboard(body)
        return {
            "ok": True,
            "status": "published",
            "message": "Copied approved text to clipboard (no live browser bridge attached).",
        }

    if mode == "browser_x":
        account = str(item.get("account") or "").strip()
        browser_profile = str(item.get("browser_profile") or "").strip()
        is_qt = str(item.get("format") or "").lower() == "quote_tweet"
        url = str(item.get("target_url") or ("https://x.com/sparemonitor" if is_qt else "https://x.com/compose/post")).strip()

        open_payload: dict[str, Any] = {"url": url, "workspace_root": workspace_root}
        if browser_profile:
            open_payload["profile"] = browser_profile
        opened = _bridge_call(
            browser_bridge,
            broadcast_fn,
            "open",
            open_payload,
            timeout=50.0,
        )
        if not opened.get("ok"):
            _copy_clipboard(body)
            return {
                "ok": False,
                "error": f"Could not open X in SpareMonitor Browser ({opened.get('error', 'browser inactive')}). Copied draft to clipboard.",
            }

        cur_url = str(opened.get("url") or "").lower()
        elements = opened.get("elements") or []
        if "login" in cur_url or "flow/login" in cur_url or opened.get("gate"):
            _copy_clipboard(body)
            handoff = _bridge_call(
                browser_bridge,
                broadcast_fn,
                "await_human",
                {
                    "gate": "login_or_2fa",
                    "reason": f"Sign into {account or 'X'} in SpareMonitor Browser, then click Resume Agent to auto-post.",
                    "human_timeout": 180,
                },
                timeout=190.0,
            )
            if not handoff.get("ok"):
                return {"ok": False, "error": "Sign-in handoff cancelled before posting."}
            elements = handoff.get("elements") or []

        acct_ok, elements, acct_err = _ensure_x_account(browser_bridge, broadcast_fn, elements, account, body)
        if not acct_ok:
            return {"ok": False, "error": acct_err}

        # Always open the dedicated Compose dialog URL for non-QT posts so [role="dialog"] upload & modal-close check are deterministic
        if not is_qt:
            reopened = _bridge_call(
                browser_bridge,
                broadcast_fn,
                "navigate",
                {"url": "https://x.com/compose/post"},
                timeout=40.0,
            )
            if reopened.get("ok"):
                elements = reopened.get("elements") or elements
            if not _find_element_ref(elements, _X_COMPOSER_KEYWORDS, ("div", "textarea"), prefer_last=True):
                elements, _ = _wait_for_x_snapshot(browser_bridge, broadcast_fn, want_composer=True, max_wait=8.0, limit=240)

        if is_qt:
            # Ensure we are on the target profile page after any account switch before looking for Repost
            prof_url = str(item.get("target_url") or "https://x.com/sparemonitor").strip()
            prof_res = _bridge_call(browser_bridge, broadcast_fn, "navigate", {"url": prof_url}, timeout=35.0)
            if prof_res.get("ok"):
                elements = prof_res.get("elements") or elements
            # Find Repost button on target profile's newest post -> Quote -> fill -> Post
            repost_ref = _find_element_ref(elements, ("repost", "retweet"), ("button",))
            if repost_ref:
                rclick = _bridge_call(
                    browser_bridge,
                    broadcast_fn,
                    "click",
                    {"ref": repost_ref, "user_initiated": True},
                    timeout=20.0,
                )
                r_els = (rclick.get("elements") or []) if rclick.get("ok") else []
                quote_ref = _find_element_ref(r_els, ("quote",), ("a", "div", "button", "menuitem"))
                if quote_ref:
                    qopen = _bridge_call(
                        browser_bridge,
                        broadcast_fn,
                        "click",
                        {"ref": quote_ref, "user_initiated": True},
                        timeout=25.0,
                    )
                    elements = (qopen.get("elements") or []) if qopen.get("ok") else []
                else:
                    repost_ref = ""
            if not repost_ref:
                _copy_clipboard(body)
                _bridge_call(
                    browser_bridge,
                    broadcast_fn,
                    "await_human",
                    {
                        "gate": "custom",
                        "reason": f"Click Repost -> Quote on the post as {account or '@troyschll'} and paste (on clipboard), then click Resume.",
                        "human_timeout": 180,
                    },
                    timeout=190.0,
                )
                return {"ok": True, "status": "published", "published_url": str(opened.get("url") or url)}

        # Always grab a full-depth snapshot (limit=220) when compose modal is open so dialog controls at end of DOM are included
        if len(elements) >= 80:
            full_snap = _bridge_call(browser_bridge, broadcast_fn, "snapshot", {"limit": 240}, timeout=15.0)
            if full_snap.get("ok") and full_snap.get("elements"):
                elements = full_snap.get("elements") or elements

        composer_ref = _find_element_ref(
            elements,
            _X_COMPOSER_KEYWORDS,
            ("div", "textarea"),
            prefer_last=True,
        )
        if not composer_ref:
            _copy_clipboard(body)
            return {
                "ok": False,
                "error": "Could not locate X post composer textbox (check X login in SpareMonitor Browser). Copied text to clipboard.",
            }

        filled = _bridge_call(
            browser_bridge,
            broadcast_fn,
            "fill",
            {"ref": composer_ref, "value": body, "submit": False, "user_initiated": True},
            timeout=25.0,
        )
        if not filled.get("ok"):
            _copy_clipboard(body)
            return {"ok": False, "error": f"Failed filling X post text: {filled.get('error', '')}"}

        if media and Path(media).is_file():
            media_name = Path(media).name.lower()
            # Target the foreground Compose dialog's <input type="file"> directly (WebKit requires direct
            # input[type="file"].click() so runOpenPanelWith fires cleanly instead of being blocked on <button>)
            up_res = _bridge_call(
                browser_bridge,
                broadcast_fn,
                "upload",
                {"path": media, "selector": '[role="dialog"] input[type="file"]', "user_initiated": True},
                timeout=30.0,
            )
            if not up_res.get("ok"):
                up_res = _bridge_call(
                    browser_bridge,
                    broadcast_fn,
                    "upload",
                    {"path": media, "user_initiated": True},
                    timeout=30.0,
                )
            if not up_res.get("ok"):
                _copy_clipboard(body)
                return {"ok": False, "error": f"Failed attaching media ({Path(media).name}): {up_res.get('error', '')}"}
            # Videos need a few seconds to attach + transcode before the Post button re-enables
            is_vid = Path(media).suffix.lower() in (".mp4", ".mov", ".webm", ".m4v")
            time.sleep(2.5 if is_vid else 1.2)
            wait_deadline = time.time() + (45.0 if is_vid else 10.0)
            post_ref = ""
            saw_media_attached = False
            while time.time() < wait_deadline:
                snap = _bridge_call(browser_bridge, broadcast_fn, "snapshot", {"limit": 240}, timeout=15.0)
                snap_els = snap.get("elements") or []
                cur_comp = _find_element_ref(snap_els, _X_COMPOSER_KEYWORDS, ("div", "textarea"), prefer_last=True) or composer_ref
                if any(
                    ("remove" in str(e.get("label") or "").lower() and (media_name in str(e.get("label") or "").lower() or "media" in str(e.get("label") or "").lower()))
                    or "edit " + media_name in str(e.get("label") or "").lower()
                    for e in snap_els
                ):
                    saw_media_attached = True
                # Only accept the Post button INSIDE the same dialog (strictly after composer_ref!)
                post_ref = _find_element_ref(
                    snap_els,
                    ("post",),
                    ("button",),
                    exact_labels=("Post", "Post all", "Reply"),
                    require_enabled=True,
                    prefer_last=True,
                    after_ref=cur_comp,
                )
                if post_ref and (saw_media_attached or not is_vid):
                    break
                time.sleep(1.5 if is_vid else 0.8)
            if not saw_media_attached and is_vid:
                snap = _bridge_call(browser_bridge, broadcast_fn, "snapshot", {"limit": 240}, timeout=15.0)
                snap_els = snap.get("elements") or []
                cur_comp = _find_element_ref(snap_els, _X_COMPOSER_KEYWORDS, ("div", "textarea"), prefer_last=True) or composer_ref
                post_ref = _find_element_ref(
                    snap_els,
                    ("post",),
                    ("button",),
                    exact_labels=("Post", "Post all", "Reply"),
                    require_enabled=True,
                    prefer_last=True,
                    after_ref=cur_comp,
                )
        else:
            snap = _bridge_call(browser_bridge, broadcast_fn, "snapshot", {"limit": 240}, timeout=15.0)
            snap_els = snap.get("elements") or []
            cur_comp = _find_element_ref(snap_els, _X_COMPOSER_KEYWORDS, ("div", "textarea"), prefer_last=True) or composer_ref
            post_ref = _find_element_ref(
                snap_els,
                ("post",),
                ("button",),
                exact_labels=("Post", "Post all", "Reply"),
                require_enabled=True,
                prefer_last=True,
                after_ref=cur_comp,
            )

        if not post_ref:
            _copy_clipboard(reply or body)
            len_hint = (
                f" (draft is {len(body)} chars — confirm {account or 'this account'} has X Premium or trim to <=280 chars)"
                if len(body) > 280
                else ""
            )
            return {
                "ok": False,
                "error": f"X Post button stayed disabled after filling/uploading media{len_hint} — check X tab in SpareMonitor Browser.",
            }

        clicked = _bridge_call(
            browser_bridge,
            broadcast_fn,
            "click",
            {"ref": post_ref, "user_initiated": True},
            timeout=35.0,
        )
        if not clicked.get("ok"):
            return {"ok": False, "error": f"Clicking X Post failed: {clicked.get('error', '')}"}

        # Verify the compose dialog actually submitted & closed (never falsely mark published while modal stays open!)
        submitted = False
        post_els: list[dict[str, Any]] = []
        sub_deadline = time.time() + 8.0
        while time.time() < sub_deadline:
            time.sleep(1.2)
            check_snap = _bridge_call(browser_bridge, broadcast_fn, "snapshot", {"limit": 220}, timeout=15.0)
            check_url = str(check_snap.get("url") or "").lower()
            check_sig = str(check_snap.get("layer_sig") or "").lower()
            post_els = check_snap.get("elements") or []
            if "/compose/post" not in check_url or "|d:0:" in check_sig or _find_element_ref(post_els, ("view",), ("a", "button"), exact_labels=("View",)):
                submitted = True
                break
        if not submitted:
            _copy_clipboard(body)
            return {
                "ok": False,
                "error": "Clicked X Post but the compose dialog stayed open — post was not confirmed submitted.",
            }

        published_url = str(clicked.get("url") or (f"https://x.com/{account.lstrip('@')}" if account else "https://x.com"))
        reply_posted = False

        # Auto-post Self-Reply (?src= link) directly under the freshly published tweet!
        if reply and not is_qt:
            _copy_clipboard(reply)
            view_ref = _find_element_ref(post_els, ("view",), ("a", "button"), exact_labels=("View",), prefer_last=True)
            if view_ref:
                vclick = _bridge_call(
                    browser_bridge,
                    broadcast_fn,
                    "click",
                    {"ref": view_ref, "user_initiated": True},
                    timeout=25.0,
                )
                if vclick.get("ok"):
                    published_url = str(vclick.get("url") or published_url)
                    v_els = vclick.get("elements") or []
                    rep_box = _find_element_ref(v_els, ("post your reply", "reply", "textbox"), ("div", "textarea"), prefer_last=True)
                    if rep_box:
                        rfill = _bridge_call(
                            browser_bridge,
                            broadcast_fn,
                            "fill",
                            {"ref": rep_box, "value": reply, "submit": False, "user_initiated": True},
                            timeout=20.0,
                        )
                        if rfill.get("ok"):
                            rsnap = _bridge_call(browser_bridge, broadcast_fn, "snapshot", {"limit": 220}, timeout=15.0)
                            rbtn = _find_element_ref(
                                rsnap.get("elements") or [],
                                ("reply",),
                                ("button",),
                                exact_labels=("Reply",),
                                require_enabled=True,
                                prefer_last=True,
                            )
                            if rbtn:
                                rclick = _bridge_call(
                                    browser_bridge,
                                    broadcast_fn,
                                    "click",
                                    {"ref": rbtn, "user_initiated": True},
                                    timeout=25.0,
                                )
                                reply_posted = bool(rclick.get("ok"))

        return {
            "ok": True,
            "status": "published",
            "published_url": published_url,
            "reply_posted": reply_posted,
            "message": "Auto-published on X via SpareMonitor Browser."
            + (" Self-reply posted." if reply_posted else (" Self-reply copied to clipboard." if reply else "")),
        }

    if mode == "browser_reddit":
        sub = str(item.get("subreddit") or "").lstrip("r/").strip()
        rules_url = str(item.get("rules_url") or (f"https://www.reddit.com/r/{sub}/about/rules" if sub else ""))
        submit_url = str(item.get("target_url") or (f"https://www.reddit.com/r/{sub}/submit" if sub else "https://www.reddit.com"))
        if rules_url:
            _bridge_call(
                browser_bridge,
                broadcast_fn,
                "open",
                {"url": rules_url, "workspace_root": workspace_root},
                timeout=45.0,
            )
        opened = _bridge_call(
            browser_bridge,
            broadcast_fn,
            "open",
            {"url": submit_url, "workspace_root": workspace_root},
            timeout=50.0,
        )
        if not opened.get("ok"):
            _copy_clipboard(f"{subject}\n\n{body}".strip())
            return {"ok": False, "error": "Could not open Reddit in SpareMonitor Browser. Copied draft to clipboard."}

        els = opened.get("elements") or []
        steps: list[dict[str, Any]] = []
        title_ref = _find_element_ref(els, ("title",), ("input", "textarea"))
        body_ref = _find_element_ref(els, ("body", "text", "comment", "markdown", "optional"), ("textarea", "div"))
        if title_ref and subject:
            steps.append({"action": "fill", "ref": title_ref, "value": subject})
        if body_ref and body:
            steps.append({"action": "fill", "ref": body_ref, "value": body})
        if steps:
            _bridge_call(browser_bridge, broadcast_fn, "batch", {"steps": steps, "step_delay_ms": 90}, timeout=45.0)

        _copy_clipboard(body)
        flair_txt = str(item.get("flair") or "").strip()
        flair_hint = f"pick flair '{flair_txt}', " if flair_txt else ""
        _bridge_call(
            browser_bridge,
            broadcast_fn,
            "await_human",
            {
                "gate": "custom",
                "reason": f"Verify live r/{sub or 'reddit'} rules, {flair_hint}and click Post yourself.",
                "human_timeout": 240,
            },
            timeout=250.0,
        )
        return {"ok": True, "status": "published", "published_url": submit_url}

    _copy_clipboard(body)
    return {"ok": True, "status": "published", "message": "Copied approved text to clipboard."}


def start_automation_scheduler(
    store: AutomationsStore,
    stop_event: threading.Event,
    *,
    on_execute: Callable[[str], None],
    interval_seconds: float = 15.0,
) -> threading.Thread:
    """Zero-idle-CPU background ticker that dispatches scheduled items once `scheduled_at <= now`."""

    def _loop() -> None:
        while not stop_event.wait(interval_seconds):
            try:
                for item_id in store.due_scheduled_ids():
                    if stop_event.is_set():
                        return
                    on_execute(item_id)
            except Exception:
                continue

    t = threading.Thread(target=_loop, daemon=True, name="sparemonitor-automations-ticker")
    t.start()
    return t


class SerializedAutomationRunner:
    """Strict FIFO single-worker executor so multiple approved browser posts never collide."""

    def __init__(
        self,
        store: AutomationsStore,
        stop_event: threading.Event,
        *,
        execute_fn: Callable[[dict[str, Any]], dict[str, Any]],
        on_change: Callable[[dict[str, Any]], None],
    ) -> None:
        self._store = store
        self._stop = stop_event
        self._execute_fn = execute_fn
        self._on_change = on_change
        self._q: queue.Queue[str] = queue.Queue()
        self._lock = threading.Lock()
        self._queued_or_active: set[str] = set()
        self._thread = threading.Thread(target=self._worker, daemon=True, name="sparemonitor-automations-worker")
        self._thread.start()

    def enqueue(self, item_id: str) -> bool:
        with self._lock:
            if item_id in self._queued_or_active:
                return False
            item = self._store.get_item(item_id)
            if not item:
                return False
            lint_info = item.get("lint") if isinstance(item.get("lint"), dict) else {}
            if lint_info.get("ok") is False:
                errs = "; ".join(str(e) for e in (lint_info.get("errors") or ["Pre-flight lint check failed"]))
                self._store.update_item(item_id, {"status": "failed", "last_error": errs})
                self._on_change(self._store.snapshot())
                return False
            self._queued_or_active.add(item_id)
            self._store.update_item(item_id, {"status": "running", "last_error": ""})
            self._on_change(self._store.snapshot())
        self._q.put(item_id)
        return True

    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                item_id = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                cur = self._store.get_item(item_id)
                if not cur or cur.get("status") != "running":
                    continue
                res = self._execute_fn(cur)
                if res.get("ok"):
                    self._store.update_item(
                        item_id,
                        {
                            "status": "published",
                            "published_at": _utc_iso(),
                            "published_url": str(res.get("published_url") or cur.get("target_url") or ""),
                            "last_error": "",
                        },
                    )
                else:
                    self._store.update_item(
                        item_id,
                        {
                            "status": "failed",
                            "last_error": str(res.get("error") or "Auto-publish failed"),
                        },
                    )
            except Exception as exc:
                try:
                    self._store.update_item(item_id, {"status": "failed", "last_error": str(exc)})
                except Exception:
                    pass
            finally:
                with self._lock:
                    self._queued_or_active.discard(item_id)
                self._on_change(self._store.snapshot())
                self._q.task_done()
