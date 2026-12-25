"""Persistent User Preferences Store for SpareMonitor.

Stores all optional SpareMonitor & Calendar workflow preferences atomically on disk
so settings survive app restarts, sync across WebView/browser tabs via SSE, and
remember exactly how the user wants optional features to behave.
"""
from __future__ import annotations

import copy
import json
import os
import platform
import re
import threading
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from mindboard import __version__

DEFAULT_BUG_INTAKE_URL = "https://sparemonitor.com/api/bugs"
DEFAULT_BUG_EMAIL = "bugs@sparemonitor.com"
_LOCAL_HOME_PATH_RE = re.compile(r"/(?:Users|home)/[^/\s:'\"()]+")
_PRIVATE_CONTEXT_KEYS = frozenset({"active_doc", "board_id", "active_bubble", "workspace_root"})

DEFAULT_PREFS: dict[str, Any] = {
    "theme": "dark",
    "selection_color": "crimson",
    "selection_color_dark": "crimson",
    "selection_color_light": "#253778",
    "color_scheme": "cherry",
    "color_scheme_dark": "cherry",
    "color_scheme_light": "blueberry",
    "custom_scheme": {},
    "custom_scheme_dark": {},
    "custom_scheme_light": {},
    "temp_colors": {},
    "temp_cadence": {
        "hot_max_min": 2,
        "cooling_min": 3,
        "cold_min": 8,
    },
    "glass_dark": {
        "brightness": 72,
        "frost": 1,
        "pop": 140,
        "title_vivid": 139,
        "ink": "dark",
    },
    "glass_light": {
        "brightness": 15,
        "frost": 1,
        "pop": 140,
        "title_vivid": 175,
        "ink": "dark",
    },
    "temp_glass_dark": {
        "brightness": 72,
        "frost": 1,
        "pop": 140,
        "title_vivid": 139,
        "ink": "auto",
    },
    "temp_glass_light": {
        "brightness": 17,
        "frost": 1,
        "pop": 102,
        "title_vivid": 141,
        "ink": "auto",
    },
    "panel_side": "right",
    "sound_enabled": True,
    "prompt_sound": {
        "enabled": True,
        "preset": "arc",
        "pitch": 0.69,
        "stretch": 2.00,
        "vol": 0.35,
        "air": 1.00,
        "shimmer": 1.00,
        "room": 1.00,
    },
    "preview_auto_refresh": True,
    "browser_agent_mode": "copilot",
    "preferred_external_browser": "auto",
    "auto_brief_enabled": True,
    "auto_brief_time": "09:00",
    "wide_tree_default": False,
    "drawer_zoom": 0.85,
    "toolbar_scale": 1.0,
    "avoid_panel_overlap": True,
    "layout_mode": "spiderweb",
    "canvas_motion": "settled",
    "edge_style": "relaxed",
    "focus_pulse": "active",
    "reduce_motion": False,
    "sync_antigravity_read": True,
    "calendar": {
        "visible": True,
        "collapsed": False,
        "default_tab": "all",
        "my_todos_only": True,
        "include_shared_gates": False,
        "show_roadmap_timelines": True,
        "show_completed": False,
    },
    "brief_rail": {
        "open": False,
        "mode": "all",
        "width": 368,
        "height": 0,
        "scale": 1.0,
    },
    "onboarding_completed": False,
    "onboarding_version": 1,
    "anonymous_update_ping": True,
    "anonymous_client_id": "",
    "dismissed_threads": {},
}


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


_VALID_SELECTION_PRESETS = ("crimson", "forest", "cobalt", "ochre", "plum", "graphite")
_VALID_COLOR_SCHEMES = ("cherry", "kiwi", "dragonfruit", "blueberry", "mango", "bloodorange", "custom")
_CUSTOM_SCHEME_ROLES = ("presence", "tldr", "amber", "emerald", "cyan", "cobalt", "crimson")


def _is_hex_color(val: str) -> bool:
    return len(val) == 7 and val.startswith("#") and all(ch in "0123456789abcdef" for ch in val[1:])


def _sanitize_selection_color(raw: Any) -> str:
    sel_c = str(raw or "crimson").strip().lower()
    if sel_c in _VALID_SELECTION_PRESETS or _is_hex_color(sel_c):
        return sel_c
    return "crimson"


def _sanitize_color_scheme(raw: Any) -> str:
    scheme = str(raw or "cherry").strip().lower()
    if scheme == "whiteboard":
        scheme = "cherry"
    return scheme if scheme in _VALID_COLOR_SCHEMES else "cherry"


def _sanitize_custom_scheme(raw_cs: Any) -> dict[str, str]:
    clean_cs: dict[str, str] = {}
    if isinstance(raw_cs, dict):
        for rk in _CUSTOM_SCHEME_ROLES:
            hv = str(raw_cs.get(rk) or "").strip().lower()
            if _is_hex_color(hv):
                clean_cs[rk] = hv
    return clean_cs


class PreferencesStore:
    """Thread-safe atomic JSON preferences store."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._cached_mtime_ns: int = -2
        self._cached_prefs: dict[str, Any] | None = None

    def get_readonly(self) -> dict[str, Any]:
        """Fast mtime-cached read-only snapshot (callers MUST NOT mutate returned dict)."""
        with self._lock:
            try:
                mt_ns = self.path.stat().st_mtime_ns
            except OSError:
                mt_ns = -1
            if self._cached_prefs is not None and self._cached_mtime_ns == mt_ns:
                return self._cached_prefs
            if mt_ns < 0:
                fresh = copy.deepcopy(DEFAULT_PREFS)
                self._cached_mtime_ns = -1
                self._cached_prefs = fresh
                return fresh
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    merged = _deep_merge(DEFAULT_PREFS, raw)
                    # Migrate legacy single-key palette & presence prefs into both dark and light on first load
                    if "selection_color" in raw:
                        if "selection_color_dark" not in raw:
                            merged["selection_color_dark"] = raw["selection_color"]
                        if "selection_color_light" not in raw:
                            merged["selection_color_light"] = raw["selection_color"]
                    if "color_scheme" in raw:
                        if "color_scheme_dark" not in raw:
                            merged["color_scheme_dark"] = raw["color_scheme"]
                        if "color_scheme_light" not in raw:
                            merged["color_scheme_light"] = raw["color_scheme"]
                    if "custom_scheme" in raw and isinstance(raw.get("custom_scheme"), dict):
                        if "custom_scheme_dark" not in raw:
                            merged["custom_scheme_dark"] = copy.deepcopy(raw["custom_scheme"])
                        if "custom_scheme_light" not in raw:
                            merged["custom_scheme_light"] = copy.deepcopy(raw["custom_scheme"])
                    if merged.get("theme") not in ("light", "dark"):
                        merged["theme"] = "dark"
                    merged["selection_color_dark"] = _sanitize_selection_color(merged.get("selection_color_dark"))
                    merged["selection_color_light"] = _sanitize_selection_color(merged.get("selection_color_light"))
                    merged["color_scheme_dark"] = _sanitize_color_scheme(merged.get("color_scheme_dark"))
                    merged["color_scheme_light"] = _sanitize_color_scheme(merged.get("color_scheme_light"))
                    merged["custom_scheme_dark"] = _sanitize_custom_scheme(merged.get("custom_scheme_dark"))
                    merged["custom_scheme_light"] = _sanitize_custom_scheme(merged.get("custom_scheme_light"))
                    active_mode = merged["theme"]
                    merged["selection_color"] = merged[f"selection_color_{active_mode}"]
                    merged["color_scheme"] = merged[f"color_scheme_{active_mode}"]
                    merged["custom_scheme"] = copy.deepcopy(merged[f"custom_scheme_{active_mode}"])
                    if isinstance(merged.get("dismissed_threads"), dict):
                        for bad_k in ("active-chat", "surrounding-hub", "waiting-chat"):
                            merged["dismissed_threads"].pop(bad_k, None)
                    self._cached_mtime_ns = mt_ns
                    self._cached_prefs = merged
                    return merged
            except Exception:
                pass
            fallback = copy.deepcopy(DEFAULT_PREFS)
            self._cached_mtime_ns = mt_ns
            self._cached_prefs = fallback
            return fallback

    def get(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.get_readonly())

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("preferences patch must be an object")
        with self._lock:
            merged = _deep_merge(self.get(), patch)
            # Allow explicit empty-dict resets for custom_scheme* (since _deep_merge preserves existing keys on {})
            for cs_key in ("custom_scheme", "custom_scheme_dark", "custom_scheme_light"):
                if cs_key in patch and isinstance(patch[cs_key], dict) and len(patch[cs_key]) == 0:
                    merged[cs_key] = {}
            # Treat explicit dismissed_threads patches as full replacement so removed keys stay deleted
            if "dismissed_threads" in patch and isinstance(patch["dismissed_threads"], dict):
                merged["dismissed_threads"] = dict(patch["dismissed_threads"])
            # Sanitize enum fields
            if merged.get("theme") not in ("light", "dark"):
                merged["theme"] = "dark"
            active_mode = merged["theme"]
            # Legacy single-key writes update ONLY the active mode unless that mode's key was explicitly patched
            if "selection_color" in patch and f"selection_color_{active_mode}" not in patch:
                merged[f"selection_color_{active_mode}"] = patch["selection_color"]
            if "color_scheme" in patch and f"color_scheme_{active_mode}" not in patch:
                merged[f"color_scheme_{active_mode}"] = patch["color_scheme"]
            if "custom_scheme" in patch and isinstance(patch.get("custom_scheme"), dict) and f"custom_scheme_{active_mode}" not in patch:
                merged[f"custom_scheme_{active_mode}"] = copy.deepcopy(merged.get("custom_scheme"))

            merged["selection_color_dark"] = _sanitize_selection_color(merged.get("selection_color_dark"))
            merged["selection_color_light"] = _sanitize_selection_color(merged.get("selection_color_light"))
            merged["color_scheme_dark"] = _sanitize_color_scheme(merged.get("color_scheme_dark"))
            merged["color_scheme_light"] = _sanitize_color_scheme(merged.get("color_scheme_light"))
            merged["custom_scheme_dark"] = _sanitize_custom_scheme(merged.get("custom_scheme_dark"))
            merged["custom_scheme_light"] = _sanitize_custom_scheme(merged.get("custom_scheme_light"))

            # Mirror active mode to legacy keys for backwards compatibility
            merged["selection_color"] = merged[f"selection_color_{active_mode}"]
            merged["color_scheme"] = merged[f"color_scheme_{active_mode}"]
            merged["custom_scheme"] = copy.deepcopy(merged[f"custom_scheme_{active_mode}"])
            raw_tc = merged.get("temp_colors")
            clean_tc: dict[str, str] = {}
            if isinstance(raw_tc, dict):
                for tk in ("hot", "warm", "cooling", "cold"):
                    hv = str(raw_tc.get(tk) or "").strip().lower()
                    if len(hv) == 7 and hv.startswith("#") and all(ch in "0123456789abcdef" for ch in hv[1:]):
                        clean_tc[tk] = hv
            merged["temp_colors"] = clean_tc
            raw_cad = merged.get("temp_cadence") if isinstance(merged.get("temp_cadence"), dict) else {}
            def _cad_int(key: str, default: int, lo: int, hi: int) -> int:
                try:
                    return max(lo, min(hi, int(round(float(raw_cad.get(key, default))))))
                except (TypeError, ValueError):
                    return default
            hot_max_m = _cad_int("hot_max_min", 2, 1, 60)
            cooling_m = max(hot_max_m, _cad_int("cooling_min", 3, 1, 120))
            cold_m = max(cooling_m + 1, _cad_int("cold_min", 8, 2, 240))
            merged["temp_cadence"] = {
                "hot_max_min": hot_max_m,
                "cooling_min": cooling_m,
                "cold_min": cold_m,
            }

            def _sanitize_glass_mode(raw_g: Any, defaults: dict[str, Any]) -> dict[str, Any]:
                g = raw_g if isinstance(raw_g, dict) else {}
                def _ci(k: str, lo: int, hi: int) -> int:
                    try:
                        return max(lo, min(hi, int(g.get(k, defaults[k]))))
                    except (TypeError, ValueError):
                        return int(defaults[k])
                ink_val = str(g.get("ink", defaults["ink"])).strip().lower()
                if ink_val not in ("auto", "dark", "light"):
                    ink_val = defaults["ink"]
                return {
                    "brightness": _ci("brightness", 15, 100),
                    "frost": _ci("frost", 0, 100),
                    "pop": _ci("pop", 20, 260),
                    "title_vivid": _ci("title_vivid", 40, 240),
                    "ink": ink_val,
                }

            merged["glass_dark"] = _sanitize_glass_mode(merged.get("glass_dark"), DEFAULT_PREFS["glass_dark"])
            merged["glass_light"] = _sanitize_glass_mode(merged.get("glass_light"), DEFAULT_PREFS["glass_light"])
            merged["temp_glass_dark"] = _sanitize_glass_mode(merged.get("temp_glass_dark"), DEFAULT_PREFS["temp_glass_dark"])
            merged["temp_glass_light"] = _sanitize_glass_mode(merged.get("temp_glass_light"), DEFAULT_PREFS["temp_glass_light"])
            # Drop deprecated shared flat keys if still present
            for legacy_k in ("glass_brightness", "glass_frost", "glass_pop", "glass_title_vivid", "glass_ink"):
                merged.pop(legacy_k, None)
            merged["anonymous_update_ping"] = bool(merged.get("anonymous_update_ping", True))
            cid = str(merged.get("anonymous_client_id") or "").strip().lower()
            merged["anonymous_client_id"] = cid if re.fullmatch(r"[a-f0-9-]{12,64}", cid) else ""
            if merged.get("panel_side") not in ("left", "right"):
                merged["panel_side"] = "right"
            if merged.get("layout_mode") not in ("spiderweb", "fractal", "organic"):
                merged["layout_mode"] = "spiderweb"
            if merged.get("canvas_motion") not in ("settled", "living", "still"):
                merged["canvas_motion"] = "settled"
            pref_ext = re.sub(r"[^a-z0-9._-]+", "", str(merged.get("preferred_external_browser") or "auto").strip().lower())[:64]
            merged["preferred_external_browser"] = pref_ext or "auto"
            if merged.get("edge_style") not in ("relaxed", "elastic"):
                merged["edge_style"] = "relaxed"
            if merged.get("focus_pulse") not in ("active", "all", "none"):
                merged["focus_pulse"] = "active"
            merged["reduce_motion"] = bool(merged.get("reduce_motion", False))
            merged["sync_antigravity_read"] = bool(merged.get("sync_antigravity_read", True))
            merged["auto_brief_enabled"] = bool(merged.get("auto_brief_enabled", True))
            raw_bt = str(merged.get("auto_brief_time") or "09:00").strip()
            bt_m = re.fullmatch(r"(\d{1,2}):(\d{2})", raw_bt)
            if bt_m:
                bt_h, bt_min = int(bt_m.group(1)), int(bt_m.group(2))
                merged["auto_brief_time"] = f"{bt_h:02d}:{bt_min:02d}" if (0 <= bt_h <= 23 and 0 <= bt_min <= 59) else "09:00"
            else:
                merged["auto_brief_time"] = "09:00"
            if merged.get("browser_agent_mode") not in ("readonly", "copilot", "auto"):
                merged["browser_agent_mode"] = "copilot"
            raw_ps = merged.get("prompt_sound") if isinstance(merged.get("prompt_sound"), dict) else {}
            ps_def = DEFAULT_PREFS["prompt_sound"]
            ps_preset = str(raw_ps.get("preset", ps_def["preset"]) or ps_def["preset"]).strip().lower()
            if ps_preset not in ("arc", "glass", "whip", "swell"):
                ps_preset = ps_def["preset"]
            def _ps_float(key: str, lo: float, hi: float) -> float:
                try:
                    return round(max(lo, min(hi, float(raw_ps.get(key, ps_def[key])))), 2)
                except (TypeError, ValueError):
                    return float(ps_def[key])
            merged["prompt_sound"] = {
                "enabled": bool(raw_ps.get("enabled", True)),
                "preset": ps_preset,
                "pitch": _ps_float("pitch", 0.45, 1.40),
                "stretch": _ps_float("stretch", 0.60, 2.00),
                "vol": _ps_float("vol", 0.15, 1.50),
                "air": _ps_float("air", 0.00, 1.60),
                "shimmer": _ps_float("shimmer", 0.00, 2.00),
                "room": _ps_float("room", 0.00, 2.00),
            }
            try:
                merged["drawer_zoom"] = round(max(0.65, min(1.65, float(merged.get("drawer_zoom", 0.85)))), 3)
            except (TypeError, ValueError):
                merged["drawer_zoom"] = 0.85
            try:
                merged["toolbar_scale"] = round(max(0.85, min(1.25, float(merged.get("toolbar_scale", 1.0)))), 2)
            except (TypeError, ValueError):
                merged["toolbar_scale"] = 1.0
            cal = merged.get("calendar")
            if isinstance(cal, dict):
                if cal.get("default_tab") not in ("all", "events", "todos", "timelines"):
                    cal["default_tab"] = "all"
            br = merged.get("brief_rail")
            if isinstance(br, dict):
                br["open"] = bool(br.get("open", False))
                if br.get("mode") not in ("all", "now", "wrapup"):
                    br["mode"] = "all"
                try:
                    br["width"] = max(210, min(920, int(br.get("width", 368))))
                except (TypeError, ValueError):
                    br["width"] = 368
                try:
                    raw_h = int(br.get("height", 0))
                    br["height"] = 0 if raw_h <= 0 else max(180, min(1800, raw_h))
                except (TypeError, ValueError):
                    br["height"] = 0
                try:
                    br["scale"] = round(max(0.65, min(1.90, float(br.get("scale", 1.0)))), 3)
                except (TypeError, ValueError):
                    br["scale"] = 1.0
            merged["onboarding_completed"] = bool(merged.get("onboarding_completed", False))
            try:
                merged["onboarding_version"] = max(0, min(99, int(merged.get("onboarding_version", 1))))
            except (TypeError, ValueError):
                merged["onboarding_version"] = 1
            raw_dt = merged.get("dismissed_threads")
            clean_dt: dict[str, float] = {}
            if isinstance(raw_dt, dict):
                pairs: list[tuple[str, float]] = []
                for dk, dv in raw_dt.items():
                    k_str = str(dk or "").strip()[:120]
                    if not k_str or k_str in ("active-chat", "surrounding-hub", "waiting-chat"):
                        continue
                    try:
                        ts_val = float(dv)
                    except (TypeError, ValueError):
                        continue
                    if ts_val > 0:
                        pairs.append((k_str, ts_val))
                pairs.sort(key=lambda it: it[1], reverse=True)
                for k_str, ts_val in pairs[:200]:
                    clean_dt[k_str] = ts_val
            merged["dismissed_threads"] = clean_dt
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            try:
                self._cached_mtime_ns = self.path.stat().st_mtime_ns
                self._cached_prefs = copy.deepcopy(merged)
            except OSError:
                self._cached_mtime_ns = -2
                self._cached_prefs = None
            return merged

    def get_anonymous_client_id(self) -> str:
        """Return a stable random anonymous ID for update checks, or '' if opted out."""
        with self._lock:
            cur = self.get()
            if not cur.get("anonymous_update_ping", True):
                return ""
            cid = str(cur.get("anonymous_client_id") or "").strip().lower()
            if re.fullmatch(r"[a-f0-9-]{12,64}", cid):
                return cid
            new_id = uuid.uuid4().hex[:24]
            self.update({"anonymous_client_id": new_id})
            return new_id

    def set_thread_dismissed(self, keys: list[str], dismissed: bool, *, mtime: float = 0.0) -> dict[str, float]:
        """Atomically dismiss or restore a chat thread by bubble_id / session_id keys."""
        import time as _time

        clean_keys = [
            str(k or "").strip()[:120]
            for k in keys
            if str(k or "").strip() and str(k or "").strip() not in ("active-chat", "surrounding-hub", "waiting-chat")
        ]
        if not clean_keys:
            raise ValueError("bubble_id or session_id is required")
        with self._lock:
            cur = self.get()
            dt = dict(cur.get("dismissed_threads") or {})
            for bad_k in ("active-chat", "surrounding-hub", "waiting-chat"):
                dt.pop(bad_k, None)
            if dismissed:
                stamp = max(float(mtime or 0.0), _time.time())
                for k in clean_keys:
                    dt[k] = stamp
            else:
                for k in clean_keys:
                    dt.pop(k, None)
            # Write directly so removed keys are actually deleted (not re-merged by _deep_merge)
            cur["dismissed_threads"] = dt
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            try:
                self._cached_mtime_ns = self.path.stat().st_mtime_ns
                self._cached_prefs = copy.deepcopy(cur)
            except OSError:
                self._cached_mtime_ns = -2
                self._cached_prefs = None
            return dict(cur["dismissed_threads"])


class DailyProgressStore:
    """Thread-safe atomic JSON store for checked-off daily briefing/progress items."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._cached_mtime_ns: int = -2
        self._cached_data: dict[str, Any] | None = None

    def _load(self) -> dict[str, Any]:
        try:
            mt_ns = self.path.stat().st_mtime_ns
        except OSError:
            self._cached_mtime_ns = -1
            self._cached_data = {"days": {}}
            return self._cached_data
        if self._cached_data is not None and self._cached_mtime_ns == mt_ns:
            return self._cached_data
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("days"), dict):
                self._cached_mtime_ns = mt_ns
                self._cached_data = raw
                return raw
        except Exception:
            pass
        self._cached_mtime_ns = mt_ns
        self._cached_data = {"days": {}}
        return self._cached_data

    def _save(self, data: dict[str, Any]) -> None:
        days = data.get("days")
        if isinstance(days, dict):
            cutoff = (date.today() - timedelta(days=14)).isoformat()
            stale = [k for k in days.keys() if isinstance(k, str) and k < cutoff]
            for k in stale:
                days.pop(k, None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)
        try:
            self._cached_mtime_ns = self.path.stat().st_mtime_ns
            self._cached_data = copy.deepcopy(data)
        except OSError:
            self._cached_mtime_ns = -2
            self._cached_data = None

    def get_checked(self, day_iso: str | None = None) -> dict[str, dict[str, Any]]:
        key = day_iso or date.today().isoformat()
        with self._lock:
            data = self._load()
            day_map = data.get("days", {}).get(key)
            if isinstance(day_map, dict):
                return copy.deepcopy(day_map)
            return {}

    def set_checked(
        self,
        item_id: str,
        done: bool,
        *,
        text: str = "",
        project: str = "",
        bubble_id: str = "",
        day_iso: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        clean_id = (item_id or "").strip()
        if not clean_id:
            raise ValueError("item_id is required")
        key = day_iso or date.today().isoformat()
        with self._lock:
            data = self._load()
            days = data.setdefault("days", {})
            day_map = days.setdefault(key, {})
            if not isinstance(day_map, dict):
                day_map = {}
                days[key] = day_map
            if done:
                day_map[clean_id] = {
                    "id": clean_id,
                    "done": True,
                    "text": (text or "").strip()[:240],
                    "project": (project or "").strip()[:60],
                    "bubble_id": (bubble_id or "").strip()[:120],
                    "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                }
            else:
                day_map.pop(clean_id, None)
            self._save(data)
            return copy.deepcopy(day_map)


def _redact_local_paths(text: str) -> str:
    """Replace local user home directories with ~ so bug reports never leak usernames."""
    return _LOCAL_HOME_PATH_RE.sub("~", text or "")


def _collect_runtime_diagnostics() -> dict[str, Any]:
    mac_ver = platform.mac_ver()[0] if platform.system() == "Darwin" else ""
    info: dict[str, Any] = {
        "app_version": __version__,
        "os": platform.system(),
        "arch": platform.machine(),
    }
    if mac_ver:
        info["macos_version"] = mac_ver
    return info


def sanitize_bug_payload_for_remote(report: dict[str, Any]) -> dict[str, Any]:
    """Build a privacy-safe JSON payload for remote delivery to SpareMonitor."""
    raw_ctx = report.get("context") if isinstance(report.get("context"), dict) else {}
    safe_ctx: dict[str, Any] = {}
    for k, v in raw_ctx.items():
        if k in _PRIVATE_CONTEXT_KEYS:
            continue
        if isinstance(v, str):
            safe_ctx[k] = _redact_local_paths(v)[:240]
        elif isinstance(v, (int, float, bool)) or v is None:
            safe_ctx[k] = v

    safe_errs: list[dict[str, str]] = []
    for item in (report.get("recent_errors") or [])[:15]:
        if isinstance(item, dict):
            safe_errs.append(
                {
                    "at": str(item.get("at") or "")[:40],
                    "kind": str(item.get("kind") or "error")[:32],
                    "message": _redact_local_paths(str(item.get("message") or ""))[:360],
                    "source": _redact_local_paths(str(item.get("source") or ""))[:180],
                }
            )

    return {
        "report_id": str(report.get("id") or ""),
        "product": "SpareMonitor",
        "kind": str(report.get("kind") or "bug"),
        "source": "app",
        "app_version": str(safe_ctx.get("app_version") or __version__),
        "area": str(report.get("area") or "general"),
        "description": str(report.get("description") or "")[:2000],
        "contact": str(report.get("contact") or "")[:160],
        "context": safe_ctx,
        "recent_errors": safe_errs,
        "created_at": str(report.get("created_at") or ""),
    }


def build_bug_mailto_url(report: dict[str, Any], *, to_email: str = DEFAULT_BUG_EMAIL) -> str:
    """Build a pre-filled, privacy-sanitized mailto: URL for offline bug fallback."""
    from urllib.parse import quote

    payload = sanitize_bug_payload_for_remote(report)
    area = payload.get("area") or "general"
    desc = payload.get("description") or ""
    snippet = re.sub(r"\s+", " ", desc).strip()[:60] or "Report"
    subject = f"[SpareMonitor Bug · {area}] {snippet}"
    lines = [
        f"SpareMonitor Bug Report ({payload.get('report_id') or 'bug'})",
        f"Area: {area}",
        f"Reported: {payload.get('created_at') or ''}",
    ]
    if payload.get("contact"):
        lines.append(f"Contact: {payload['contact']}")
    lines.extend(["", desc])
    ctx = payload.get("context") or {}
    ctx_pairs = [f"{k}={v}" for k, v in ctx.items() if v not in ("", None)]
    if ctx_pairs:
        lines.extend(["", f"Diagnostics: {', '.join(ctx_pairs)}"])
    errs = payload.get("recent_errors") or []
    if errs:
        lines.extend(["", "Recent errors:"])
        for err in errs[-5:]:
            src = f" ({err['source']})" if err.get("source") else ""
            lines.append(f"- [{err.get('kind') or 'error'}] {err.get('message') or ''}{src}")
    body = "\n".join(lines)[:4000]
    return f"mailto:{quote(to_email, safe='@.+_-')}?subject={quote(subject)}&body={quote(body)}"


def submit_bug_report_remote(
    report: dict[str, Any],
    endpoint_url: str,
    *,
    timeout: float = 4.5,
) -> tuple[bool, str, str]:
    """POST a sanitized bug report to the SpareMonitor intake endpoint.

    Returns (delivered, remote_id, error_message).
    """
    url = (endpoint_url or "").strip()
    if not url or url.lower() in {"off", "none", "disabled", "false"}:
        return False, "", "Remote bug intake disabled"

    body = json.dumps(sanitize_bug_payload_for_remote(report), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"SpareMonitor/{__version__}",
        },
        method="POST",
    )
    try:
        from urllib.parse import urlparse

        parsed_host = (urlparse(url).hostname or "").lower()
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if parsed_host in {"127.0.0.1", "localhost", "::1"}
            else urllib.request.build_opener()
        )
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            raw_resp = resp.read(4096).decode("utf-8", errors="replace")
            if 200 <= status < 300:
                parsed: dict[str, Any] = {}
                try:
                    obj = json.loads(raw_resp)
                    if isinstance(obj, dict):
                        parsed = obj
                except Exception:
                    parsed = {}
                raw_via = parsed.get("delivered_via")
                delivered_via = (
                    [str(ch).strip() for ch in raw_via if str(ch).strip()]
                    if isinstance(raw_via, list)
                    else []
                )
                if bool(parsed.get("ok")) and len(delivered_via) > 0:
                    remote_id = str(parsed.get("id") or parsed.get("report_id") or "")[:80]
                    return True, remote_id, ""
                err_msg = str(parsed.get("error") or parsed.get("message") or "").strip()[:140]
                if not err_msg:
                    err_msg = "Bug intake did not confirm any delivery channel"
                return False, "", err_msg
            return False, "", f"Server returned HTTP {status}"
    except urllib.error.HTTPError as exc:
        return False, "", f"Server returned HTTP {exc.code}"
    except Exception as exc:
        reason = str(getattr(exc, "reason", "") or exc).strip()
        return False, "", (reason[:140] or "Could not reach sparemonitor.com")


class BugReportStore:
    """Thread-safe atomic JSON store for in-app SpareMonitor feedback & bug reports."""

    VALID_KINDS = ("bug", "idea", "love", "feedback")
    VALID_AREAS = ("general", "ui", "calendar", "browser", "threads", "canvas")
    VALID_STATUSES = ("open", "resolved")
    VALID_DELIVERY_STATUSES = ("sent", "queued", "local")

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"reports": []}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("reports"), list):
                return raw
        except Exception:
            pass
        return {"reports": []}

    def _save(self, data: dict[str, Any]) -> None:
        reports = data.get("reports")
        if isinstance(reports, list) and len(reports) > 200:
            data["reports"] = reports[:200]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def add_report(
        self,
        *,
        description: str,
        kind: str = "bug",
        area: str = "general",
        contact: str = "",
        context: dict[str, Any] | None = None,
        recent_errors: list[dict[str, Any]] | None = None,
        include_diagnostics: bool = True,
        delivery_status: str = "queued",
    ) -> dict[str, Any]:
        clean_desc = (description or "").strip()
        if not clean_desc:
            raise ValueError("description is required")
        clean_kind = (kind or "bug").strip().lower()
        if clean_kind not in self.VALID_KINDS:
            clean_kind = "bug"
        clean_area = (area or "general").strip().lower()
        if clean_area not in self.VALID_AREAS:
            clean_area = "general"
        clean_contact = (contact or "").strip()[:160]
        clean_delivery = (delivery_status or "queued").strip().lower()
        if clean_delivery not in self.VALID_DELIVERY_STATUSES:
            clean_delivery = "queued"
        clean_ctx: dict[str, Any] = _collect_runtime_diagnostics() if include_diagnostics else {}
        if isinstance(context, dict):
            for k, v in list(context.items())[:24]:
                key = str(k or "").strip()[:48]
                if not key or key in _PRIVATE_CONTEXT_KEYS:
                    continue
                if isinstance(v, (str, int, float, bool)) or v is None:
                    clean_ctx[key] = _redact_local_paths(v)[:240] if isinstance(v, str) else v
        clean_errs: list[dict[str, Any]] = []
        if isinstance(recent_errors, list):
            for item in recent_errors[:15]:
                if isinstance(item, dict):
                    clean_errs.append(
                        {
                            "at": str(item.get("at") or "")[:40],
                            "kind": str(item.get("kind") or "error")[:32],
                            "message": _redact_local_paths(str(item.get("message") or ""))[:360],
                            "source": _redact_local_paths(str(item.get("source") or ""))[:180],
                        }
                    )
                elif isinstance(item, str) and item.strip():
                    clean_errs.append(
                        {"at": "", "kind": "error", "message": _redact_local_paths(item.strip())[:360], "source": ""}
                    )
        report = {
            "id": f"bug-{uuid.uuid4().hex[:8]}",
            "kind": clean_kind,
            "description": clean_desc[:2000],
            "area": clean_area,
            "contact": clean_contact,
            "status": "open",
            "delivery_status": clean_delivery,
            "delivery_error": "",
            "delivered_at": "",
            "remote_id": "",
            "context": clean_ctx,
            "recent_errors": clean_errs,
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "resolved_at": "",
        }
        with self._lock:
            data = self._load()
            data["reports"].insert(0, report)
            self._save(data)
        return copy.deepcopy(report)

    def get_report(self, report_id: str) -> dict[str, Any] | None:
        clean_id = (report_id or "").strip()
        if not clean_id:
            return None
        with self._lock:
            data = self._load()
            for rep in data["reports"]:
                if rep.get("id") == clean_id:
                    return copy.deepcopy(rep)
        return None

    def mark_delivery(
        self,
        report_id: str,
        *,
        delivered: bool,
        remote_id: str = "",
        error: str = "",
    ) -> dict[str, Any] | None:
        clean_id = (report_id or "").strip()
        if not clean_id:
            return None
        with self._lock:
            data = self._load()
            for rep in data["reports"]:
                if rep.get("id") != clean_id:
                    continue
                if delivered:
                    rep["delivery_status"] = "sent"
                    rep["delivery_error"] = ""
                    rep["delivered_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
                    if remote_id:
                        rep["remote_id"] = str(remote_id)[:80]
                else:
                    rep["delivery_status"] = "queued"
                    rep["delivery_error"] = str(error or "")[:180]
                self._save(data)
                return copy.deepcopy(rep)
        return None

    def update_report(self, report_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        clean_id = (report_id or "").strip()
        if not clean_id or not isinstance(patch, dict):
            return None
        with self._lock:
            data = self._load()
            for rep in data["reports"]:
                if rep.get("id") != clean_id:
                    continue
                if "status" in patch:
                    st = str(patch["status"] or "").strip().lower()
                    if st in self.VALID_STATUSES:
                        rep["status"] = st
                        rep["resolved_at"] = (
                            datetime.now().astimezone().isoformat(timespec="seconds")
                            if st == "resolved"
                            else ""
                        )
                if "description" in patch and str(patch["description"] or "").strip():
                    rep["description"] = str(patch["description"]).strip()[:2000]
                if "area" in patch:
                    ar = str(patch["area"] or "").strip().lower()
                    if ar in self.VALID_AREAS:
                        rep["area"] = ar
                if "contact" in patch:
                    rep["contact"] = str(patch["contact"] or "").strip()[:160]
                self._save(data)
                return copy.deepcopy(rep)
        return None

    def delete_report(self, report_id: str) -> bool:
        clean_id = (report_id or "").strip()
        if not clean_id:
            return False
        with self._lock:
            data = self._load()
            before = len(data["reports"])
            data["reports"] = [r for r in data["reports"] if r.get("id") != clean_id]
            if len(data["reports"]) != before:
                self._save(data)
                return True
        return False

    def build_payload(self) -> dict[str, Any]:
        with self._lock:
            data = self._load()
            reports = copy.deepcopy(data.get("reports") or [])
        open_count = sum(1 for r in reports if (r.get("status") or "open") == "open")
        sent_count = sum(1 for r in reports if (r.get("delivery_status") or "") == "sent")
        queued_count = sum(1 for r in reports if (r.get("delivery_status") or "local") == "queued")
        return {
            "ok": True,
            "reports": reports,
            "open_count": open_count,
            "sent_count": sent_count,
            "queued_count": queued_count,
            "total": len(reports),
            "fallback_email": DEFAULT_BUG_EMAIL,
        }
