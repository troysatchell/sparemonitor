"""Native WebKit AdBlock (EasyList) & local Browser Plugins helper for SpareMonitor."""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

CACHE_DIR = Path.home() / ".cache" / "mindboard"
RULES_PATH = CACHE_DIR / "adblock_rules.json"
META_PATH = CACHE_DIR / "adblock_meta.json"
PLUGINS_DIR = Path.home() / ".mindboard" / "browser-plugins"

EASYLIST_CONTENT_BLOCKER_URL = "https://easylist-downloads.adblockplus.org/easylist_content_blocker.json"
REFRESH_INTERVAL_SECS = 7 * 86400

_REFRESH_LOCK = threading.Lock()
_REFRESH_INFLIGHT = False

# Fast, rock-solid core ad & tracker rules (valid Apple WKContentRuleList JSON)
# Used immediately before EasyList finishes downloading or when offline.
CORE_ADBLOCK_RULES: list[dict[str, Any]] = [
    {"trigger": {"url-filter": ".*", "if-domain": ["*doubleclick.net", "*googlesyndication.com", "*googleadservices.com", "*adservice.google.com", "*ads.youtube.com", "*pagead2.googlesyndication.com", "*tpc.googlesyndication.com"], "load-type": ["third-party"]}, "action": {"type": "block"}},
    {"trigger": {"url-filter": ".*", "if-domain": ["*taboola.com", "*outbrain.com", "*criteo.com", "*criteo.net", "*amazon-adsystem.com", "*adnxs.com", "*rubiconproject.com", "*pubmatic.com", "*openx.net", "*casalemedia.com", "*moatads.com", "*advertising.com", "*adsrvr.org", "*mediavine.com", "*adthrive.com", "*revcontent.com", "*mgid.com", "*zemanta.com", "*sharethrough.com", "*33across.com", "*yieldmo.com", "*triplelift.com", "*smartadserver.com", "*bidswitch.net", "*contextweb.com", "*lijit.com", "*sovrn.com", "*indexww.com", "*teads.tv", "*spotxchange.com", "*gumgum.com"], "load-type": ["third-party"]}, "action": {"type": "block"}},
    {"trigger": {"url-filter": ".*", "if-domain": ["*google-analytics.com", "*googletagmanager.com", "*hotjar.com", "*fullstory.com", "*mixpanel.com", "*segment.io", "*segment.com", "*amplitude.com", "*scorecardresearch.com", "*quantserve.com", "*bat.bing.com", "*analytics.tiktok.com", "*ads-twitter.com", "*static.ads-twitter.com", "*px.ads.linkedin.com", "*snap.licdn.com", "*tr.snapchat.com", "*clarity.ms", "*newrelic.com", "*nr-data.net", "*omtrdc.net", "*demdex.net", "*krxd.net", "*bluekai.com", "*rlcdn.com", "*tapad.com", "*branch.io"], "load-type": ["third-party"]}, "action": {"type": "block"}},
    {"trigger": {"url-filter": "^https?://[^/]*youtube\\.com/(?:api/stats/ads|pagead/|ptracking|get_midroll_info)", "resource-type": ["raw", "script", "image", "document"]}, "action": {"type": "block"}},
    {"trigger": {"url-filter": "^https?://.*", "unless-domain": ["localhost", "127.0.0.1"]}, "action": {"type": "css-display-none", "selector": "ins.adsbygoogle, [id^='google_ads_iframe'], [id^='div-gpt-ad'], .ad-banner, .ad-container, .ad-slot, .ad-wrapper, .sponsored-ad, ytd-ad-slot-renderer, ytd-promoted-sparkles-web-renderer, ytd-display-ad-renderer, ytd-banner-promo-renderer, #masthead-ad, .ytp-ad-overlay-container, .ytp-ad-text-overlay"}},
]

# Extra modern rules appended onto EasyList so YouTube/modern trackers are covered
SUPPLEMENTAL_RULES: list[dict[str, Any]] = [
    {"trigger": {"url-filter": "^https?://[^/]*youtube\\.com/(?:api/stats/ads|pagead/|ptracking|get_midroll_info)", "resource-type": ["raw", "script", "image", "document"]}, "action": {"type": "block"}},
    {"trigger": {"url-filter": ".*", "if-domain": ["*analytics.tiktok.com", "*clarity.ms", "*bat.bing.com", "*px.ads.linkedin.com"], "load-type": ["third-party"]}, "action": {"type": "block"}},
    {"trigger": {"url-filter": "^https?://[^/]*youtube\\.com/"}, "action": {"type": "css-display-none", "selector": "ytd-ad-slot-renderer, ytd-promoted-sparkles-web-renderer, ytd-display-ad-renderer, ytd-banner-promo-renderer, #masthead-ad, ytd-action-companion-ad-renderer, .ytp-ad-overlay-container, .ytp-ad-text-overlay"}},
]


def get_adblock_status() -> dict[str, Any]:
    """Return current cached EasyList rule count, timestamp, and local custom plugins."""
    meta: dict[str, Any] = {}
    if META_PATH.is_file():
        try:
            meta = json.loads(META_PATH.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    has_full = RULES_PATH.is_file() and RULES_PATH.stat().st_size > 10_000
    plugins = list_local_plugins()
    return {
        "ok": True,
        "has_full_list": has_full,
        "rules_path": str(RULES_PATH),
        "rule_count": int(meta.get("rule_count") or (len(CORE_ADBLOCK_RULES) if not has_full else 0)),
        "updated_at": float(meta.get("updated_at") or 0.0),
        "source": str(meta.get("source") or ("easylist" if has_full else "core")),
        "refreshing": _REFRESH_INFLIGHT,
        "plugins_dir": str(PLUGINS_DIR),
        "plugins": plugins,
    }


def list_local_plugins() -> list[dict[str, Any]]:
    """List user-installed .js / .css plugins in ~/.mindboard/browser-plugins/."""
    PLUGINS_DIR.mkdir(parents=True, exist_ok=True)
    out: list[dict[str, Any]] = []
    try:
        for p in sorted(PLUGINS_DIR.iterdir()):
            if not p.is_file():
                continue
            ext = p.suffix.lower()
            if ext not in (".js", ".css"):
                continue
            out.append({
                "id": p.name,
                "name": p.stem.replace("-", " ").replace("_", " ").strip() or p.name,
                "kind": "css" if ext == ".css" else "js",
                "path": str(p),
                "size": p.stat().st_size,
            })
    except OSError:
        pass
    return out


def refresh_easylist(*, force: bool = False, timeout: float = 25.0) -> dict[str, Any]:
    """Download EasyList Apple Content Blocker JSON, append supplemental rules, and save atomically."""
    global _REFRESH_INFLIGHT
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if not force and RULES_PATH.is_file() and META_PATH.is_file():
        try:
            meta = json.loads(META_PATH.read_text(encoding="utf-8"))
            age = time.time() - float(meta.get("updated_at") or 0.0)
            if age < REFRESH_INTERVAL_SECS and int(meta.get("rule_count") or 0) > 1000:
                return get_adblock_status()
        except Exception:
            pass

    with _REFRESH_LOCK:
        if _REFRESH_INFLIGHT:
            return get_adblock_status()
        _REFRESH_INFLIGHT = True

    try:
        req = urllib.request.Request(
            EASYLIST_CONTENT_BLOCKER_URL,
            headers={"User-Agent": "SpareMonitor/1.0.0 (+https://sparemonitor.com)"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        rules = json.loads(raw.decode("utf-8"))
        if not isinstance(rules, list) or len(rules) < 500:
            raise ValueError("Unexpected EasyList payload")
        # Keep well under WebKit's 150,000-rule compiler cap while preserving all EasyList + supplemental rules
        combined = rules + SUPPLEMENTAL_RULES
        tmp_rules = RULES_PATH.with_suffix(".json.tmp")
        tmp_rules.write_text(json.dumps(combined, separators=(",", ":")), encoding="utf-8")
        tmp_rules.replace(RULES_PATH)
        meta = {
            "rule_count": len(combined),
            "updated_at": time.time(),
            "source": "easylist",
        }
        tmp_meta = META_PATH.with_suffix(".json.tmp")
        tmp_meta.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        tmp_meta.replace(META_PATH)
        with _REFRESH_LOCK:
            _REFRESH_INFLIGHT = False
        return get_adblock_status()
    except Exception as exc:
        with _REFRESH_LOCK:
            _REFRESH_INFLIGHT = False
        st = get_adblock_status()
        st["ok"] = False
        st["error"] = str(exc)
        return st


def ensure_easylist_async() -> None:
    """Kick off a non-blocking background refresh if EasyList isn't cached yet or is stale."""
    if RULES_PATH.is_file() and META_PATH.is_file():
        try:
            meta = json.loads(META_PATH.read_text(encoding="utf-8"))
            if (time.time() - float(meta.get("updated_at") or 0.0)) < REFRESH_INTERVAL_SECS:
                return
        except Exception:
            pass
    t = threading.Thread(target=refresh_easylist, kwargs={"force": False}, daemon=True, name="mindboard-adblock-sync")
    t.start()
