"""Threaded HTTP + SSE live server for SpareMonitor (Startup MDs + Live Context + Curated Boards)."""
from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import http.client
import json
import mimetypes
import os
import platform
import queue
import re
import secrets
import select
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse
import urllib.request

from mindboard import __version__
from mindboard import adblock as adblock_engine
from mindboard.agent_connect import connect_all_agents, get_agent_connect_status
from mindboard.ai_config import update_ai_config
from mindboard.ai_engine import (
    clear_ai_cache_for_session,
    get_public_ai_config_snapshot,
    get_simple_doc_explanation,
    is_in_chat_walkthrough_prompt,
    reload_ai_config,
    run_contextual_ai_prompt,
    synthesize_voice_tts,
    test_ai_provider,
    transcribe_voice_audio,
)
from mindboard.automations import (
    AutomationsStore,
    SerializedAutomationRunner,
    execute_automation_item,
    start_automation_scheduler,
)
from mindboard.browser_bridge import (
    BROWSER_AGENT_JS,
    BrowserBridge,
    WebHistoryStore,
    WebPinStore,
    list_local_chrome_profiles,
    normalize_browser_url,
    popout_in_external_browser,
    resolve_external_browser,
)
from mindboard.paths import (
    get_boards_dir,
    get_state_file,
    is_safe_workspace_root,
    write_server_info,
    write_token_file,
)
from mindboard.context import (
    CHAT_ACTIVE_TTL_SECONDS,
    PAST_THREAD_RETENTION_SECONDS,
    _is_session_working,
    build_live_context_board,
    build_overnight_briefing,
    build_thread_handoff_prompt,
    build_universe_board,
    compute_session_future_sync,
    compute_thread_temperature,
    discover_chat_artifacts,
    discover_chat_visuals,
    discover_live_previews,
    discover_recent_chats,
    discover_recent_repos,
    enhance_session_prompt_for_founder,
    get_chat_activity,
)
from mindboard.dispatch import (
    capture_screen_region_to_clipboard,
    copy_png_file_to_clipboard,
    dispatch_chat_reply,
    dispatch_new_chat,
    dispatch_question_answer,
    focus_chat_in_editor,
    is_accessibility_trusted,
    list_available_editors,
    list_dispatch_jobs,
    pick_reply_images_macos,
    queue_antigravity_read_sync,
    record_pending_dispatch_prompt,
    resolve_staged_reply_image,
    spawn_fresh_handoff_chat,
    stage_reply_images,
    sync_antigravity_read_indicators,
)
from mindboard.calendar_engine import CalendarStore, sync_calendar_completion_to_agents
from mindboard.docs_engine import build_startup_docs_board, extract_linked_html_pages, parse_markdown_tree, scan_startup_docs
from mindboard.prefs import (
    DEFAULT_BUG_EMAIL,
    DEFAULT_BUG_INTAKE_URL,
    BugReportStore,
    DailyProgressStore,
    PreferencesStore,
    build_bug_mailto_url,
    submit_bug_report_remote,
)
from mindboard.store import BoardStore, is_safe_readable_workspace_doc, now_iso, write_workspace_doc
from mindboard.voice_engine import resolve_voice_command


class EventHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: dict[queue.Queue[str | None], frozenset[str] | None] = {}

    def subscribe(self, allowed_events: set[str] | None = None) -> queue.Queue[str | None]:
        q: queue.Queue[str | None] = queue.Queue(maxsize=256)
        filt = frozenset(e.strip() for e in allowed_events if e.strip()) if allowed_events else None
        with self._lock:
            self._subs[q] = filt if filt else None
        return q

    def unsubscribe(self, q: queue.Queue[str | None]) -> None:
        with self._lock:
            self._subs.pop(q, None)

    def broadcast(self, event: str, payload: Any) -> None:
        msg: str | None = None
        with self._lock:
            dead: list[queue.Queue[str | None]] = []
            for q, filt in self._subs.items():
                if filt is not None and event not in filt:
                    continue
                if msg is None:
                    msg = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    # Keep slow/backgrounded clients alive with the newest state instead of
                    # silently dropping them into a zombie ping-only SSE loop.
                    try:
                        q.get_nowait()
                        q.put_nowait(msg)
                    except (queue.Empty, queue.Full):
                        dead.append(q)
            for q in dead:
                self._subs.pop(q, None)
                # Close wedged streams cleanly so browser EventSource auto-reconnects & resyncs.
                try:
                    while True:
                        q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass

    def close_all(self) -> None:
        """Wake all blocked SSE subscriber loops immediately on server shutdown."""
        with self._lock:
            subs = list(self._subs.keys())
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(None)
                except Exception:
                    pass


class _RevisionCache(dict):
    """Dict tracking monotonic integer revisions per key for safe cached JSON serialization."""

    def __init__(self) -> None:
        super().__init__()
        self._rev_lock = threading.Lock()
        self._revs: dict[str, int] = {}

    def __setitem__(self, key: str, value: Any) -> None:
        with self._rev_lock:
            super().__setitem__(key, value)
            self._revs[key] = self._revs.get(key, 0) + 1

    def bump(self, key: str) -> int:
        with self._rev_lock:
            nxt = self._revs.get(key, 0) + 1
            self._revs[key] = nxt
            return nxt

    def rev(self, key: str) -> int:
        with self._rev_lock:
            return self._revs.get(key, 0)


_ALLOWED_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$", re.IGNORECASE)
_DENIED_PREVIEW_PORTS = frozenset(
    {
        11434, 9222, 9229, 8888, 8200, 6333, 9200,
        5432, 6379, 27017, 11211, 2375, 2376, 3306, 9000,
    }
)
_SENSITIVE_SERVED_EXTS = frozenset({".pem", ".key", ".sqlite", ".sqlite3", ".db", ".p12", ".pfx", ".crt", ".cer", ".der", ".env"})
_ALLOWED_MEDIA_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".mp4", ".mov", ".webm", ".m4v"})
_AGY_BRAIN_ROOT = (Path.home() / ".gemini" / "antigravity" / "brain").resolve()


def _is_agy_user_uploaded_media(target: Path) -> bool:
    """Allow Antigravity chat user uploads strictly under ~/.gemini/antigravity/brain/<conv_id>/.user_uploaded/."""
    try:
        resolved = target.resolve()
        rel = resolved.relative_to(_AGY_BRAIN_ROOT)
    except (ValueError, OSError):
        return False
    parts = rel.parts
    if len(parts) < 3:
        return False
    if parts[0].startswith(".") or parts[1] != ".user_uploaded":
        return False
    if any(seg.startswith(".") for seg in parts[2:]):
        return False
    if resolved.name.lower().startswith(".env"):
        return False
    return resolved.suffix.lower() in _ALLOWED_MEDIA_EXTS


def _has_sensitive_rel_parts(rel_path: str) -> bool:
    for seg in Path(rel_path).parts:
        if not seg or seg in (".", ".."):
            continue
        if seg.startswith("."):
            return True
    name_low = Path(rel_path).name.lower()
    if name_low.startswith(".env"):
        return True
    if Path(rel_path).suffix.lower() in _SENSITIVE_SERVED_EXTS:
        return True
    return False


def _is_sensitive_served_file(target: Path, owner_root: Path) -> bool:
    try:
        rel = target.relative_to(owner_root)
    except ValueError:
        return True
    if not rel.parts:
        return False
    if target.name.lower().startswith(".env"):
        return True
    if target.suffix.lower() in _SENSITIVE_SERVED_EXTS:
        return True
    if _is_agy_user_uploaded_media(target):
        return False
    if target.is_file() and is_safe_readable_workspace_doc(target, owner_root):
        return False
    for seg in rel.parts:
        if seg.startswith("."):
            return True
    return False


def _reveal_in_macos_finder(target: Path, *, open_folder: bool = False) -> None:
    """Open or highlight `target` inside native macOS Finder (`open` / `open -R`)."""
    if open_folder:
        folder = target if target.is_dir() else target.parent
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["open", "-R", str(target)])


def _build_preview_finder_bridge_js(owner_root: Path, page_rel_dir: str) -> str:
    """Self-contained Finder bridge injected into `/preview-file/*` HTML pages.

    1. Transparently routes `fetch('/api/reveal-file', ...)` on the isolated preview port to
       `POST /preview-file/__reveal__` (zero auth-token leakage, strict allowed-workspace jail).
    2. Exposes `window.sparemonitorRevealInFinder(path, opts)` for preview pages.
    3. Adds macOS Option-click (`⌥-Click`) and right-click `Reveal in Finder` / `Open Folder`
       on local images, videos, `[data-reveal-path]`, `[data-src]`, and `.meta-file` labels.
    """
    root_json = json.dumps(str(owner_root))
    rel_dir_json = json.dumps(page_rel_dir if page_rel_dir not in ("", ".") else "")
    return (
        "<script data-sm-finder-bridge=\"1\">(function(){"
        f"var ROOT={root_json},REL_DIR={rel_dir_json};"
        "window.__SM_PREVIEW_ROOT__=ROOT;"
        "var origFetch=window.fetch;"
        "function normRel(p){"
        "var s=String(p||'').trim();if(!s)return '';"
        "try{if(/^https?:\\/\\//i.test(s)||s.startsWith('/')){var u=new URL(s,location.origin);"
        "if(u.pathname.startsWith('/preview-file/')){var rest=decodeURIComponent(u.pathname.slice(14));var sl=rest.indexOf('/');return sl>0?rest.slice(sl+1):rest;}"
        "if(u.pathname==='/api/media'&&u.searchParams.get('path'))return u.searchParams.get('path');}}catch(_){}"
        "if(s.startsWith('./'))s=s.slice(2);"
        "if(REL_DIR&&!s.startsWith('/')&&!s.startsWith(REL_DIR+'/')&&s.indexOf('://')===-1){"
        "return s;}"
        "return s;}"
        "async function revealReq(pathStr,opts){"
        "var o=opts||{};var p=String(pathStr||'').trim();"
        "var res=await origFetch.call(window,'/preview-file/__reveal__',{"
        "method:'POST',headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({path:p||'.',root:o.root||ROOT,page_dir:REL_DIR,open_folder:!!o.openFolder})"
        "});"
        "return res;}"
        "window.sparemonitorRevealInFinder=async function(pathStr,opts){"
        "try{var r=await revealReq(pathStr,opts);return await r.json();}catch(e){return {ok:false,error:String(e)};}};"
        "if(origFetch){window.fetch=function(input,init){"
        "try{var u=typeof input==='string'?input:(input&&input.url?input.url:'');"
        "var pu=new URL(u,location.origin);"
        "if(pu.origin===location.origin&&pu.pathname==='/api/reveal-file'){"
        "var bObj={};try{if(init&&typeof init.body==='string')bObj=JSON.parse(init.body||'{}');}catch(_){}"
        "if(!bObj.root)bObj.root=ROOT;if(!bObj.page_dir)bObj.page_dir=REL_DIR;"
        "return origFetch.call(this,'/preview-file/__reveal__',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(bObj)});"
        "}}catch(_){}"
        "return origFetch.call(this,input,init);};}"
        "function findAssetTarget(el){"
        "if(!el||!el.closest)return null;"
        "var ex=el.closest('[data-reveal-path]');if(ex&&ex.getAttribute('data-reveal-path'))return ex.getAttribute('data-reveal-path');"
        "var media=el.closest('img,video,source');if(media){var ms=media.getAttribute('src')||media.currentSrc||'';if(ms&&!ms.startsWith('data:'))return normRel(ms);}"
        "var card=el.closest('.card,article,figure');if(card){"
        "var ds=card.querySelector('[data-src]');if(ds&&ds.getAttribute('data-src'))return normRel(ds.getAttribute('data-src'));"
        "var im=card.querySelector('img,video');if(im){var isrc=im.getAttribute('src')||im.currentSrc||'';if(isrc&&!isrc.startsWith('data:'))return normRel(isrc);}"
        "var mf=card.querySelector('.meta-file,.card-file');if(mf&&mf.textContent)return mf.textContent.trim();}"
        "return null;}"
        "var menu=null;"
        "function closeMenu(){if(menu){menu.remove();menu=null;}}"
        "document.addEventListener('click',function(e){"
        "if(menu&&!menu.contains(e.target))closeMenu();"
        "if(e.altKey&&!e.metaKey&&!e.ctrlKey){var t=findAssetTarget(e.target);if(t){e.preventDefault();e.stopPropagation();revealReq(t,{openFolder:false});}}"
        "},true);"
        "document.addEventListener('contextmenu',function(e){"
        "var t=findAssetTarget(e.target);if(!t)return;closeMenu();e.preventDefault();"
        "menu=document.createElement('div');"
        "menu.style.cssText='position:fixed;z-index:2147483647;min-width:196px;padding:5px;border-radius:10px;background:rgba(32,32,34,0.96);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);border:1px solid rgba(255,255,255,0.14);box-shadow:0 14px 36px rgba(0,0,0,0.48);font:500 12.5px/1.35 -apple-system,BlinkMacSystemFont,Inter,sans-serif;color:#ebebeb;';"
        "function addItem(lbl,fn){var b=document.createElement('button');b.type='button';b.textContent=lbl;"
        "b.style.cssText='display:flex;width:100%;text-align:left;padding:7px 10px;border:0;border-radius:6px;background:transparent;color:inherit;font:inherit;cursor:pointer;';"
        "b.onmouseenter=function(){b.style.background='rgba(255,255,255,0.11)';};b.onmouseleave=function(){b.style.background='transparent';};"
        "b.onclick=function(ev){ev.preventDefault();ev.stopPropagation();closeMenu();fn();};menu.appendChild(b);}"
        "addItem('Reveal in Finder',function(){revealReq(t,{openFolder:false});});"
        "addItem('Open Containing Folder',function(){revealReq(t,{openFolder:true});});"
        "addItem('Copy Finder Path',function(){revealReq(t,{openFolder:false}).then(function(r){return r.json();}).then(function(d){if(d&&d.path&&navigator.clipboard)navigator.clipboard.writeText(d.path);});});"
        "document.body.appendChild(menu);"
        "var r=menu.getBoundingClientRect();"
        "menu.style.left=Math.max(8,Math.min(e.clientX,window.innerWidth-r.width-8))+'px';"
        "menu.style.top=Math.max(8,Math.min(e.clientY,window.innerHeight-r.height-8))+'px';"
        "});"
        "})();</script>"
    )


def _repo_search_dirs(store: BoardStore) -> list[Path]:
    dirs: list[Path] = []
    seen: set[Path] = set()
    home = Path.home().resolve()
    candidates: list[Path] = [home / "repos", home / "Documents" / "repos"]
    for b in store.list_boards():
        ws = str(b.get("workspace_root") or "").strip()
        if ws:
            try:
                parent = Path(ws).expanduser().resolve().parent
                if parent != home and parent != parent.parent and parent.is_dir():
                    candidates.append(parent)
            except OSError:
                pass
    for d in candidates:
        try:
            rp = d.resolve()
            if rp.is_dir() and rp not in seen:
                seen.add(rp)
                dirs.append(rp)
        except OSError:
            continue
    return dirs


def _collect_all_workspaces(store: BoardStore, live_cache: dict[str, Any]) -> list[str]:
    roots: list[str] = []
    seen: set[str] = set()
    for b in store.list_boards():
        ws = str(b.get("workspace_root") or "").strip()
        if ws and ws not in seen and Path(ws).is_dir():
            seen.add(ws)
            roots.append(ws)
    for key in ("board", "activity"):
        obj = live_cache.get(key)
        if isinstance(obj, dict):
            ws = str(obj.get("workspace_root") or obj.get("repo_root") or "").strip()
            if ws and ws not in seen and Path(ws).is_dir():
                seen.add(ws)
                roots.append(ws)
    ub = live_cache.get("universe")
    if isinstance(ub, dict):
        for r in ub.get("allowed_roots") or []:
            ws = str(r or "").strip()
            # Exclude internal Antigravity brain artifact dirs; include real user workspaces (e.g. ~/Documents/Troys Philosophy)
            if ws and ws not in seen and "/.gemini/" not in ws and Path(ws).is_dir():
                seen.add(ws)
                roots.append(ws)
    for ws, _mt in discover_recent_repos(search_dirs=_repo_search_dirs(store), limit=6):
        if ws and ws not in seen and Path(ws).is_dir():
            seen.add(ws)
            roots.append(ws)
    return roots


def _resolve_active_workspace(store: BoardStore, live_cache: dict[str, Any]) -> str:
    """Determine the primary startup workspace root for the live Startup MDs board."""
    lb = live_cache.get("board")
    if isinstance(lb, dict) and lb.get("workspace_root"):
        ws = str(lb["workspace_root"])
        if Path(ws).is_dir():
            return ws
    act = live_cache.get("activity")
    if isinstance(act, dict) and act.get("repo_root"):
        ws = str(act["repo_root"])
        if Path(ws).is_dir():
            return ws
    for b in store.list_boards():
        ws = str(b.get("workspace_root") or "").strip()
        if ws and Path(ws).is_dir():
            return ws
    return ""


def _collect_all_allowed_roots(store: BoardStore, live_cache: dict[str, Any]) -> set[str]:
    allowed = {str(Path(r).expanduser().resolve()) for r in _collect_all_workspaces(store, live_cache)}
    ub = live_cache.get("universe")
    if isinstance(ub, dict):
        for r in ub.get("allowed_roots") or []:
            try:
                allowed.add(str(Path(str(r)).expanduser().resolve()))
            except Exception:
                pass
    # Also include active chat artifact folders when live context is enabled (5s TTL cache avoids full transcript re-scans per asset request)
    if live_cache.get("_enable_live_context", True):
        now_m = time.monotonic()
        cached_brain = live_cache.get("_brain_conv_roots")
        if isinstance(cached_brain, tuple) and len(cached_brain) == 2 and (now_m - float(cached_brain[0])) < 5.0:
            allowed.update(cached_brain[1])
        else:
            brain_dirs: set[str] = set()
            for sess in discover_recent_chats(limit=12):
                if sess.source == "antigravity":
                    cdir = sess.path.parent.parent.parent
                    if cdir.is_dir():
                        brain_dirs.add(str(cdir.resolve()))
            live_cache["_brain_conv_roots"] = (now_m, brain_dirs)
            allowed.update(brain_dirs)
    return allowed


_MEDIA_CACHE_LOCK = threading.Lock()
_ARTIFACT_MTIME_CACHE: dict[str, tuple[int, dict[tuple[str, str], tuple[float, str, str, str, str]]]] = {}
_VISUAL_MTIME_CACHE: dict[str, tuple[int, float, float, tuple[float, str, str, str, str, bool, bool] | None]] = {}


def _resolve_agy_brain_conv_dir(conv_key: str) -> Path | None:
    """Safely resolve a direct Antigravity conversation folder under ~/.gemini/antigravity/brain/<conv_id>."""
    key = str(conv_key or "").strip()
    if not key or "/" in key or "\\" in key or key in (".", ".."):
        return None
    try:
        cand = (_AGY_BRAIN_ROOT / key).resolve()
        if cand.is_dir() and cand.is_relative_to(_AGY_BRAIN_ROOT) and cand != _AGY_BRAIN_ROOT:
            return cand
    except OSError:
        return None
    return None


def _inject_embed_widget_chrome(
    html_txt: str,
    *,
    is_embed: bool,
    theme_hint: str,
    owner_root: Path,
    allowed_roots: list[str] | None = None,
    prefer_preview_file: bool = False,
) -> str:
    """Make Antigravity <agent-embed> HTML widgets & standalone repo HTML previews look crisp inside SpareMonitor.

    - Rewrites local file:// image/video srcs inside HTML artifacts to /preview-file/<root>/<rel> (when on the
      isolated preview origin) or /api/media?path=... so local media never breaks.
    - Defines standard Antigravity/shadcn CSS variables (--background, --foreground, --card, --card-border,
      --primary, --primary-foreground, --muted-foreground, etc.) ONLY for Antigravity brain/shadcn widgets —
      never stomping CSS variables or body background of standalone repo pages like site/index.html or preview.html.
    - Adds auto-height postMessage for inline embeds (?embed=1).
    """
    owner_res: Path | None = None
    try:
        owner_res = owner_root.resolve()
    except Exception:
        owner_res = None

    def _preview_file_url_for_local_media(cleaned: str) -> str:
        if not prefer_preview_file:
            return ""
        try:
            res = Path(cleaned).expanduser().resolve()
        except Exception:
            return ""
        if owner_res is not None and res.is_relative_to(owner_res):
            rel = res.relative_to(owner_res).as_posix()
            return f"/preview-file/{quote(owner_res.name, safe='')}/{quote(rel, safe='/')}"
        try:
            if res.is_relative_to(_AGY_BRAIN_ROOT):
                parts = res.relative_to(_AGY_BRAIN_ROOT).parts
                if len(parts) >= 2:
                    conv_id = parts[0]
                    rel = "/".join(parts[1:])
                    return f"/preview-file/{quote(conv_id, safe='')}/{quote(rel, safe='/')}"
        except Exception:
            pass
        for r in (allowed_roots or ()):
            try:
                rp = Path(r).resolve()
                if res.is_relative_to(rp):
                    rel = res.relative_to(rp).as_posix()
                    return f"/preview-file/{quote(rp.name, safe='')}/{quote(rel, safe='/')}"
            except Exception:
                continue
        return ""

    # Rewrite file:///... media srcs so local images inside HTML artifacts never break (including on isolated preview_port)
    def _rewrite_file_media(m: re.Match[str]) -> str:
        prefix_attr, raw_p, end_q = m.group(1), m.group(2), m.group(3)
        cleaned = unquote(raw_p).split("?", 1)[0].split("#", 1)[0]
        ext = os.path.splitext(cleaned)[1].lower()
        if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".mp4", ".mov", ".webm", ".m4v"):
            pf_url = _preview_file_url_for_local_media(cleaned)
            if pf_url:
                return f"{prefix_attr}{pf_url}{end_q}"
            return f"{prefix_attr}/api/media?path={quote(cleaned, safe='')}{end_q}"
        return m.group(0)

    html_txt = re.sub(
        r"""((?:src|poster)\s*=\s*["'])file://([^"']+)(["'])""",
        _rewrite_file_media,
        html_txt,
        flags=re.I,
    )

    is_brain_widget = False
    try:
        is_brain_widget = bool(owner_res is not None and owner_res.is_relative_to(_AGY_BRAIN_ROOT))
    except Exception:
        is_brain_widget = False
    uses_agy_vars = bool(
        is_brain_widget
        or "--card-border" in html_txt
        or "--muted-foreground" in html_txt
        or "gstatic.com/antigravity/web/dev/tailwindcss" in html_txt
    )
    if not uses_agy_vars and not is_embed:
        return html_txt

    height_bridge_js = (
        'function postH(){try{var b=document.body,d=document.documentElement;'
        'var h=Math.max(b?b.scrollHeight:0,d?d.scrollHeight:0);'
        'if(h>40)window.parent.postMessage({type:"sm-embed-height",height:Math.ceil(h),path:location.pathname},"*");'
        '}catch(_){}}'
        'window.addEventListener("load",function(){postH();setTimeout(postH,180);setTimeout(postH,650);});'
        'document.addEventListener("click",function(){setTimeout(postH,80);setTimeout(postH,280);});'
        'if(typeof ResizeObserver!=="undefined"){window.addEventListener("DOMContentLoaded",function(){'
        'try{new ResizeObserver(postH).observe(document.body||document.documentElement);}catch(_){}});}'
        if is_embed
        else ""
    )

    if not uses_agy_vars:
        # Standalone repo HTML page (e.g. site/index.html, design-lab/*/preview.html):
        # never override its CSS variables or body background — only add auto-height bridge.
        inject_block = f'<script data-sm-embed-bridge="1">(function(){{{height_bridge_js}}})();</script>'
        if re.search(r"</head>", html_txt, flags=re.I):
            return re.sub(r"</head>", lambda _: inject_block + "</head>", html_txt, count=1, flags=re.I)
        if re.search(r"<head\b[^>]*>", html_txt, flags=re.I):
            return re.sub(r"(<head\b[^>]*>)", lambda mm: mm.group(1) + inject_block, html_txt, count=1, flags=re.I)
        return inject_block + html_txt

    t_norm = "light" if str(theme_hint or "").lower() == "light" else ("dark" if str(theme_hint or "").lower() == "dark" else "")
    body_pad_css = (
        "body { background: var(--background) !important; color: var(--foreground); padding: 12px 14px !important; margin: 0 !important; overflow-x: hidden; }"
        if is_embed
        else "body { background: var(--background) !important; color: var(--foreground); padding: 20px 24px !important; max-width: 980px; margin: 0 auto !important; }"
    )
    embed_style = (
        '<style data-sm-embed-theme="1">\n'
        ":root {\n"
        "  color-scheme: light dark;\n"
        "  --background: #fafaf9; --foreground: #141518;\n"
        "  --card: #ffffff; --card-foreground: #141518;\n"
        "  --card-border: rgba(20, 21, 24, 0.12); --border: rgba(20, 21, 24, 0.12);\n"
        "  --muted: #f2f2ef; --muted-foreground: #5c606a;\n"
        "  --primary: #141518; --primary-foreground: #ffffff;\n"
        "  --secondary: #efefe9; --secondary-foreground: #141518;\n"
        "  --accent: #efefe9; --accent-foreground: #141518;\n"
        "  --destructive: #c92a2a; --destructive-foreground: #ffffff;\n"
        "  --ring: rgba(20, 21, 24, 0.25);\n"
        "}\n"
        "@media (prefers-color-scheme: dark) {\n"
        "  :root:not([data-sm-theme=\"light\"]) {\n"
        "    --background: #191919; --foreground: #ebebeb;\n"
        "    --card: #202020; --card-foreground: #ebebeb;\n"
        "    --card-border: rgba(255, 255, 255, 0.12); --border: rgba(255, 255, 255, 0.12);\n"
        "    --muted: #262626; --muted-foreground: #9ca3af;\n"
        "    --primary: #ebebeb; --primary-foreground: #141518;\n"
        "    --secondary: #262626; --secondary-foreground: #ebebeb;\n"
        "    --accent: #2c2c2c; --accent-foreground: #ebebeb;\n"
        "    --destructive: #e03131; --destructive-foreground: #ffffff;\n"
        "    --ring: rgba(255, 255, 255, 0.22);\n"
        "  }\n"
        "}\n"
        ':root[data-sm-theme="dark"] {\n'
        "  color-scheme: dark;\n"
        "  --background: #191919; --foreground: #ebebeb;\n"
        "  --card: #202020; --card-foreground: #ebebeb;\n"
        "  --card-border: rgba(255, 255, 255, 0.12); --border: rgba(255, 255, 255, 0.12);\n"
        "  --muted: #262626; --muted-foreground: #9ca3af;\n"
        "  --primary: #ebebeb; --primary-foreground: #141518;\n"
        "  --secondary: #262626; --secondary-foreground: #ebebeb;\n"
        "  --accent: #2c2c2c; --accent-foreground: #ebebeb;\n"
        "  --destructive: #e03131; --destructive-foreground: #ffffff;\n"
        "  --ring: rgba(255, 255, 255, 0.22);\n"
        "}\n"
        ':root[data-sm-theme="light"] { color-scheme: light; }\n'
        "html { background: var(--background); color: var(--foreground); }\n"
        f"{body_pad_css}\n"
        "</style>"
    )
    theme_boot = (
        f'<script data-sm-embed-bridge="1">(function(){{'
        f'var t={json.dumps(t_norm)};'
        f'if(t)document.documentElement.setAttribute("data-sm-theme",t);'
        f'window.addEventListener("message",function(e){{'
        f'if(e&&e.data&&e.data.type==="sm-theme"&&(e.data.theme==="dark"||e.data.theme==="light")){{'
        f'document.documentElement.setAttribute("data-sm-theme",e.data.theme);}}'
        f'}});'
        + height_bridge_js
        + "})();</script>"
    )
    inject_block = embed_style + theme_boot
    if re.search(r"</head>", html_txt, flags=re.I):
        return re.sub(r"</head>", lambda _: inject_block + "</head>", html_txt, count=1, flags=re.I)
    if re.search(r"<head\b[^>]*>", html_txt, flags=re.I):
        return re.sub(r"(<head\b[^>]*>)", lambda mm: mm.group(1) + inject_block, html_txt, count=1, flags=re.I)
    return inject_block + html_txt


def _conv_dir_for_session(sess: Any) -> Path | None:
    try:
        if getattr(sess, "source", "") == "antigravity":
            return sess.path.parent.parent.parent
    except Exception:
        return None
    return None


def _artifact_mtimes_snapshot(sessions: list[Any] | None = None) -> dict[tuple[str, str], tuple[float, str, str, str, str]]:
    """Map (conv_dir, filename) -> (mtime, bubble_id, title, latest_sec_id, latest_sec_title) for active user-facing chat artifacts.
    Fast-gated by per-conversation directory st_mtime_ns so idle watcher ticks do zero file reads."""
    out: dict[tuple[str, str], tuple[float, str, str, str, str]] = {}
    sess_list = sessions if sessions is not None else discover_recent_chats(limit=6)
    for sess in sess_list:
        cdir = _conv_dir_for_session(sess)
        if cdir is not None:
            cdir_key = str(cdir)
            try:
                dir_ns = os.stat(cdir_key).st_mtime_ns
            except OSError:
                continue
            with _MEDIA_CACHE_LOCK:
                cached = _ARTIFACT_MTIME_CACHE.get(cdir_key)
            if cached is not None and cached[0] == dir_ns:
                out.update(cached[1])
                continue
            sess_entries: dict[tuple[str, str], tuple[float, str, str, str, str]] = {}
            for art in discover_chat_artifacts(sess, max_items=2):
                aid = f"art-{sess.session_id[:6]}-{re.sub(r'[^a-z0-9]+', '-', art.path.stem.lower()).strip('-')[:34]}"
                sess_entries[(art.doc_root_str, art.doc_rel_path)] = (
                    art.mtime,
                    aid,
                    art.full_title or art.title,
                    art.latest_section_id,
                    art.latest_section_title,
                )
            with _MEDIA_CACHE_LOCK:
                _ARTIFACT_MTIME_CACHE[cdir_key] = (dir_ns, sess_entries)
                if len(_ARTIFACT_MTIME_CACHE) > 128:
                    _ARTIFACT_MTIME_CACHE.pop(next(iter(_ARTIFACT_MTIME_CACHE)))
            out.update(sess_entries)
            continue
        for art in discover_chat_artifacts(sess, max_items=2):
            aid = f"art-{sess.session_id[:6]}-{re.sub(r'[^a-z0-9]+', '-', art.path.stem.lower()).strip('-')[:34]}"
            out[(art.doc_root_str, art.doc_rel_path)] = (
                art.mtime,
                aid,
                art.full_title or art.title,
                art.latest_section_id,
                art.latest_section_title,
            )
    return out


def _chat_turn_signatures(sessions: list[Any]) -> dict[str, tuple[int, int, float]]:
    """Map session_id -> (latest_completed_turn, reply_len, mtime) for completed-turn spotlight detection."""
    out: dict[str, tuple[int, int, float]] = {}
    for s in sessions:
        completed = [ex for ex in (s.exchanges or []) if len((ex.raw_reply or ex.outcome).strip()) >= 60]
        if completed:
            last_c = completed[-1]
            out[s.session_id] = (last_c.turn, len((last_c.raw_reply or last_c.outcome).strip()), s.mtime)
    return out


def _chat_user_turn_counts(sessions: list[Any]) -> dict[str, tuple[int, float]]:
    """Map session_id -> (user_message_count, mtime) so typing in ANY active chat immediately spotlights it."""
    return {s.session_id: (len(s.user_messages or []), float(s.mtime or 0.0)) for s in sessions}


def _chat_working_session_ids(sessions: list[Any], now_ts: float | None = None) -> set[str]:
    """Return session_ids currently waiting for the agent to finish responding."""
    now = time.time() if now_ts is None else now_ts
    out: set[str] = set()
    for s in sessions:
        if _is_session_working(s, now_ts=now):
            out.add(s.session_id)
    return out


_WALKTHROUGH_IN_CHAT_LOCK = threading.Lock()
_WALKTHROUGH_IN_CHAT_SIDS: dict[str, dict[str, Any]] = {}


def _mark_walkthrough_in_chat(session_id: str, *, baseline_turns: int = 0, ttl_sec: float = 240.0) -> None:
    sid = (session_id or "").strip()
    if not sid:
        return
    with _WALKTHROUGH_IN_CHAT_LOCK:
        _WALKTHROUGH_IN_CHAT_SIDS[sid] = {
            "until": time.time() + ttl_sec,
            "baseline_turns": max(0, int(baseline_turns or 0)),
        }


def _is_walkthrough_pane_suppressed(
    session_id: str,
    matched_session: Any = None,
    turn_num: int = 0,
    now_ts: float | None = None,
) -> bool:
    """Return True when this turn is an in-chat flowchart walkthrough that must NEVER pop SpareMonitor's pane."""
    now = now_ts if now_ts is not None else time.time()
    sid = (session_id or "").strip()
    if matched_session is not None:
        user_msgs = getattr(matched_session, "user_messages", None) or []
        latest_ask = str(user_msgs[-1] if user_msgs else "").strip()
        if latest_ask and is_in_chat_walkthrough_prompt(latest_ask):
            return True
    if not sid:
        return False
    with _WALKTHROUGH_IN_CHAT_LOCK:
        rec = _WALKTHROUGH_IN_CHAT_SIDS.get(sid)
        if not rec:
            return False
        if now >= float(rec.get("until") or 0.0):
            _WALKTHROUGH_IN_CHAT_SIDS.pop(sid, None)
            return False
        base_t = int(rec.get("baseline_turns") or 0)
        if base_t > 0 and turn_num > base_t + 1:
            _WALKTHROUGH_IN_CHAT_SIDS.pop(sid, None)
            return False
        return True


def _chat_spotlight_summary_flags(
    matched_b: dict[str, Any] | None,
    *,
    needs_user_input: bool = False,
    is_working: bool = False,
) -> tuple[bool, bool]:
    """Return (summary_loading, summary_ready) for a chat_spotlight SSE payload."""
    cd = (matched_b or {}).get("chat_digest") or {}
    lt = cd.get("latest_turn") or {}
    turn_stopped = bool(cd.get("turn_stopped"))
    lt_ready = bool(lt.get("ready"))
    summary_loading = bool(
        (not needs_user_input)
        and (not is_working)
        and (not turn_stopped)
        and (not lt_ready)
        and lt.get("synthesizing")
    )
    summary_ready = bool(
        (not needs_user_input)
        and (not is_working)
        and (not turn_stopped)
        and lt_ready
    )
    return summary_loading, summary_ready


def _pick_chat_spotlight_update(
    cur_turn_sigs: dict[str, tuple[int, int, float]],
    last_turn_sigs: dict[str, tuple[int, int, float]],
    cur_user_counts: dict[str, tuple[int, float]],
    last_user_counts: dict[str, tuple[int, float]],
    cur_working_sids: set[str],
    last_working_sids: set[str],
) -> dict[str, Any] | None:
    """Choose the highest-value chat spotlight trigger: ready completed replies always beat working prompts."""
    sizeable_updates = [
        (sid, tup) for sid, tup in cur_turn_sigs.items()
        if last_turn_sigs.get(sid, (0, 0, 0.0))[:2] != tup[:2]
    ]
    user_prompt_updates = [
        (sid, tup) for sid, tup in cur_user_counts.items()
        if tup[0] > last_user_counts.get(sid, (0, 0.0))[0]
    ]
    started_working_sids = cur_working_sids - last_working_sids
    finished_working_sids = {
        sid for sid in (last_working_sids - cur_working_sids)
        if sid in cur_turn_sigs
    }

    ready_candidates: list[tuple[str, int, float, bool]] = []
    seen_ready: set[str] = set()
    for sid in finished_working_sids:
        turn_num, _rlen, mt = cur_turn_sigs[sid]
        user_cnt = cur_user_counts.get(sid, (0, 0.0))[0]
        if user_cnt > 0 and turn_num < user_cnt:
            continue
        ready_candidates.append((sid, turn_num, mt, True))
        seen_ready.add(sid)
    for sid, (turn_num, _rlen, mt) in sizeable_updates:
        if sid not in cur_working_sids and sid not in seen_ready:
            user_cnt = cur_user_counts.get(sid, (0, 0.0))[0]
            if user_cnt > 0 and turn_num < user_cnt:
                continue
            ready_candidates.append((sid, turn_num, mt, False))
            seen_ready.add(sid)

    if ready_candidates:
        top_sid, turn_num, mt, did_finish = max(ready_candidates, key=lambda x: x[2])
        return {
            "session_id": top_sid,
            "turn": turn_num,
            "mtime": mt,
            "is_user_prompt": False,
            "is_working": False,
            "finished_working": did_finish,
        }
    if user_prompt_updates:
        top_sid, (turn_num, mt) = max(user_prompt_updates, key=lambda x: x[1][1])
        return {
            "session_id": top_sid,
            "turn": turn_num,
            "mtime": mt,
            "is_user_prompt": True,
            "is_working": top_sid in cur_working_sids,
            "finished_working": False,
        }
    if started_working_sids:
        # User replied in the external client (DB flipped RUNNING / newer user_input before transcript flushed)
        started_list = [
            (sid, cur_user_counts.get(sid, (0, 0.0)))
            for sid in started_working_sids
            if sid in cur_user_counts
        ]
        if started_list:
            top_sid, (turn_num, mt) = max(started_list, key=lambda x: x[1][1])
            return {
                "session_id": top_sid,
                "turn": turn_num,
                "mtime": mt,
                "is_user_prompt": True,
                "is_working": True,
                "finished_working": False,
            }
    if sizeable_updates:
        top_sid, (turn_num, _rlen, mt) = max(sizeable_updates, key=lambda x: x[1][2])
        return {
            "session_id": top_sid,
            "turn": turn_num,
            "mtime": mt,
            "is_user_prompt": False,
            "is_working": top_sid in cur_working_sids,
            "finished_working": False,
        }
    return None


def _visual_mtimes_snapshot(sessions: list[Any]) -> dict[str, tuple[float, str, str, str, str, bool, bool]]:
    """Map session_id -> (mtime, path, label, kind, preview_url, from_user, is_embed) for photo, HTML-widget & launch-site auto-spotlight.
    Fast-gated by conversation dir st_mtime_ns + session mtime, with a short 4.5s TTL for active/recent sessions so
    background renders outside conv_dir (e.g. build/out/*.mp4) are detected immediately without waiting for transcript edits."""
    out: dict[str, tuple[float, str, str, str, str, bool, bool]] = {}
    now_mono = time.monotonic()
    now_ts = time.time()
    for s in sessions:
        cdir = _conv_dir_for_session(s)
        dir_ns = 0
        if cdir is not None:
            try:
                dir_ns = os.stat(str(cdir)).st_mtime_ns
            except OSError:
                dir_ns = 0
        s_mt = round(float(getattr(s, "mtime", 0.0) or 0.0), 2)
        is_recent_or_active = bool(getattr(s, "engine_running", False)) or ((now_ts - s_mt) < 1800.0)
        with _MEDIA_CACHE_LOCK:
            cached = _VISUAL_MTIME_CACHE.get(s.session_id)
        if cached is not None and cached[0] == dir_ns and cached[1] == s_mt:
            if (not is_recent_or_active) or ((now_mono - cached[2]) < 4.5):
                if cached[3] is not None:
                    out[s.session_id] = cached[3]
                continue
        vis = discover_chat_visuals(s, max_items=1)
        val: tuple[float, str, str, str, str, bool, bool] | None = None
        if vis:
            top = vis[0]
            val = (
                float(top["mtime"]),
                str(top["path"]),
                str(top["label"]),
                str(top.get("kind") or "image"),
                str(top.get("preview_url") or ""),
                bool(top.get("from_user")),
                bool(top.get("is_embed", True)),
            )
            out[s.session_id] = val
        with _MEDIA_CACHE_LOCK:
            _VISUAL_MTIME_CACHE[s.session_id] = (dir_ns, s_mt, now_mono, val)
            if len(_VISUAL_MTIME_CACHE) > 128:
                _VISUAL_MTIME_CACHE.pop(next(iter(_VISUAL_MTIME_CACHE)))
    return out


class _KqueueDirWatcher:
    """Zero-polling macOS kqueue(2) EVFILT_VNODE directory watcher using O_EVTONLY FDs.
    Watches both top-level workspace roots and key subfolders (docs/, brand/, site/, etc.)
    and maps subfolder changes back to their owning workspace root so native Finder moves,
    renames, additions, and deletions wake SpareMonitor in <200ms."""

    def __init__(self, max_dirs: int = 256) -> None:
        self._max_dirs = max_dirs
        self._kq: Any = None
        self._path_to_fd: dict[str, int] = {}
        self._fd_to_path: dict[int, str] = {}
        self._path_to_owner: dict[str, str] = {}
        self.available = False
        if hasattr(select, "kqueue") and hasattr(select, "kevent") and hasattr(os, "O_EVTONLY"):
            try:
                self._kq = select.kqueue()
                self.available = True
            except OSError:
                self._kq = None

    def sync_dirs(self, paths: list[str], *, expand_workspaces: list[str] | None = None) -> None:
        if not self.available or self._kq is None:
            return
        wanted: list[str] = []
        seen: set[str] = set()
        owner_map: dict[str, str] = {}

        def _add_dir(p_str: str, owner: str = "") -> bool:
            if not p_str or p_str in seen:
                return len(wanted) < self._max_dirs
            if os.path.isdir(p_str):
                seen.add(p_str)
                wanted.append(p_str)
                if owner:
                    owner_map[p_str] = owner
            return len(wanted) < self._max_dirs

        for raw in paths:
            if not _add_dir(str(raw or "").strip()):
                break

        if expand_workspaces and len(wanted) < self._max_dirs:
            for ws_raw in expand_workspaces:
                ws = str(ws_raw or "").strip()
                if not ws or not os.path.isdir(ws):
                    continue
                _add_dir(ws, ws)
                # Watch key subfolders up to depth 2 (+ docs/superpowers/reports) so Finder edits inside subfolders fire kqueue immediately
                def _scan_sub(cur_p: str, depth: int) -> None:
                    if len(wanted) >= self._max_dirs:
                        return
                    try:
                        with os.scandir(cur_p) as it:
                            for entry in it:
                                if len(wanted) >= self._max_dirs:
                                    return
                                name = entry.name
                                if name.startswith(".") and name not in (".claude", ".agents", ".github"):
                                    continue
                                if name in _PREVIEW_SKIP_DIRS:
                                    continue
                                try:
                                    if entry.is_dir(follow_symlinks=False):
                                        _add_dir(entry.path, ws)
                                        max_d = 3 if name in ("docs", "superpowers", "brand", "site", "landing", "web") else 2
                                        if depth + 1 < max_d:
                                            _scan_sub(entry.path, depth + 1)
                                except OSError:
                                    continue
                    except OSError:
                        return

                _scan_sub(ws, 0)

        self._path_to_owner = owner_map
        wanted_set = set(wanted)
        # Close removed dirs
        for old_p in list(self._path_to_fd.keys()):
            if old_p not in wanted_set:
                fd = self._path_to_fd.pop(old_p, None)
                if fd is not None:
                    self._fd_to_path.pop(fd, None)
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        # Register newly watched dirs
        fflags = (
            getattr(select, "KQ_NOTE_WRITE", 0)
            | getattr(select, "KQ_NOTE_EXTEND", 0)
            | getattr(select, "KQ_NOTE_RENAME", 0)
            | getattr(select, "KQ_NOTE_ATTRIB", 0)
            | getattr(select, "KQ_NOTE_LINK", 0)
            | getattr(select, "KQ_NOTE_DELETE", 0)
        )
        flags = select.KQ_EV_ADD | select.KQ_EV_CLEAR
        new_events: list[Any] = []
        for p in wanted:
            if p in self._path_to_fd:
                continue
            try:
                fd = os.open(p, os.O_EVTONLY)
            except OSError:
                continue
            self._path_to_fd[p] = fd
            self._fd_to_path[fd] = p
            new_events.append(select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=flags, fflags=fflags))
        if new_events:
            try:
                self._kq.control(new_events, 0, 0)
            except OSError:
                pass

    def poll_changed(self, timeout: float = 0.0) -> set[str]:
        if not self.available or self._kq is None or not self._fd_to_path:
            return set()
        try:
            events = self._kq.control(None, 64, timeout)
        except OSError:
            return set()
        changed: set[str] = set()
        for ev in events:
            p = self._fd_to_path.get(int(ev.ident))
            if p:
                changed.add(p)
                owner = self._path_to_owner.get(p)
                if owner:
                    changed.add(owner)
        return changed

    def close(self) -> None:
        for fd in list(self._fd_to_path.keys()):
            try:
                os.close(fd)
            except OSError:
                pass
        self._fd_to_path.clear()
        self._path_to_fd.clear()
        if self._kq is not None:
            try:
                self._kq.close()
            except OSError:
                pass
            self._kq = None


def _broadcast_board_or_patch(hub: EventHub, prev_board: dict[str, Any] | None, next_board: dict[str, Any]) -> None:
    """Emit a tiny `board_patch` SSE delta (~350 B) when board topology & links are identical
    and only <=6 bubbles changed metadata; fall back to full `board` on any structural change."""
    if not isinstance(next_board, dict):
        return
    if not isinstance(prev_board, dict) or prev_board.get("id") != next_board.get("id"):
        hub.broadcast("board", next_board)
        return
    prev_bubbles = prev_board.get("bubbles")
    next_bubbles = next_board.get("bubbles")
    if (
        not isinstance(prev_bubbles, list)
        or not isinstance(next_bubbles, list)
        or len(prev_bubbles) != len(next_bubbles)
        or len(next_bubbles) <= 6
    ):
        hub.broadcast("board", next_board)
        return
    if prev_board.get("links") != next_board.get("links"):
        hub.broadcast("board", next_board)
        return
    changed: list[dict[str, Any]] = []
    for pb, nb in zip(prev_bubbles, next_bubbles):
        if not isinstance(pb, dict) or not isinstance(nb, dict) or pb.get("id") != nb.get("id"):
            hub.broadcast("board", next_board)
            return
        if pb != nb:
            changed.append(nb)
            if len(changed) > 6:
                hub.broadcast("board", next_board)
                return
    if not changed:
        return
    hub.broadcast(
        "board_patch",
        {
            "board_id": next_board.get("id"),
            "bubbles": changed,
            "updated_at": next_board.get("updated_at") or now_iso(),
        },
    )


def _startup_docs_signature(workspace_root: str) -> dict[str, float]:
    if not workspace_root:
        return {}
    root = Path(workspace_root)
    if not root.is_dir():
        return {}
    return {d.rel_path: d.mtime for d in scan_startup_docs(root, max_docs=14)}


_PREVIEW_SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".next",
    ".nuxt",
    "upstream",
    "refrences",
    "references",
    ".worktrees",
    "boards",
    "corpus",
    "tests",
    "benchmarks",
}
_PREVIEW_WATCH_EXTS = (
    ".html", ".htm", ".css", ".js", ".mjs", ".jsx", ".ts", ".tsx",
    ".vue", ".svelte", ".jpg", ".jpeg", ".png", ".webp", ".svg",
)


def _preview_repo_mtime(repo_root: str) -> float:
    """Fast C-level os.scandir max-mtime probe of previewable web/UI files (skips stat() on non-UI files & corpus trees)."""
    if not repo_root or not os.path.isdir(repo_root):
        return 0.0
    latest = 0.0

    def _scan(dir_str: str, depth: int) -> None:
        nonlocal latest
        try:
            with os.scandir(dir_str) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith(".") or name in _PREVIEW_SKIP_DIRS:
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth < 3:
                                _scan(entry.path, depth + 1)
                        elif name.lower().endswith(_PREVIEW_WATCH_EXTS):
                            mt = entry.stat(follow_symlinks=False).st_mtime
                            if mt > latest:
                                latest = mt
                    except OSError:
                        continue
        except OSError:
            return

    _scan(repo_root, 0)
    return latest


def benchmark_watcher_idle_tick(store: BoardStore, active_ws: list[str]) -> None:
    """Exact steady-state work performed by _start_watcher on an idle 1.5s tick."""
    store.snapshot_mtimes()
    recent_sessions = discover_recent_chats(limit=6)
    discover_live_previews(recent_sessions)
    _artifact_mtimes_snapshot(recent_sessions)
    for ws in active_ws:
        _startup_docs_signature(ws)


def _web_assets_signature(web_root: Path) -> dict[str, float]:
    out: dict[str, float] = {}
    for name in ("index.html", "styles.css", "app.js"):
        p = web_root / name
        try:
            out[name] = p.stat().st_mtime
        except OSError:
            pass
    return out


def _thread_dismissed_timestamp(
    dismissed_map: dict[str, Any] | None,
    *,
    bubble_id: str = "",
    session_id: str = "",
) -> float:
    """Return the latest dismissal timestamp for a thread, or 0.0 if not dismissed."""
    if not isinstance(dismissed_map, dict) or not dismissed_map:
        return 0.0
    bid = str(bubble_id or "").strip()
    sid = str(session_id or "").strip()
    lookup_keys: list[str] = []
    if bid and bid not in ("active-chat", "surrounding-hub", "waiting-chat"):
        lookup_keys.append(bid)
    if sid:
        lookup_keys.append(sid)
        canon_bid = f"chat-{sid[:10]}"
        if canon_bid not in lookup_keys:
            lookup_keys.append(canon_bid)
    best_ts = 0.0
    for key in lookup_keys:
        raw = dismissed_map.get(key)
        if raw is None:
            continue
        try:
            ts = float(raw)
        except (TypeError, ValueError):
            continue
        if ts > best_ts:
            best_ts = ts
    return best_ts


def is_thread_dismissed(
    dismissed_map: dict[str, Any] | None,
    *,
    bubble_id: str = "",
    session_id: str = "",
    mtime: float = 0.0,
) -> bool:
    """Return True if a chat thread was manually cleared and has no newer activity since."""
    best_ts = _thread_dismissed_timestamp(dismissed_map, bubble_id=bubble_id, session_id=session_id)
    if best_ts <= 0.0:
        return False
    # If the user sent a brand-new message after dismissing it, let it resurface cleanly!
    # 15s grace window prevents background IDE/transcript touches right after clicking "Done with chat" from resurrecting it.
    return float(mtime or 0.0) <= (best_ts + 15.0)


def filter_board_dismissed_threads(board: dict[str, Any], dismissed_map: dict[str, Any] | None) -> dict[str, Any]:
    """Return a copy of a board with dismissed chat bubbles and their dangling links removed."""
    if not isinstance(board, dict) or not isinstance(dismissed_map, dict) or not dismissed_map:
        return board
    bubbles = board.get("bubbles")
    if not isinstance(bubbles, list) or not bubbles:
        return board
    removed_ids: set[str] = set()
    kept_bubbles: list[dict[str, Any]] = []
    for b in bubbles:
        if not isinstance(b, dict):
            continue
        bid = str(b.get("id") or "")
        cat = str(b.get("category") or "")
        cd = b.get("chat_digest") if isinstance(b.get("chat_digest"), dict) else {}
        sid = str(cd.get("session_id") or "")
        mt = float(b.get("mtime") or cd.get("mtime") or 0.0)
        if (cat == "chat" or bid.startswith("chat-") or (bool(cd) and bool(sid))) and is_thread_dismissed(
            dismissed_map, bubble_id=bid, session_id=sid, mtime=mt
        ):
            if bid:
                removed_ids.add(bid)
            continue
        kept_bubbles.append(b)
    if not removed_ids:
        return board
    out = dict(board)
    out["bubbles"] = kept_bubbles
    links = board.get("links")
    if isinstance(links, list):
        out["links"] = [
            lk for lk in links
            if isinstance(lk, dict)
            and str(lk.get("source") or "") not in removed_ids
            and str(lk.get("target") or "") not in removed_ids
        ]
    return out


def filter_briefing_dismissed_threads(brief: dict[str, Any], dismissed_map: dict[str, Any] | None) -> dict[str, Any]:
    """Separate manually cleared threads out of unfinished/expired lists into `cleared_threads`,
    and drop expired/cleared entries older than PAST_THREAD_RETENTION_SECONDS (3 minutes)."""
    if not isinstance(brief, dict):
        return brief
    out = dict(brief)
    now_ts = time.time()
    ttl_sec = float(brief.get("active_ttl_seconds") or CHAT_ACTIVE_TTL_SECONDS)
    dm = dismissed_map if isinstance(dismissed_map, dict) else {}
    kept_active: list[dict[str, Any]] = []
    kept_expired: list[dict[str, Any]] = []
    cleared: list[dict[str, Any]] = []
    cleared_bids: set[str] = set()
    seen_cleared: set[str] = set()

    for t in (brief.get("unfinished_threads") or []):
        if not isinstance(t, dict):
            continue
        bid = str(t.get("bubble_id") or "")
        sid = str(t.get("session_id") or "")
        mt = float(t.get("mtime") or 0.0)
        if dm and is_thread_dismissed(dm, bubble_id=bid, session_id=sid, mtime=mt):
            key = bid or sid
            cleared_at = _thread_dismissed_timestamp(dm, bubble_id=bid, session_id=sid)
            if key and key not in seen_cleared and cleared_at > 0.0 and (now_ts - cleared_at) <= PAST_THREAD_RETENTION_SECONDS:
                seen_cleared.add(key)
                cleared.append({**t, "cleared": True, "cleared_at": cleared_at})
            if bid:
                cleared_bids.add(bid)
        else:
            kept_active.append(t)

    for t in (brief.get("expired_threads") or []):
        if not isinstance(t, dict):
            continue
        bid = str(t.get("bubble_id") or "")
        sid = str(t.get("session_id") or "")
        mt = float(t.get("mtime") or 0.0)
        if dm and is_thread_dismissed(dm, bubble_id=bid, session_id=sid, mtime=mt):
            key = bid or sid
            cleared_at = _thread_dismissed_timestamp(dm, bubble_id=bid, session_id=sid)
            if key and key not in seen_cleared and cleared_at > 0.0 and (now_ts - cleared_at) <= PAST_THREAD_RETENTION_SECONDS:
                seen_cleared.add(key)
                cleared.append({**t, "cleared": True, "cleared_at": cleared_at})
            if bid:
                cleared_bids.add(bid)
        elif mt > 0.0 and (now_ts - mt) <= (ttl_sec + PAST_THREAD_RETENTION_SECONDS):
            kept_expired.append(t)

    out["unfinished_threads"] = kept_active
    out["expired_threads"] = kept_expired
    out["cleared_threads"] = cleared
    if cleared_bids and isinstance(brief.get("open_decisions"), list):
        out["open_decisions"] = [
            d for d in brief["open_decisions"]
            if not (isinstance(d, dict) and str(d.get("bubble_id") or "") in cleared_bids)
        ]
    return out


def _start_watcher(
    store: BoardStore,
    hub: EventHub,
    stop_event: threading.Event,
    live_cache: dict[str, Any],
    web_root: Path,
    on_ai_ready: Any = None,
    *,
    prefs_store: PreferencesStore | None = None,
    enable_live_context: bool = True,
) -> threading.Thread:
    def loop() -> None:
        last_boards, last_docs = store.snapshot_mtimes()
        last_web = _web_assets_signature(web_root)
        last_chat_struct_sig: tuple[Any, ...] = ()
        last_chat_mtime_sig: tuple[Any, ...] = ()
        last_chat_rebuild_mono: float = 0.0
        last_briefing_broadcast_mono: float = 0.0
        init_sessions = discover_recent_chats(limit=12) if enable_live_context else []
        last_turn_sigs: dict[str, tuple[int, int, float]] = _chat_turn_signatures(init_sessions)
        last_user_counts: dict[str, tuple[int, float]] = _chat_user_turn_counts(init_sessions)
        last_working_sids: set[str] = _chat_working_session_ids(init_sessions)
        last_spotlight_working_sids: set[str] = set(last_working_sids)
        last_temp_sig: tuple[tuple[str, str], ...] = ()
        next_temp_check_at: float = time.monotonic() + 5.0
        last_working_touch_ts: float = max((float(s.transcript_mtime or s.mtime or 0.0) for s in init_sessions if s.session_id in last_working_sids), default=0.0)
        last_visual_sigs: dict[str, tuple[float, str, str, str, str, bool]] = _visual_mtimes_snapshot(init_sessions)
        init_previews = discover_live_previews(init_sessions) if enable_live_context else []
        last_preview_urls: dict[int, str] = {int(p["port"]): str(p["url"]) for p in init_previews}
        last_preview_mtimes: dict[int, float] = {
            int(p["port"]): _preview_repo_mtime(str(p.get("repo_root") or "")) for p in init_previews
        }
        init_ws_list = _collect_all_workspaces(store, live_cache) if enable_live_context else []
        last_ws_preview_mtimes: dict[str, float] = {
            ws: _preview_repo_mtime(ws) for ws in init_ws_list
        }
        last_artifacts = _artifact_mtimes_snapshot(init_sessions) if enable_live_context else {}
        last_startup_ws = _resolve_active_workspace(store, live_cache)
        last_startup_mtimes = _startup_docs_signature(last_startup_ws)
        last_all_ws_doc_sig: dict[str, dict[str, float]] = {
            ws: _startup_docs_signature(ws) for ws in init_ws_list
        }
        last_recent_repos_sig: tuple[str, ...] = (
            tuple(p for p, _ in discover_recent_repos(search_dirs=_repo_search_dirs(store), limit=6))
            if enable_live_context
            else ()
        )
        now_m_init = time.monotonic()
        next_kq_sync_at = now_m_init + 10.0
        next_web_check_at = now_m_init + 10.0
        next_media_sweep_at = now_m_init + 1.5
        next_preview_mtime_at = now_m_init + 3.0
        next_ws_preview_at = now_m_init + 6.0
        next_repos_check_at = now_m_init + 5.0
        next_docs_fallback_at = now_m_init + 5.0
        kq_watcher = _KqueueDirWatcher(max_dirs=256)
        web_root_str = str(web_root)
        boards_dir_str = str(store.boards_dir)
        repo_parent_strs = [str(p) for p in _repo_search_dirs(store)] if enable_live_context else []
        kq_watcher.sync_dirs(
            [web_root_str, boards_dir_str, *repo_parent_strs],
            expand_workspaces=init_ws_list,
        )
        next_finder_reconcile_at = now_m_init + 5.0

        try:
            while not stop_event.is_set():
                # 150ms turbo cadence ONLY when an actively working chat touched disk within the last 30s;
                # decay to 0.5s when a working session has been quiet >30s, and 0.85s when completely idle.
                now_pre = time.time()
                hot_working = bool(last_working_sids) and ((now_pre - last_working_touch_ts) < 30.0)
                sleep_sec = 0.15 if hot_working else (0.5 if last_working_sids else 0.85)
                stop_event.wait(sleep_sec)
                if stop_event.is_set():
                    break
                now_mono = time.monotonic()
                kq_changed = kq_watcher.poll_changed(0.0) if kq_watcher.available else set()
                if kq_changed and any(rp in kq_changed for rp in repo_parent_strs):
                    next_repos_check_at = 0.0
                if kq_watcher.available and now_mono >= next_kq_sync_at:
                    next_kq_sync_at = now_mono + 10.0
                    repo_parent_strs = [str(p) for p in _repo_search_dirs(store)] if enable_live_context else []
                    kq_watcher.sync_dirs(
                        [web_root_str, boards_dir_str, *repo_parent_strs],
                        expand_workspaces=(_collect_all_workspaces(store, live_cache) if enable_live_context else []),
                    )

                # 0b. Native Finder 2-way reconciliation: heal moved, renamed, or trashed files/folders immediately
                if kq_changed or now_mono >= next_finder_reconcile_at:
                    next_finder_reconcile_at = now_mono + 5.0
                    try:
                        finder_events = store.reconcile_with_finder()
                        if finder_events:
                            hub.broadcast("finder_sync", {"events": finder_events, "at": now_iso()})
                            hub.broadcast("boards_changed", {"boards": _all_boards(store, live_cache, enable_live_context)})
                            if enable_live_context:
                                dismissed_map_f = (prefs_store.get_readonly().get("dismissed_threads") if prefs_store is not None else {}) or {}
                                prev_uni_f = live_cache.get("universe")
                                uni_f = filter_board_dismissed_threads(
                                    build_universe_board(
                                        _collect_all_workspaces(store, live_cache),
                                        enable_ai=True,
                                        on_ai_ready=on_ai_ready,
                                    ),
                                    dismissed_map_f,
                                )
                                live_cache["universe"] = uni_f
                                _broadcast_board_or_patch(hub, prev_uni_f, uni_f)
                    except Exception:
                        pass

                # 0. Watch web UI assets (kqueue-gated on macOS, 10s fallback sweep)
                if (not kq_watcher.available) or (web_root_str in kq_changed) or (now_mono >= next_web_check_at):
                    next_web_check_at = now_mono + 10.0
                    cur_web = _web_assets_signature(web_root)
                    if cur_web != last_web:
                        changed = [k for k, v in cur_web.items() if last_web.get(k) != v]
                        last_web = cur_web
                        hub.broadcast("reload", {"reason": "web_assets", "files": changed, "at": now_iso()})

                # 1. Watch curated boards + their watched docs (mtime-cached inside BoardStore)
                cur_boards, cur_docs = store.snapshot_mtimes()
                if set(cur_boards.keys()) != set(last_boards.keys()):
                    hub.broadcast("boards_changed", {"boards": _all_boards(store, live_cache, enable_live_context)})
                for bid, mt in cur_boards.items():
                    if last_boards.get(bid) != mt:
                        try:
                            board = store.read_board(bid)
                            hub.broadcast("board", board)
                        except Exception:
                            pass
                for key, mt in cur_docs.items():
                    prev = last_docs.get(key)
                    if prev is not None and prev != mt:
                        bid, rel = key
                        hub.broadcast(
                            "doc_updated",
                            {"board_id": bid, "path": rel, "mtime": mt, "at": now_iso()},
                        )
                        try:
                            b_meta = store.read_board(bid)
                            if b_meta.get("auto_docs") and b_meta.get("workspace_root") and Path(str(b_meta["workspace_root"])).is_dir():
                                auto_b = build_startup_docs_board(Path(str(b_meta["workspace_root"])), board_id=bid)
                                if b_meta.get("title"):
                                    auto_b["title"] = b_meta["title"]
                                hub.broadcast("board", auto_b)
                        except Exception:
                            pass
                last_boards, last_docs = cur_boards, cur_docs

                # 2. Watch ALL parallel active AI chats & auto-pop Startup MDs
                if enable_live_context:
                    chat_struct_changed = False
                    try:
                        recent_sessions = discover_recent_chats(limit=12)
                        now_tick = time.time()
                        dismissed_map = (prefs_store.get_readonly().get("dismissed_threads") if prefs_store is not None else {}) or {}
                        struct_sig = tuple(
                            (
                                s.session_id,
                                bool(s.engine_running),
                                bool(getattr(s, "client_reply_pending", False)),
                                len(s.user_messages or []),
                                len(s.exchanges or []),
                                _is_session_working(s, now_ts=now_tick),
                                len(getattr(s, "pending_questions", None) or []),
                                int(getattr(s, "pending_question_step", -1)),
                                (getattr(s, "wip_note", "") or "")[:80],
                                len(s.touched_files or []),
                                (now_tick - s.mtime) <= CHAT_ACTIVE_TTL_SECONDS,
                            )
                            for s in recent_sessions[:12]
                        )
                        mtime_sig = tuple(
                            (s.session_id, round(s.mtime, 2))
                            for s in recent_sessions[:12]
                        )
                        cur_working_now = _chat_working_session_ids(recent_sessions, now_ts=now_tick)
                        if cur_working_now:
                            latest_w_touch = max(
                                (float(getattr(s, "transcript_mtime", 0.0) or s.mtime or 0.0) for s in recent_sessions if s.session_id in cur_working_now),
                                default=0.0,
                            )
                            if latest_w_touch > last_working_touch_ts:
                                last_working_touch_ts = latest_w_touch
                        last_working_sids = cur_working_now

                        chat_struct_changed = struct_sig != last_chat_struct_sig
                        mtime_only_due = (mtime_sig != last_chat_mtime_sig) and ((now_mono - last_chat_rebuild_mono) >= 1.0)
                        if chat_struct_changed or mtime_only_due:
                            last_chat_struct_sig = struct_sig
                            last_chat_mtime_sig = mtime_sig
                            last_chat_rebuild_mono = now_mono
                            cur_turn_sigs = _chat_turn_signatures(recent_sessions)
                            cur_user_counts = _chat_user_turn_counts(recent_sessions)
                            cur_working_sids = set(cur_working_now)
                            picked_spotlight = _pick_chat_spotlight_update(
                                cur_turn_sigs,
                                last_turn_sigs,
                                cur_user_counts,
                                last_user_counts,
                                cur_working_sids,
                                last_spotlight_working_sids,
                            )
                            last_turn_sigs = cur_turn_sigs
                            last_user_counts = cur_user_counts
                            last_spotlight_working_sids = cur_working_sids

                            act = get_chat_activity(sessions=recent_sessions)
                            live_cache["activity"] = act
                            live_cache["_activity_ts"] = now_tick
                            # Build & broadcast `universe` FIRST so Next Prompt Picks claims GPU priority=2 immediately!
                            prev_uni = live_cache.get("universe")
                            uni = filter_board_dismissed_threads(
                                build_universe_board(
                                    _collect_all_workspaces(store, live_cache),
                                    enable_ai=True,
                                    on_ai_ready=on_ai_ready,
                                    sessions=recent_sessions,
                                ),
                                dismissed_map,
                            )
                            live_cache["universe"] = uni
                            _broadcast_board_or_patch(hub, prev_uni, uni)
                            hub.broadcast("activity", act)
                            if chat_struct_changed or (now_mono - last_briefing_broadcast_mono) >= 1.5:
                                last_briefing_broadcast_mono = now_mono
                                hub.broadcast("briefing_updated", {"at": now_iso(), "reason": "chat_sync"})

                            # Keep `live` board updated while it is the active board (not just for 60s after initial load!)
                            is_live_active = (
                                live_cache.get("_active_board_id") == "live"
                                or (now_tick - float(live_cache.get("_live_board_viewed_at") or 0.0)) < 60.0
                            )
                            if is_live_active:
                                prev_live = live_cache.get("board")
                                live_board = filter_board_dismissed_threads(
                                    build_live_context_board(enable_ai=True, on_ai_ready=None, sessions=recent_sessions),
                                    dismissed_map,
                                )
                                live_cache["board"] = live_board
                                _broadcast_board_or_patch(hub, prev_live, live_board)
                            else:
                                live_cache["board"] = None
                                live_board = uni

                            # Prioritize ready completed replies over working prompts and expose is_working cleanly!
                            if picked_spotlight:
                                top_sid = picked_spotlight["session_id"]
                                turn_num = picked_spotlight["turn"]
                                mt = picked_spotlight["mtime"]
                                cid = f"chat-{top_sid[:10]}"
                                if not is_thread_dismissed(dismissed_map, bubble_id=cid, session_id=top_sid, mtime=mt):
                                    matched_b = next((b for b in uni.get("bubbles", []) if b.get("id") == cid), None)
                                    if matched_b is None:
                                        matched_b = next((b for b in live_board.get("bubbles", []) if b.get("id") == cid), None)
                                    matched_s = next((s for s in recent_sessions if s.session_id == top_sid), None)
                                    if _is_walkthrough_pane_suppressed(top_sid, matched_s, turn_num=turn_num, now_ts=now_tick):
                                        continue
                                    has_vis = bool((matched_b or {}).get("has_visuals"))
                                    vis_mt = float((matched_b or {}).get("latest_visual_mtime") or 0.0)
                                    is_user_prompt_ev = bool(picked_spotlight["is_user_prompt"])
                                    client_reply_pending_ev = bool(getattr(matched_s, "client_reply_pending", False))
                                    needs_input_ev = (not is_user_prompt_ev) and (not client_reply_pending_ev) and bool(
                                        (matched_s and getattr(matched_s, "pending_questions", None))
                                        or ((matched_b or {}).get("chat_digest") or {}).get("needs_user_input")
                                    )
                                    b_working = bool(((matched_b or {}).get("chat_digest") or {}).get("is_working"))
                                    is_w_event = (not needs_input_ev) and bool(
                                        picked_spotlight["is_working"] or b_working or is_user_prompt_ev
                                    )
                                    summary_loading_ev, summary_ready_ev = _chat_spotlight_summary_flags(
                                        matched_b,
                                        needs_user_input=needs_input_ev,
                                        is_working=is_w_event,
                                    )
                                    repo_ev = str(
                                        ((matched_b or {}).get("chat_digest") or {}).get("repo")
                                        or (Path(matched_s.repo_root).name if (matched_s and getattr(matched_s, "repo_root", "")) else "")
                                    )
                                    hub.broadcast(
                                        "chat_spotlight",
                                        {
                                            "board_id": "universe",
                                            "bubble_id": cid,
                                            "title": (
                                                (matched_b or {}).get("full_title")
                                                or (matched_b or {}).get("title")
                                                or (getattr(matched_s, "title", "") if matched_s else "")
                                                or "Active Chat"
                                            ),
                                            "repo": repo_ev,
                                            "turn": turn_num,
                                            "mtime": mt,
                                            "has_visuals": has_vis,
                                            "latest_visual_mtime": vis_mt,
                                            "is_new_visual": False,
                                            "is_user_prompt": is_user_prompt_ev,
                                            "is_working": is_w_event,
                                            "needs_user_input": needs_input_ev,
                                            "client_reply_pending": client_reply_pending_ev,
                                            "finished_working": bool(picked_spotlight["finished_working"]),
                                            "summary_loading": summary_loading_ev,
                                            "summary_ready": summary_ready_ev,
                                            "at": now_iso(),
                                        },
                                    )

                        # Time-based temperature transition sweep (5s cadence): push SSE wake-up the moment
                        # an idle thread ages into cooling/cold/expired even when client timers are throttled off-tab.
                        if now_mono >= next_temp_check_at:
                            next_temp_check_at = now_mono + 5.0
                            temp_cadence = (prefs_store.get_readonly().get("thread_temp_cadence") if prefs_store is not None else None)
                            cur_temp_sig = tuple(
                                (
                                    s.session_id,
                                    compute_thread_temperature(
                                        max(1, len(s.exchanges or []), len(s.user_messages or [])),
                                        max(0, int(now_tick - float(s.mtime or 0.0))),
                                        is_working=(s.session_id in cur_working_now),
                                        expired=(now_tick - float(s.mtime or 0.0)) > CHAT_ACTIVE_TTL_SECONDS,
                                        cadence=temp_cadence if isinstance(temp_cadence, dict) else None,
                                    ),
                                )
                                for s in recent_sessions[:12]
                                if (now_tick - float(s.mtime or 0.0)) <= (CHAT_ACTIVE_TTL_SECONDS + 120)
                            )
                            if last_temp_sig and cur_temp_sig != last_temp_sig and not chat_struct_changed:
                                if (now_mono - last_briefing_broadcast_mono) >= 1.5:
                                    last_briefing_broadcast_mono = now_mono
                                    hub.broadcast("briefing_updated", {"at": now_iso(), "reason": "temp_shift"})
                            last_temp_sig = cur_temp_sig

                        # Photo & interactive HTML widget + Live Preview + Artifact sweep:
                        # Run immediately when chat structure/kq_changed mutated, otherwise every 1.5s!
                        run_media_sweep = chat_struct_changed or bool(kq_changed) or (now_mono >= next_media_sweep_at)
                        if run_media_sweep:
                            next_media_sweep_at = now_mono + 1.5
                            cur_vis_sigs = _visual_mtimes_snapshot(recent_sessions)
                            new_visuals = [
                                (sid, tup) for sid, tup in cur_vis_sigs.items()
                                if last_visual_sigs.get(sid, (0.0, "", "", "", "", False, True))[:2] != tup[:2]
                            ]
                            if new_visuals:
                                last_visual_sigs = cur_vis_sigs
                                prev_uni = live_cache.get("universe")
                                uni = filter_board_dismissed_threads(
                                    build_universe_board(
                                        _collect_all_workspaces(store, live_cache),
                                        enable_ai=True,
                                        on_ai_ready=on_ai_ready,
                                        sessions=recent_sessions,
                                    ),
                                    dismissed_map,
                                )
                                live_cache["universe"] = uni
                                _broadcast_board_or_patch(hub, prev_uni, uni)
                                if (
                                    live_cache.get("_active_board_id") == "live"
                                    or (now_tick - float(live_cache.get("_live_board_viewed_at") or 0.0)) < 60.0
                                ):
                                    prev_live_v = live_cache.get("board")
                                    live_v = filter_board_dismissed_threads(
                                        build_live_context_board(enable_ai=True, on_ai_ready=None, sessions=recent_sessions),
                                        dismissed_map,
                                    )
                                    live_cache["board"] = live_v
                                    _broadcast_board_or_patch(hub, prev_live_v, live_v)
                                else:
                                    live_cache["board"] = None
                                agent_new_visuals = [
                                    (sid, tup) for sid, tup in new_visuals
                                    if not bool(tup[5])
                                ]
                                if agent_new_visuals:
                                    top_sid, (vmt, _vpath, vlabel, vkind, vpreview_url, vfrom_user, vis_embed) = max(
                                        agent_new_visuals, key=lambda x: x[1][0]
                                    )
                                    cid = f"chat-{top_sid[:10]}"
                                    hub.broadcast(
                                        "chat_spotlight",
                                        {
                                            "board_id": "universe",
                                            "bubble_id": cid,
                                            "title": vlabel,
                                            "mtime": vmt,
                                            "has_visuals": True,
                                            "latest_visual_mtime": vmt,
                                            "visual_kind": vkind,
                                            "preview_url": vpreview_url,
                                            "is_new_visual": True,
                                            "from_user": False,
                                            "at": now_iso(),
                                        },
                                    )
                                    # Auto-catch interactive HTML widgets (<agent-embed>) AND standalone repo HTML site launches in the Browser Pane!
                                    if vkind == "html" and vpreview_url and not vfrom_user:
                                        hub.broadcast(
                                            "preview_spotlight",
                                            {
                                                "url": vpreview_url,
                                                "port": 0,
                                                "label": vlabel,
                                                "prefer_mobile": False,
                                                "repo_name": "",
                                                "bubble_id": cid,
                                                "is_embed": bool(vis_embed),
                                                "is_new": True,
                                                "at": now_iso(),
                                            },
                                        )

                            # Live Localhost & Zero-Server Auto-Preview: watch both discovered ports AND all active workspaces!
                            cur_previews = discover_live_previews(recent_sessions)
                            refreshed_any = False
                            preview_mtime_due = now_mono >= next_preview_mtime_at
                            if preview_mtime_due:
                                next_preview_mtime_at = now_mono + 3.0
                            for pv in cur_previews:
                                p_port = int(pv["port"])
                                p_url = str(pv["url"])
                                p_repo = str(pv.get("repo_root") or "")
                                prev_url = last_preview_urls.get(p_port, "")
                                prev_mt = last_preview_mtimes.get(p_port, 0.0)
                                # Only walk preview repo when URL is new, kqueue fired, or every 3.0s monotonic sweep
                                if p_url != prev_url or (p_repo and p_repo in kq_changed) or preview_mtime_due:
                                    p_mt = _preview_repo_mtime(p_repo)
                                else:
                                    p_mt = prev_mt
                                if p_url != prev_url:
                                    last_preview_urls[p_port] = p_url
                                    last_preview_mtimes[p_port] = p_mt
                                    hub.broadcast(
                                        "preview_spotlight",
                                        {
                                            "url": p_url,
                                            "port": p_port,
                                            "label": pv.get("label") or f":{p_port}",
                                            "prefer_mobile": bool(pv.get("prefer_mobile")),
                                            "repo_name": pv.get("repo_name") or "",
                                            "is_new": True,
                                            "at": now_iso(),
                                        },
                                    )
                                elif prev_mt > 0.0 and p_mt > prev_mt:
                                    last_preview_mtimes[p_port] = p_mt
                                    refreshed_any = True
                                    hub.broadcast(
                                        "preview_refresh",
                                        {
                                            "url": p_url,
                                            "port": p_port,
                                            "label": pv.get("label") or f":{p_port}",
                                            "reason": "file_changed",
                                            "at": now_iso(),
                                        },
                                    )
                                else:
                                    last_preview_mtimes[p_port] = p_mt
                            # Throttle full workspace preview walks to kqueue triggers or every 6.0s monotonic deadline
                            ws_preview_due = now_mono >= next_ws_preview_at
                            if ws_preview_due:
                                next_ws_preview_at = now_mono + 6.0
                            if ws_preview_due or kq_changed:
                                for ws in _collect_all_workspaces(store, live_cache):
                                    if kq_watcher.available and not ws_preview_due and ws not in kq_changed:
                                        continue
                                    w_mt = _preview_repo_mtime(ws)
                                    prev_w = last_ws_preview_mtimes.get(ws, 0.0)
                                    if prev_w > 0.0 and w_mt > prev_w:
                                        last_ws_preview_mtimes[ws] = w_mt
                                        if not refreshed_any:
                                            refreshed_any = True
                                            hub.broadcast(
                                                "preview_refresh",
                                                {
                                                    "url": "",
                                                    "port": 0,
                                                    "repo": Path(ws).name,
                                                    "label": Path(ws).name,
                                                    "reason": "workspace_file_changed",
                                                    "at": now_iso(),
                                                },
                                            )
                                    else:
                                        last_ws_preview_mtimes[ws] = w_mt
                            cur_arts = _artifact_mtimes_snapshot(recent_sessions)
                            new_or_updated_arts = [
                                (k, v) for k, v in cur_arts.items()
                                if last_artifacts.get(k, (0.0, "", "", "", ""))[0] != v[0]
                            ]
                            if new_or_updated_arts:
                                last_artifacts = cur_arts
                                prev_uni = live_cache.get("universe")
                                uni = filter_board_dismissed_threads(
                                    build_universe_board(
                                        _collect_all_workspaces(store, live_cache),
                                        enable_ai=True,
                                        on_ai_ready=on_ai_ready,
                                        sessions=recent_sessions,
                                    ),
                                    dismissed_map,
                                )
                                live_cache["universe"] = uni
                                _broadcast_board_or_patch(hub, prev_uni, uni)
                                if (
                                    live_cache.get("_active_board_id") == "live"
                                    or (now_tick - float(live_cache.get("_live_board_viewed_at") or 0.0)) < 60.0
                                ):
                                    prev_live_v = live_cache.get("board")
                                    live_v = filter_board_dismissed_threads(
                                        build_live_context_board(enable_ai=True, on_ai_ready=None, sessions=recent_sessions),
                                        dismissed_map,
                                    )
                                    live_cache["board"] = live_v
                                    _broadcast_board_or_patch(hub, prev_live_v, live_v)
                                else:
                                    live_cache["board"] = None
                                # Zero-click big-screen spotlight: auto-open & jump straight to the newest section!
                                latest_key, (mt, bid_art, title_art, sec_id, sec_title) = max(
                                    new_or_updated_arts, key=lambda x: x[1][0]
                                )
                                hub.broadcast(
                                    "doc_spotlight",
                                    {
                                        "board_id": "universe",
                                        "bubble_id": bid_art,
                                        "title": title_art,
                                        "path": latest_key[1],
                                        "root": latest_key[0],
                                        "scroll_to_id": sec_id,
                                        "section_title": sec_title,
                                        "mtime": mt,
                                        "at": now_iso(),
                                    },
                                )
                    except Exception:
                        pass

                    try:
                        # Watch for newly touched/created repos under ~/repos (5s monotonic cadence, cached)
                        if now_mono >= next_repos_check_at:
                            next_repos_check_at = now_mono + 5.0
                            cur_recent_repos_sig = tuple(
                                p for p, _ in discover_recent_repos(search_dirs=_repo_search_dirs(store), limit=6)
                            )
                            if cur_recent_repos_sig != last_recent_repos_sig:
                                last_recent_repos_sig = cur_recent_repos_sig
                                dismissed_map = (prefs_store.get_readonly().get("dismissed_threads") if prefs_store is not None else {}) or {}
                                prev_uni = live_cache.get("universe")
                                uni = filter_board_dismissed_threads(
                                    build_universe_board(
                                        _collect_all_workspaces(store, live_cache),
                                        enable_ai=True,
                                        on_ai_ready=on_ai_ready,
                                    ),
                                    dismissed_map,
                                )
                                live_cache["universe"] = uni
                                _broadcast_board_or_patch(hub, prev_uni, uni)
                                hub.broadcast("briefing_updated", {"at": now_iso(), "reason": "recent_repos_changed"})
                                if kq_watcher.available:
                                    repo_parent_strs = [str(p) for p in _repo_search_dirs(store)]
                                    kq_watcher.sync_dirs(
                                        [web_root_str, boards_dir_str, *repo_parent_strs],
                                        expand_workspaces=_collect_all_workspaces(store, live_cache),
                                    )

                        # Watch .md changes across active universe workspaces (kqueue-gated on macOS + 5s fallback sweep)
                        docs_fallback_due = (not kq_watcher.available) or (now_mono >= next_docs_fallback_at)
                        if docs_fallback_due:
                            next_docs_fallback_at = now_mono + 5.0
                        if docs_fallback_due or kq_changed:
                            any_ws_doc_changed = False
                            for ws in _collect_all_workspaces(store, live_cache):
                                if kq_watcher.available and not docs_fallback_due and ws not in kq_changed:
                                    continue
                                ws_sig = _startup_docs_signature(ws)
                                if last_all_ws_doc_sig.get(ws) != ws_sig:
                                    last_all_ws_doc_sig[ws] = ws_sig
                                    any_ws_doc_changed = True
                            if any_ws_doc_changed:
                                dismissed_map = (prefs_store.get_readonly().get("dismissed_threads") if prefs_store is not None else {}) or {}
                                prev_uni = live_cache.get("universe")
                                uni = filter_board_dismissed_threads(
                                    build_universe_board(
                                        _collect_all_workspaces(store, live_cache),
                                        enable_ai=True,
                                        on_ai_ready=on_ai_ready,
                                    ),
                                    dismissed_map,
                                )
                                live_cache["universe"] = uni
                                _broadcast_board_or_patch(hub, prev_uni, uni)

                            cur_ws = _resolve_active_workspace(store, live_cache)
                            if docs_fallback_due or (cur_ws and cur_ws in kq_changed) or (cur_ws != last_startup_ws):
                                cur_mtimes = _startup_docs_signature(cur_ws)
                                if cur_ws != last_startup_ws or cur_mtimes != last_startup_mtimes:
                                    changed_paths = [
                                        p for p, mt in cur_mtimes.items()
                                        if last_startup_mtimes.get(p) != mt
                                    ]
                                    last_startup_ws = cur_ws
                                    last_startup_mtimes = cur_mtimes
                                    if cur_ws:
                                        docs_board = build_startup_docs_board(Path(cur_ws), board_id="docs")
                                        live_cache["docs_board"] = docs_board
                                        hub.broadcast("board", docs_board)
                                        for rel in changed_paths[:3]:
                                            hub.broadcast(
                                                "doc_updated",
                                                {
                                                    "board_id": "docs",
                                                    "path": rel,
                                                    "mtime": cur_mtimes.get(rel, 0.0),
                                                    "at": now_iso(),
                                                },
                                            )
                                        hub.broadcast(
                                            "boards_changed",
                                            {"boards": _all_boards(store, live_cache, enable_live_context)},
                                        )
                    except Exception:
                        pass
        finally:
            kq_watcher.close()

    t = threading.Thread(target=loop, daemon=True, name="mindboard-watcher")
    t.start()
    return t


_UPDATE_RELEASES_API = "https://sparemonitor.com/api/version"
_UPDATE_DOWNLOAD_URL = "https://sparemonitor.com/download"
_UPDATE_RELEASES_PREFIX = "https://github.com/troysatchell/sparemonitor/releases/"
_UPDATE_CACHE_TTL_SEC = 6 * 3600
_UPDATE_CACHE_LOCK = threading.Lock()
_UPDATE_CACHE: dict[str, Any] = {"ts": 0.0, "payload": None}


def _parse_semver(raw: str) -> tuple[int, ...]:
    s = str(raw or "").strip().lstrip("vV")
    core = re.split(r"[-+]", s, maxsplit=1)[0]
    nums: list[int] = []
    for part in core.split("."):
        m = re.match(r"^(\d+)", part.strip())
        if not m:
            break
        nums.append(int(m.group(1)))
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums[:4])


def _is_newer_version(latest: str, current: str) -> bool:
    l_clean = str(latest or "").strip().lstrip("vV")
    c_clean = str(current or "").strip().lstrip("vV")
    if not l_clean or not c_clean:
        return False
    return _parse_semver(l_clean) > _parse_semver(c_clean)


def check_for_app_update(force: bool = False, *, client_id: str = "") -> dict[str, Any]:
    now = time.time()
    with _UPDATE_CACHE_LOCK:
        cached = _UPDATE_CACHE.get("payload")
        cached_ts = float(_UPDATE_CACHE.get("ts") or 0.0)
        if not force and isinstance(cached, dict) and (now - cached_ts) < _UPDATE_CACHE_TTL_SEC:
            return dict(cached)

    base: dict[str, Any] = {
        "ok": True,
        "current_version": __version__,
        "latest_version": __version__,
        "update_available": False,
        "download_url": _UPDATE_DOWNLOAD_URL,
        "release_url": _UPDATE_RELEASES_PREFIX,
        "release_name": f"SpareMonitor v{__version__}",
        "published_at": "",
        "checked_at": int(now),
    }
    try:
        from urllib.parse import urlencode

        mac_ver = platform.mac_ver()[0] if platform.system() == "Darwin" else ""
        os_label = f"macOS-{mac_ver}" if mac_ver else platform.system()
        params: dict[str, str] = {"v": str(__version__), "os": os_label}
        clean_cid = str(client_id or "").strip().lower()
        if clean_cid and re.fullmatch(r"[a-f0-9-]{12,64}", clean_cid):
            params["id"] = clean_cid
        sep = "&" if "?" in _UPDATE_RELEASES_API else "?"
        req_url = f"{_UPDATE_RELEASES_API}{sep}{urlencode(params)}"
        req = urllib.request.Request(
            req_url,
            headers={
                "Accept": "application/json",
                "User-Agent": f"SpareMonitor/{__version__}",
            },
        )
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            raw = resp.read(65536).decode("utf-8", errors="replace")
        data = json.loads(raw) if raw else {}
        if isinstance(data, dict):
            tag = str(data.get("tag_name") or "").strip()
            latest = tag.lstrip("vV") or __version__
            html_url = str(data.get("html_url") or "").strip()
            safe_release_url = (
                html_url if html_url.startswith(_UPDATE_RELEASES_PREFIX) else _UPDATE_RELEASES_PREFIX
            )
            base.update(
                {
                    "latest_version": latest,
                    "update_available": _is_newer_version(latest, __version__),
                    "release_url": safe_release_url,
                    "release_name": str(data.get("name") or f"SpareMonitor v{latest}").strip()[:120],
                    "published_at": str(data.get("published_at") or "").strip()[:40],
                }
            )
    except Exception:
        base["offline"] = True

    with _UPDATE_CACHE_LOCK:
        _UPDATE_CACHE["ts"] = now
        _UPDATE_CACHE["payload"] = dict(base)
    return base


def _all_boards(store: BoardStore, live_cache: dict[str, Any], enable_live: bool) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if enable_live:
        ub = live_cache.get("universe")
        items.append(
            {
                "id": "universe",
                "title": (ub.get("title") if isinstance(ub, dict) else None) or "All Active · Workspace",
                "subtitle": "All active repos, startup MDs, and live chat on one whiteboard",
                "workspace_root": (ub.get("workspace_root") if isinstance(ub, dict) else "") or "",
                "bubble_count": len((ub.get("bubbles") or []) if isinstance(ub, dict) else []),
                "updated_at": (ub.get("updated_at") if isinstance(ub, dict) else "") or "",
                "is_live": True,
                "auto_docs": True,
            }
        )
        db = live_cache.get("docs_board")
        items.append(
            {
                "id": "docs",
                "title": (db.get("title") if isinstance(db, dict) else None) or "Startup MDs · Auto",
                "subtitle": "Auto-popped key Markdown docs — replaces Notion",
                "workspace_root": (db.get("workspace_root") if isinstance(db, dict) else "") or "",
                "bubble_count": len((db.get("bubbles") or []) if isinstance(db, dict) else []),
                "updated_at": (db.get("updated_at") if isinstance(db, dict) else "") or "",
                "is_live": True,
                "auto_docs": True,
            }
        )
        lb = live_cache.get("board")
        items.append(
            {
                "id": "live",
                "title": (lb.get("title") if isinstance(lb, dict) else None) or "Live Context · Auto",
                "subtitle": "Auto-synced with active chat & surrounding sessions",
                "workspace_root": (lb.get("workspace_root") if isinstance(lb, dict) else "") or "",
                "bubble_count": len((lb.get("bubbles") or []) if isinstance(lb, dict) else []),
                "updated_at": (lb.get("updated_at") if isinstance(lb, dict) else "") or "",
                "is_live": True,
            }
        )
    items.extend(store.list_boards())
    return items


def _read_workspace_doc(workspace_root: str, rel_path: str) -> dict[str, Any]:
    if not workspace_root:
        raise FileNotFoundError("No workspace_root configured")
    root = Path(workspace_root).expanduser().resolve()
    target = (root / rel_path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise FileNotFoundError(rel_path)
    if not is_safe_readable_workspace_doc(target, root):
        raise PermissionError(f"Forbidden workspace file: {rel_path}")
    return {
        "path": rel_path,
        "abs_path": str(target),
        "mtime": target.stat().st_mtime,
        "content": target.read_text(encoding="utf-8", errors="replace")[:100000],
    }


def make_server(
    host: str,
    port: int,
    *,
    boards_dir: Path,
    web_dir: Path,
    enable_live_context: bool = True,
    bug_endpoint: str | None = None,
    require_token: bool = True,
) -> tuple[ThreadingHTTPServer, BoardStore, EventHub, threading.Event]:
    repo_root = Path(__file__).resolve().parent.parent
    resolved_boards = Path(boards_dir).expanduser().resolve()
    default_boards = get_boards_dir(repo_root / "boards").resolve()
    legacy_repo_boards = (repo_root / "boards").resolve()
    use_central_state = resolved_boards in (default_boards, legacy_repo_boards)

    def _state_path(filename: str) -> Path:
        if use_central_state:
            return get_state_file(filename, repo_root)
        return boards_dir.parent / filename

    store = BoardStore(boards_dir)
    cal_store = CalendarStore(_state_path(".mindboard-calendar.json"))
    prefs_store = PreferencesStore(_state_path(".mindboard-prefs.json"))
    progress_store = DailyProgressStore(_state_path(".mindboard-progress.json"))
    bug_store = BugReportStore(_state_path(".mindboard-bug-reports.json"))
    automations_store = AutomationsStore(_state_path(".mindboard-automations.json"))
    if bug_endpoint is not None:
        resolved_bug_endpoint = str(bug_endpoint).strip()
    elif "SPAREMONITOR_BUG_ENDPOINT" in os.environ:
        resolved_bug_endpoint = str(os.environ.get("SPAREMONITOR_BUG_ENDPOINT") or "").strip()
    else:
        resolved_bug_endpoint = DEFAULT_BUG_INTAKE_URL if enable_live_context else ""
    init_prefs = prefs_store.get()
    init_browser_mode = str(init_prefs.get("browser_agent_mode") or "copilot").strip().lower()
    if init_browser_mode not in ("readonly", "copilot", "auto"):
        init_browser_mode = "copilot"
    browser_bridge = BrowserBridge(
        default_mode=init_browser_mode,
        confirm_destructive=bool(init_prefs.get("browser_confirm_destructive", init_browser_mode != "auto")),
    )
    pin_store = WebPinStore(_state_path(".mindboard-pins.json"))
    history_store = WebHistoryStore(_state_path(".mindboard-browser-history.json"))
    hub = EventHub()
    stop_event = threading.Event()
    boot_id = str(int(time.time() * 1000))

    automations_runner = SerializedAutomationRunner(
        automations_store,
        stop_event,
        execute_fn=lambda cur: execute_automation_item(
            cur,
            browser_bridge=browser_bridge,
            broadcast_fn=hub.broadcast,
            workspace_root=str(repo_root),
        ),
        on_change=lambda snap: hub.broadcast("automations_updated", snap),
    )

    def _run_automation_item_async(item_id: str) -> None:
        automations_runner.enqueue(item_id)

    start_automation_scheduler(
        automations_store,
        stop_event,
        on_execute=_run_automation_item_async,
        interval_seconds=15.0,
    )
    auth_token = secrets.token_urlsafe(32)
    session_cookie_val = hmac.new(auth_token.encode("utf-8"), b"sm-loopback-session", hashlib.sha256).hexdigest()
    live_cache: _RevisionCache = _RevisionCache()
    live_cache["_enable_live_context"] = bool(enable_live_context)
    ai_refresh_lock = threading.Lock()
    ai_ready_cond = threading.Condition()
    ai_ready_pending = False
    ai_ready_worker_started = False

    def _dismissed_map() -> dict[str, Any]:
        return dict(prefs_store.get_readonly().get("dismissed_threads") or {})

    from .ai_engine import get_doc_ai_generation
    last_doc_ai_gen = get_doc_ai_generation()

    def _run_ai_ready_flush() -> None:
        nonlocal last_doc_ai_gen
        if not enable_live_context or stop_event.is_set():
            return
        with ai_refresh_lock:
            dm = _dismissed_map()
            # Broadcast `universe` FIRST via fast patch so ready Next Prompt Picks hit the screen in <5ms!
            try:
                prev_uni = live_cache.get("universe")
                uni = filter_board_dismissed_threads(
                    build_universe_board(
                        _collect_all_workspaces(store, live_cache),
                        enable_ai=True,
                        on_ai_ready=None,
                    ),
                    dm,
                )
                live_cache["universe"] = uni
                _broadcast_board_or_patch(hub, prev_uni, uni)
                hub.broadcast("briefing_updated", {"at": now_iso(), "reason": "ai_ready"})
            except Exception:
                pass
            if (
                live_cache.get("_active_board_id") == "live"
                or (time.time() - float(live_cache.get("_live_board_viewed_at") or 0.0)) < 60.0
            ):
                try:
                    prev_lb = live_cache.get("board")
                    lb = filter_board_dismissed_threads(build_live_context_board(enable_ai=True, on_ai_ready=None), dm)
                    live_cache["board"] = lb
                    _broadcast_board_or_patch(hub, prev_lb, lb)
                except Exception:
                    pass
            else:
                live_cache["board"] = None
            # Skip expensive .md disk rescans across all boards when only a chat turn flushed What Just Changed / Prompt Picks!
            cur_doc_gen = get_doc_ai_generation()
            if cur_doc_gen != last_doc_ai_gen:
                last_doc_ai_gen = cur_doc_gen
                try:
                    ws = _resolve_active_workspace(store, live_cache)
                    if ws:
                        db = build_startup_docs_board(Path(ws), board_id="docs", enable_ai=True, on_ai_ready=None)
                        live_cache["docs_board"] = db
                        hub.broadcast("board", db)
                    for b_info in store.list_boards():
                        b_meta = store.read_board(b_info["id"])
                        if b_meta.get("auto_docs") and b_meta.get("workspace_root") and Path(str(b_meta["workspace_root"])).is_dir():
                            ab = build_startup_docs_board(
                                Path(str(b_meta["workspace_root"])),
                                board_id=b_info["id"],
                                enable_ai=True,
                                on_ai_ready=None,
                            )
                            if b_meta.get("title"):
                                ab["title"] = b_meta["title"]
                            hub.broadcast("board", ab)
                except Exception:
                    pass

    def _ai_ready_coalescer_loop() -> None:
        nonlocal ai_ready_pending
        while not stop_event.is_set():
            with ai_ready_cond:
                while not ai_ready_pending and not stop_event.is_set():
                    ai_ready_cond.wait(timeout=1.0)
                if stop_event.is_set():
                    return
                ai_ready_pending = False
            _run_ai_ready_flush()
            # Brief 35ms coalescing window so simultaneous AI chunk completions merge into 1 trailing rebuild
            if stop_event.wait(0.035):
                return

    def _on_ai_ready() -> None:
        nonlocal ai_ready_pending, ai_ready_worker_started
        if not enable_live_context or stop_event.is_set():
            return
        with ai_ready_cond:
            ai_ready_pending = True
            if not ai_ready_worker_started:
                ai_ready_worker_started = True
                threading.Thread(target=_ai_ready_coalescer_loop, daemon=True, name="sparemonitor-ai-coalescer").start()
            ai_ready_cond.notify()

    if enable_live_context:
        try:
            store.reconcile_with_finder()
        except Exception:
            pass
        init_dm = _dismissed_map()
        try:
            live_cache["board"] = filter_board_dismissed_threads(
                build_live_context_board(enable_ai=True, on_ai_ready=_on_ai_ready),
                init_dm,
            )
            live_cache["activity"] = get_chat_activity()
        except Exception:
            pass
        try:
            ws = _resolve_active_workspace(store, live_cache)
            if ws:
                live_cache["docs_board"] = build_startup_docs_board(
                    Path(ws), board_id="docs", enable_ai=True, on_ai_ready=_on_ai_ready
                )
        except Exception:
            pass
        try:
            live_cache["universe"] = filter_board_dismissed_threads(
                build_universe_board(
                    _collect_all_workspaces(store, live_cache),
                    enable_ai=True,
                    on_ai_ready=_on_ai_ready,
                ),
                init_dm,
            )
        except Exception:
            pass
    web_root = web_dir.resolve()
    _start_watcher(
        store,
        hub,
        stop_event,
        live_cache,
        web_root,
        _on_ai_ready,
        prefs_store=prefs_store,
        enable_live_context=enable_live_context,
    )

    def _board_workspace(bid: str, requested_root: str = "") -> str:
        if requested_root:
            cand = str(Path(requested_root).expanduser().resolve())
            # O(1) memory fast-path against cached universe allowed_roots & configured boards (avoids re-scanning chats on every doc click!)
            ub_cached = live_cache.get("universe")
            if isinstance(ub_cached, dict):
                for ar in ub_cached.get("allowed_roots") or []:
                    if ar == cand or str(Path(str(ar)).expanduser().resolve()) == cand:
                        return cand
            for b_cfg in store.list_boards():
                ws_cfg = str(b_cfg.get("workspace_root") or "").strip()
                if ws_cfg and str(Path(ws_cfg).expanduser().resolve()) == cand:
                    return cand
            allowed = _collect_all_allowed_roots(store, live_cache)
            if cand in allowed:
                return cand
        if bid == "universe":
            ub = live_cache.get("universe")
            if isinstance(ub, dict) and ub.get("workspace_root"):
                return str(ub["workspace_root"])
            return _resolve_active_workspace(store, live_cache)
        if bid == "docs":
            db = live_cache.get("docs_board")
            if isinstance(db, dict) and db.get("workspace_root"):
                return str(db["workspace_root"])
            return _resolve_active_workspace(store, live_cache)
        if bid == "live":
            lb = live_cache.get("board") or build_live_context_board()
            return str(lb.get("workspace_root") or "")
        board = store.read_board(bid)
        return str(board.get("workspace_root") or "")

    json_bytes_lock = threading.Lock()
    json_bytes_cache: dict[str, tuple[tuple[int, int], bytes, bytes]] = {}
    static_asset_cache: dict[str, tuple[int, bytes, bytes, str, str]] = {}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _has_valid_auth(self) -> bool:
            expected = str(getattr(self.server, "auth_token", "") or "")
            provided = (self.headers.get("X-SpareMonitor-Token") or "").strip()
            if expected and provided and hmac.compare_digest(provided, expected):
                return True
            cookie_hdr = self.headers.get("Cookie") or ""
            if cookie_hdr and session_cookie_val:
                for chunk in cookie_hdr.split(";"):
                    k, _, v = chunk.strip().partition("=")
                    if k == "sm_session" and hmac.compare_digest(v.strip(), session_cookie_val):
                        return True
            return False

        def _check_request_security(
            self,
            *,
            require_token: bool = False,
            allow_raw_body: bool = False,
        ) -> bool:
            """Enforce loopback Host, Origin, Referer, Sec-Fetch-*, JSON Content-Type, and auth token."""
            host_hdr = (self.headers.get("Host") or "").strip()
            if not host_hdr or not _ALLOWED_HOST_RE.match(host_hdr):
                self._send_json({"error": "forbidden host"}, 403)
                return False

            is_dedicated_preview = bool(getattr(self.server, "is_preview_server", False))
            parsed_path = urlparse(self.path).path
            if is_dedicated_preview and not (
                parsed_path.startswith("/preview-file/") or parsed_path.startswith("/_preview/")
            ):
                self._send_json({"error": "preview server serves only isolated previews"}, 403)
                return False

            srv_port = int(self.server.server_address[1])
            allowed_origins = {
                f"http://127.0.0.1:{srv_port}",
                f"http://localhost:{srv_port}",
                f"http://[::1]:{srv_port}",
            }
            if is_dedicated_preview:
                main_p = int(getattr(self.server, "main_port", 0) or 0)
                if main_p:
                    allowed_origins.update(
                        {
                            f"http://127.0.0.1:{main_p}",
                            f"http://localhost:{main_p}",
                            f"http://[::1]:{main_p}",
                        }
                    )

            origin_hdr = (self.headers.get("Origin") or "").strip()
            if origin_hdr:
                if origin_hdr.rstrip("/").lower() not in allowed_origins:
                    self._send_json({"error": "forbidden origin"}, 403)
                    return False

            sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if not is_dedicated_preview:
                # On the privileged control plane (:8844), block BOTH cross-site AND same-site (other localhost ports!)
                # except for /preview-file/ and /_preview/ subresources if loaded directly.
                is_preview_path = parsed_path.startswith("/preview-file/") or parsed_path.startswith("/_preview/")
                if sec_fetch_site == "cross-site" or (not is_preview_path and sec_fetch_site not in ("", "same-origin", "none")):
                    self._send_json({"error": "cross-origin or cross-port request blocked"}, 403)
                    return False
                referer_hdr = (self.headers.get("Referer") or "").strip()
                if referer_hdr and not is_preview_path:
                    try:
                        ref_p = urlparse(referer_hdr)
                        ref_origin = f"{ref_p.scheme}://{ref_p.netloc}".lower()
                    except Exception:
                        ref_origin = ""
                    if ref_origin not in allowed_origins:
                        self._send_json({"error": "forbidden referer origin"}, 403)
                        return False
                # Block no-cors tag probing (<script>, <img>, <iframe>) against /api/* routes (except static media endpoints)
                sec_fetch_mode = (self.headers.get("Sec-Fetch-Mode") or "").strip().lower()
                if (
                    parsed_path.startswith("/api/")
                    and parsed_path not in ("/api/media", "/api/health")
                    and not parsed_path.startswith("/api/reply-attachments/file/")
                    and sec_fetch_mode == "no-cors"
                ):
                    self._send_json({"error": "no-cors api request blocked"}, 403)
                    return False
            else:
                if sec_fetch_site == "cross-site":
                    self._send_json({"error": "cross-site request blocked"}, 403)
                    return False
                if parsed_path == "/preview-file/__reveal__" and sec_fetch_site not in ("", "same-origin", "none"):
                    self._send_json({"error": "cross-port preview reveal blocked"}, 403)
                    return False

            if (
                self.command in ("POST", "PUT", "PATCH")
                and (parsed_path.startswith("/api/") or parsed_path == "/preview-file/__reveal__")
                and not allow_raw_body
            ):
                try:
                    cl = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    cl = 0
                has_body = cl > 0 or bool(self.headers.get("Transfer-Encoding"))
                if has_body:
                    ct = (self.headers.get("Content-Type") or "").strip().lower()
                    if not ct.startswith("application/json"):
                        self._send_json({"error": "Content-Type must be application/json"}, 415)
                        return False

            if require_token and getattr(self.server, "require_token", True):
                if not self._has_valid_auth():
                    self._send_json({"error": "unauthorized"}, 401)
                    return False

            return True

        def _accepts_gzip(self) -> bool:
            return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

        def _send_raw_json_bytes(self, body: bytes, status: int = 200, gz_body: bytes | None = None) -> None:
            use_gz = self._accepts_gzip() and len(body) >= 2048
            payload_bytes = body
            if use_gz:
                payload_bytes = gz_body if gz_body is not None else gzip.compress(body, compresslevel=4)
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            if use_gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(payload_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload_bytes)

        def _send_cached_json(
            self,
            cache_slot: str,
            payload: Any,
            status: int = 200,
            *,
            rev_key: str | None = None,
        ) -> None:
            slot_key = rev_key or cache_slot
            cur_rev = (live_cache.rev(slot_key), live_cache.rev("dismissed"))
            with json_bytes_lock:
                hit = json_bytes_cache.get(cache_slot)
                if hit is not None and hit[0] == cur_rev:
                    body, gz_body = hit[1], hit[2]
                else:
                    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    gz_body = gzip.compress(body, compresslevel=4) if len(body) >= 2048 else b""
                    json_bytes_cache[cache_slot] = (cur_rev, body, gz_body)
            self._send_raw_json_bytes(body, status, gz_body=gz_body or None)

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_raw_json_bytes(body, status)

        def _build_bootstrap_board(self, requested_bid: str) -> dict[str, Any] | None:
            bid = requested_bid or ("universe" if enable_live_context else store.default_board_id())
            if bid == "universe" and enable_live_context:
                ub = live_cache.get("universe")
                if isinstance(ub, dict):
                    return filter_board_dismissed_threads(ub, _dismissed_map())
            elif bid == "docs" and enable_live_context:
                db = live_cache.get("docs_board")
                if isinstance(db, dict):
                    return db
            elif bid == "live" and enable_live_context:
                lb = live_cache.get("board")
                if isinstance(lb, dict):
                    return lb
            else:
                try:
                    board = store.read_board(bid)
                    if not board.get("auto_docs"):
                        board["doc_mtimes"] = store.doc_mtimes(board)
                        return board
                except Exception:
                    return None
            return None

        def _send_index_with_bootstrap(self, qs: dict[str, list[str]]) -> None:
            target = (web_root / "index.html").resolve()
            if not target.is_relative_to(web_root) or not target.is_file():
                self._send_json({"error": "not found"}, 404)
                return
            try:
                mt_ns = target.stat().st_mtime_ns
            except OSError:
                self._send_json({"error": "not found"}, 404)
                return
            with json_bytes_lock:
                cached = static_asset_cache.get("index.html")
            if cached is not None and cached[0] == mt_ns:
                html_raw = cached[1].decode("utf-8", errors="replace")
            else:
                raw_bytes = target.read_bytes()
                with json_bytes_lock:
                    static_asset_cache["index.html"] = (mt_ns, raw_bytes, b"", "", "text/html; charset=utf-8")
                html_raw = raw_bytes.decode("utf-8", errors="replace")

            prev_p = int(getattr(self.server, "preview_port", 0) or 0)
            token_tags = (
                f'<meta name="sm-token" content="{auth_token}">'
                f'<script>window.__SM_TOKEN__={json.dumps(auth_token)};window.__SM_PREVIEW_PORT__={prev_p};</script>'
            )
            if "</head>" in html_raw:
                html_raw = html_raw.replace("</head>", token_tags + "\n</head>", 1)
            else:
                html_raw = token_tags + html_raw

            req_bid = (qs.get("board") or [""])[0].strip()
            default_id = "universe" if enable_live_context else store.default_board_id()
            initial_board = self._build_bootstrap_board(req_bid)
            if initial_board is not None:
                boot_obj = {
                    "boot_id": boot_id,
                    "default_id": default_id,
                    "preferences": prefs_store.get(),
                    "boards": _all_boards(store, live_cache, enable_live_context),
                    "initial_board": initial_board,
                }
                boot_json = json.dumps(boot_obj, ensure_ascii=False).replace("</", "<\\/")
                boot_tag = f'<script id="mb-bootstrap" type="application/json">{boot_json}</script>'
                if "</body>" in html_raw:
                    html_raw = html_raw.replace("</body>", boot_tag + "\n</body>", 1)
                else:
                    html_raw = html_raw + boot_tag

            body = html_raw.encode("utf-8")
            use_gz = self._accepts_gzip() and len(body) >= 1024
            payload = gzip.compress(body, compresslevel=4) if use_gz else body
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "frame-ancestors 'none'; base-uri 'self'; object-src 'none'",
            )
            self.send_header(
                "Set-Cookie",
                f"sm_session={session_cookie_val}; Path=/; HttpOnly; SameSite=Strict",
            )
            if use_gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _send_bytes(
            self,
            data: bytes,
            content_type: str,
            *,
            cache: str = "no-cache",
            status: int = 200,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(data)

        def _send_static(self, rel: str) -> None:
            target = (web_root / rel).resolve()
            if not target.is_relative_to(web_root) or not target.is_file():
                self._send_json({"error": "not found"}, 404)
                return
            try:
                mt_ns = target.stat().st_mtime_ns
            except OSError:
                self._send_json({"error": "not found"}, 404)
                return
            is_font = target.suffix.lower() == ".woff2"
            with json_bytes_lock:
                cached = static_asset_cache.get(rel)
            if cached is not None and cached[0] == mt_ns:
                _, body, gz_body, etag, content_type = cached
            else:
                body = target.read_bytes()
                if is_font:
                    content_type = "font/woff2"
                    gz_body = b""
                else:
                    ctype, _ = mimetypes.guess_type(str(target))
                    base_ct = ctype or "application/octet-stream"
                    content_type = f"{base_ct}; charset=utf-8" if (base_ct.startswith("text/") or base_ct.endswith("javascript") or base_ct.endswith("json") or base_ct.endswith("xml")) else base_ct
                    compressible = any(k in base_ct for k in ("text/", "javascript", "json", "svg+xml"))
                    gz_body = gzip.compress(body, compresslevel=5) if (compressible and len(body) >= 1024) else b""
                etag = f'W/"{hashlib.blake2b(body, digest_size=8).hexdigest()}"'
                with json_bytes_lock:
                    static_asset_cache[rel] = (mt_ns, body, gz_body, etag, content_type)

            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "public, max-age=31536000, immutable" if is_font else "no-cache")
                self.end_headers()
                return

            use_gz = bool(gz_body) and self._accepts_gzip()
            payload = gz_body if use_gz else body
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("ETag", etag)
            if use_gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "public, max-age=31536000, immutable" if is_font else "no-cache")
            self.end_headers()
            self.wfile.write(payload)

        def _proxy_localhost_preview(self, method: str) -> bool:
            """Same-origin loopback proxy (/_preview/<port>/...) so local apps with
            X-Frame-Options: DENY / frame-ancestors 'none' render live inside Mindboard!
            Strictly restricted to 127.0.0.1:<1024..65535> (never Mindboard's own port).
            """
            parsed = urlparse(self.path)
            m = re.match(r"^/_preview/(\d{4,5})(/.*)?$", parsed.path)
            if not m:
                return False
            target_port = int(m.group(1))
            if target_port in _DENIED_PREVIEW_PORTS:
                self._send_json({"error": "preview port blocked"}, 403)
                return True
            srv_actual_port = int(self.server.server_address[1])
            main_ctrl_port = int(getattr(self.server, "main_port", port) or port)
            if target_port < 1024 or target_port > 65535 or target_port in (srv_actual_port, main_ctrl_port):
                self._send_json({"error": "invalid preview port"}, 400)
                return True
            is_dedicated_preview = bool(getattr(self.server, "is_preview_server", False))
            prev_p = int(getattr(self.server, "preview_port", 0) or 0)
            sfm_nav = (self.headers.get("Sec-Fetch-Mode") or "").strip().lower()
            if not is_dedicated_preview and prev_p > 0 and method in ("GET", "HEAD") and sfm_nav == "navigate":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{prev_p}{self.path}")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return True
            prefix = f"/_preview/{target_port}"
            sub_path = m.group(2) or "/"
            target_path = sub_path + (f"?{parsed.query}" if parsed.query else "")

            req_body = b""
            cl = int(self.headers.get("Content-Length") or "0")
            if cl > 0:
                req_body = self.rfile.read(min(cl, 20_000_000))

            fwd_headers: dict[str, str] = {"Host": f"127.0.0.1:{target_port}"}
            for hname in ("Accept", "Accept-Language", "Content-Type", "Cookie", "Range", "Authorization", "Origin"):
                val = self.headers.get(hname)
                if val:
                    fwd_headers[hname] = val
            fwd_headers["Accept-Encoding"] = "identity"

            conn: http.client.HTTPConnection | None = None
            try:
                conn = http.client.HTTPConnection("127.0.0.1", target_port, timeout=10.0)
                conn.request(method, target_path, body=req_body if req_body else None, headers=fwd_headers)
                resp = conn.getresponse()
                raw_bytes = resp.read()
                status = resp.status
                raw_headers = resp.getheaders()
            except Exception as exc:
                self._send_json({"error": f"Local preview 127.0.0.1:{target_port} unavailable ({exc})"}, 502)
                return True
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass

            ctype = ""
            for k, v in raw_headers:
                if k.lower() == "content-type":
                    ctype = v.lower()
                    break

            if "text/html" in ctype and raw_bytes:
                html_txt = raw_bytes.decode("utf-8", errors="replace")
                # Rewrite root-relative HTML attributes (skip protocol-relative // and already-prefixed /_preview/)
                html_txt = re.sub(
                    r'(\b(?:src|href|poster|action)\s*=\s*["\'])(/(?!/|_preview/))',
                    rf"\1{prefix}\2",
                    html_txt,
                    flags=re.IGNORECASE,
                )
                html_txt = re.sub(
                    r'(url\(\s*["\']?)(/(?!/|_preview/))',
                    rf"\1{prefix}\2",
                    html_txt,
                    flags=re.IGNORECASE,
                )
                shim = (
                    f"<script>(function(){{var P='{prefix}',PORT={target_port};"
                    "function rw(u){if(typeof u==='string'&&u.startsWith('/')&&!u.startsWith('//')&&!u.startsWith(P+'/'))return P+u;return u;}"
                    "var of=window.fetch;if(of)window.fetch=function(i,n){if(typeof i==='string')i=rw(i);else if(i&&typeof i.url==='string'){var p=new URL(i.url,location.origin);if(p.origin===location.origin&&!p.pathname.startsWith(P+'/'))i=new Request(P+p.pathname+p.search,i);}return of.call(this,i,n);};"
                    "var ox=XMLHttpRequest.prototype.open;XMLHttpRequest.prototype.open=function(m,u){arguments[1]=rw(u);return ox.apply(this,arguments);};"
                    "var osa=Element.prototype.setAttribute;Element.prototype.setAttribute=function(k,v){if(/^(src|href|poster)$/i.test(k))v=rw(v);return osa.call(this,k,v);};"
                    "[HTMLImageElement,HTMLMediaElement,HTMLSourceElement,HTMLScriptElement].forEach(function(C){var d=C&&Object.getOwnPropertyDescriptor(C.prototype,'src');if(d&&d.set){Object.defineProperty(C.prototype,'src',{get:d.get,set:function(v){return d.set.call(this,rw(v));},configurable:true});}});"
                    "var OW=window.WebSocket;if(OW){function W(u,p){try{var s=String(u);if(location.port&&s.indexOf('://'+location.host+'/')!==-1)s=s.replace('://'+location.host+'/','://'+location.hostname+':'+PORT+'/').replace(P+'/','/');return p!==undefined?new OW(s,p):new OW(s);}catch(e){return p!==undefined?new OW(u,p):new OW(u);}}W.CONNECTING=OW.CONNECTING;W.OPEN=OW.OPEN;W.CLOSING=OW.CLOSING;W.CLOSED=OW.CLOSED;W.prototype=OW.prototype;window.WebSocket=W;}"
                    "})();</script>"
                    f"<script>{BROWSER_AGENT_JS}</script>"
                )
                if re.search(r"<head[^>]*>", html_txt, flags=re.IGNORECASE):
                    html_txt = re.sub(r"(<head[^>]*>)", lambda mm: mm.group(1) + shim, html_txt, count=1, flags=re.IGNORECASE)
                else:
                    html_txt = shim + html_txt
                raw_bytes = html_txt.encode("utf-8")
            elif "text/css" in ctype and raw_bytes:
                css_txt = raw_bytes.decode("utf-8", errors="replace")
                css_txt = re.sub(
                    r'(url\(\s*["\']?)(/(?!/|_preview/))',
                    rf"\1{prefix}\2",
                    css_txt,
                    flags=re.IGNORECASE,
                )
                raw_bytes = css_txt.encode("utf-8")

            is_dedicated_preview = bool(getattr(self.server, "is_preview_server", False))
            self.send_response(status)
            drop_headers = {"x-frame-options", "transfer-encoding", "content-length", "connection", "content-encoding"}
            saw_csp = False
            sandbox_prefix = "" if is_dedicated_preview else "sandbox allow-scripts allow-forms allow-popups; "
            for k, v in raw_headers:
                kl = k.lower()
                if kl in drop_headers:
                    continue
                if kl == "content-security-policy":
                    saw_csp = True
                    # Strip frame-ancestors so Mindboard's preview iframe can render it, and allow WS to the proxied localhost port.
                    cleaned_csp = re.sub(r"frame-ancestors[^;]*;?", "", v, flags=re.IGNORECASE).strip()
                    ws_allow = f"ws://127.0.0.1:{target_port} ws://localhost:{target_port}"
                    if re.search(r"\bconnect-src\b", cleaned_csp, flags=re.IGNORECASE):
                        cleaned_csp = re.sub(
                            r"(\bconnect-src\b[^;]*)",
                            rf"\1 {ws_allow}",
                            cleaned_csp,
                            count=1,
                            flags=re.IGNORECASE,
                        )
                    final_csp = (sandbox_prefix + cleaned_csp).strip("; ")
                    if final_csp:
                        self.send_header("Content-Security-Policy", final_csp)
                    continue
                if kl == "location" and v.startswith("/") and not v.startswith("//") and not v.startswith(prefix + "/"):
                    self.send_header("Location", prefix + v)
                    continue
                self.send_header(k, v)
            if not saw_csp and "text/html" in ctype and sandbox_prefix:
                self.send_header(
                    "Content-Security-Policy",
                    f"{sandbox_prefix}frame-ancestors 'self' http://127.0.0.1:* http://localhost:*",
                )
            self.send_header("Content-Length", str(len(raw_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(raw_bytes)
            return True

        def do_HEAD(self) -> None:
            if not self._check_request_security(require_token=False):
                return
            if self._proxy_localhost_preview("HEAD"):
                return
            self.send_response(404)
            self.end_headers()

        def do_PUT(self) -> None:
            parsed = urlparse(self.path)
            on_preview_srv = bool(getattr(self.server, "is_preview_server", False))
            need_tok = not (on_preview_srv and parsed.path.startswith("/_preview/"))
            if not self._check_request_security(require_token=need_tok):
                return
            if self._proxy_localhost_preview("PUT"):
                return
            if parsed.path == "/api/ai-config":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    self._send_json({"ok": False, "error": "invalid ai config payload"}, 400)
                    return
                try:
                    update_ai_config(body)
                    reload_ai_config()
                    snap = get_public_ai_config_snapshot(refresh_ollama=True)
                    hub.broadcast("ai_config", snap)
                    self._send_json(snap)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 500)
                return
            self._send_json({"error": "not found"}, 404)

        def _read_json_body(self) -> Any:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(min(length, 2_000_000))
            try:
                return json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                return None

        def do_PATCH(self) -> None:
            parsed = urlparse(self.path)
            on_preview_srv = bool(getattr(self.server, "is_preview_server", False))
            need_tok = not (on_preview_srv and parsed.path.startswith("/_preview/"))
            if not self._check_request_security(require_token=need_tok):
                return
            if self._proxy_localhost_preview("PATCH"):
                return
            if parsed.path == "/api/preferences":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    self._send_json({"error": "invalid preferences patch"}, 400)
                    return
                try:
                    updated = prefs_store.update(body)
                    if "dismissed_threads" in body:
                        live_cache.bump("dismissed")
                    hub.broadcast("prefs", updated)
                    self._send_json({"ok": True, "preferences": updated})
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                return
            if parsed.path == "/api/ai-config":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    self._send_json({"ok": False, "error": "invalid ai config patch"}, 400)
                    return
                try:
                    update_ai_config(body)
                    reload_ai_config()
                    snap = get_public_ai_config_snapshot(refresh_ollama=True)
                    hub.broadcast("ai_config", snap)
                    self._send_json(snap)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 500)
                return
            if parsed.path.startswith("/api/calendar/items/"):
                item_id = parsed.path.removeprefix("/api/calendar/items/").strip("/")
                body = self._read_json_body()
                if not item_id or not isinstance(body, dict):
                    self._send_json({"error": "invalid calendar patch"}, 400)
                    return
                try:
                    workspaces = _collect_all_workspaces(store, live_cache)
                    before_payload = cal_store.build_payload(workspaces)
                    target_item = next((it for it in before_payload.get("items", []) if it.get("id") == item_id), None)
                    updated = cal_store.update_item(item_id, body)
                    if not updated:
                        self._send_json({"error": "calendar item not found"}, 404)
                        return
                    sync_info = {"synced_doc": "", "workspace_root": "", "agent_notified": False}
                    if "done" in body and target_item is not None:
                        sync_info = sync_calendar_completion_to_agents(
                            target_item,
                            bool(body["done"]),
                            workspaces,
                        )
                        if sync_info.get("synced_doc") and sync_info.get("workspace_root"):
                            hub.broadcast(
                                "doc_updated",
                                {
                                    "board_id": "universe",
                                    "path": sync_info["synced_doc"],
                                    "root": sync_info["workspace_root"],
                                    "at": now_iso(),
                                },
                            )
                    payload = cal_store.build_payload(workspaces, include_auto=False)
                    hub.broadcast("calendar", payload)
                    self._send_json({"ok": True, "item": updated, "sync": sync_info, "calendar": payload})
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                return
            if parsed.path.startswith("/api/bug-reports/"):
                report_id = parsed.path.removeprefix("/api/bug-reports/").strip("/")
                body = self._read_json_body()
                if not report_id or not isinstance(body, dict):
                    self._send_json({"error": "invalid bug report patch"}, 400)
                    return
                updated = bug_store.update_report(report_id, body)
                if not updated:
                    self._send_json({"error": "bug report not found"}, 404)
                    return
                payload = bug_store.build_payload()
                hub.broadcast("bug_reports", payload)
                self._send_json({"ok": True, "report": updated, "bug_reports": payload})
                return
            self._send_json({"error": "not found"}, 404)

        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            on_preview_srv = bool(getattr(self.server, "is_preview_server", False))
            need_tok = not (on_preview_srv and parsed.path.startswith("/_preview/"))
            if not self._check_request_security(require_token=need_tok):
                return
            if self._proxy_localhost_preview("DELETE"):
                return
            if parsed.path.startswith("/api/calendar/items/"):
                item_id = parsed.path.removeprefix("/api/calendar/items/").strip("/")
                if not item_id:
                    self._send_json({"error": "missing item id"}, 400)
                    return
                deleted = cal_store.delete_item(item_id)
                if not deleted:
                    self._send_json({"error": "calendar item not found"}, 404)
                    return
                payload = cal_store.build_payload(_collect_all_workspaces(store, live_cache), include_auto=False)
                hub.broadcast("calendar", payload)
                self._send_json({"ok": True, "calendar": payload})
                return
            if parsed.path.startswith("/api/bug-reports/"):
                report_id = parsed.path.removeprefix("/api/bug-reports/").strip("/")
                if not report_id:
                    self._send_json({"error": "missing report id"}, 400)
                    return
                deleted = bug_store.delete_report(report_id)
                if not deleted:
                    self._send_json({"error": "bug report not found"}, 404)
                    return
                payload = bug_store.build_payload()
                hub.broadcast("bug_reports", payload)
                self._send_json({"ok": True, "bug_reports": payload})
                return
            self._send_json({"error": "not found"}, 404)

        def do_OPTIONS(self) -> None:
            if not self._check_request_security(require_token=False):
                return
            if self._proxy_localhost_preview("OPTIONS"):
                return
            self.send_response(204)
            self.end_headers()

        def do_GET(self) -> None:
            if not self._check_request_security(require_token=False):
                return
            if self._proxy_localhost_preview("GET"):
                return
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                self._send_index_with_bootstrap(qs)
                return
            if (
                path in ("/styles.css", "/app.js")
                or path.startswith("/fonts/")
                or path.startswith("/logos/")
                or path.startswith("/assets/")
            ):
                self._send_static(path.lstrip("/"))
                return

            if path == "/api/health":
                self._send_json(
                    {
                        "ok": True,
                        "service": "sparemonitor",
                        "version": __version__,
                        "pid": os.getpid(),
                        "boot_id": boot_id,
                        "preview_port": int(getattr(self.server, "preview_port", 0) or 0),
                        "boards": store.board_count_fast(),
                        "live_context": enable_live_context,
                        "has_onboarding_clip": (web_dir / "assets" / "onboarding.mp4").is_file(),
                    }
                )
                return

            if path == "/api/update-check":
                force_check = (qs.get("force", ["0"])[0] or "0").strip().lower() in {"1", "true", "yes"}
                anon_cid = prefs_store.get_anonymous_client_id()
                self._send_json(check_for_app_update(force=force_check, client_id=anon_cid))
                return

            if path == "/api/activity":
                if not enable_live_context:
                    self._send_json({"active": False})
                    return
                cached_act = live_cache.get("activity")
                act_ts = float(live_cache.get("_activity_ts") or 0.0)
                if isinstance(cached_act, dict) and (time.time() - act_ts) < 2.0:
                    self._send_cached_json("activity", cached_act)
                    return
                act = get_chat_activity()
                live_cache["activity"] = act
                live_cache["_activity_ts"] = time.time()
                self._send_cached_json("activity", act)
                return

            if path == "/api/boards":
                boards_list = _all_boards(store, live_cache, enable_live_context)
                default_id = "universe" if enable_live_context else store.default_board_id()
                self._send_json(
                    {
                        "default_id": default_id,
                        "boards": boards_list,
                    }
                )
                return

            if path == "/api/board":
                bid = (qs.get("id") or [""])[0].strip() or ("universe" if enable_live_context else store.default_board_id())
                want_fresh = (qs.get("fresh") or [""])[0].strip() == "1"
                live_cache["_active_board_id"] = bid
                if bid == "universe" and enable_live_context:
                    ub = None if want_fresh else live_cache.get("universe")
                    if not isinstance(ub, dict):
                        ub = build_universe_board(
                            _collect_all_workspaces(store, live_cache),
                            enable_ai=True,
                            on_ai_ready=_on_ai_ready,
                        )
                    ub = filter_board_dismissed_threads(ub, _dismissed_map())
                    live_cache["universe"] = ub
                    self._send_cached_json("universe", ub)
                    return
                if bid == "docs" and enable_live_context:
                    ws_override = (qs.get("workspace") or [""])[0].strip()
                    if ws_override:
                        try:
                            ws_cand = Path(ws_override).expanduser().resolve()
                        except OSError:
                            self._send_json({"error": "invalid workspace"}, 403)
                            return
                        allowed_roots = _collect_all_allowed_roots(store, live_cache)
                        safe_ok, _ = is_safe_workspace_root(ws_cand)
                        if str(ws_cand) not in allowed_roots or not safe_ok:
                            self._send_json({"error": "workspace outside allowed roots"}, 403)
                            return
                        ws_override = str(ws_cand)
                    if not ws_override and not want_fresh and isinstance(live_cache.get("docs_board"), dict):
                        self._send_cached_json("docs_board", live_cache["docs_board"])
                        return
                    ws = ws_override or _resolve_active_workspace(store, live_cache)
                    if not ws or not Path(ws).is_dir():
                        self._send_json(
                            {
                                "id": "docs",
                                "title": "Startup MDs · Auto",
                                "subtitle": "Point a board at a repo workspace to auto-pop its Markdown docs",
                                "workspace_root": "",
                                "watched_docs": [],
                                "auto_docs": True,
                                "readonly": True,
                                "updated_at": now_iso(),
                                "bubbles": [],
                                "links": [],
                            }
                        )
                        return
                    db = build_startup_docs_board(
                        Path(ws), board_id="docs", enable_ai=True, on_ai_ready=_on_ai_ready
                    )
                    if not ws_override:
                        live_cache["docs_board"] = db
                        self._send_cached_json("docs_board", db)
                    else:
                        self._send_json(db)
                    return

                if bid == "live" and enable_live_context:
                    live_cache["_live_board_viewed_at"] = time.time()
                    lb = None if want_fresh else live_cache.get("board")
                    if not isinstance(lb, dict):
                        lb = filter_board_dismissed_threads(
                            build_live_context_board(enable_ai=True, on_ai_ready=_on_ai_ready),
                            _dismissed_map(),
                        )
                        live_cache["board"] = lb
                    self._send_cached_json("live", lb, rev_key="board")
                    return

                try:
                    board = store.read_board(bid)
                    if board.get("auto_docs") and board.get("workspace_root") and Path(str(board["workspace_root"])).is_dir():
                        auto = build_startup_docs_board(
                            Path(str(board["workspace_root"])),
                            board_id=bid,
                            enable_ai=enable_live_context,
                            on_ai_ready=_on_ai_ready,
                        )
                        if board.get("title"):
                            auto["title"] = board["title"]
                        self._send_json(auto)
                        return
                    board["doc_mtimes"] = store.doc_mtimes(board)
                    self._send_json(board)
                except (FileNotFoundError, ValueError):
                    self._send_json({"error": "board not found"}, 404)
                return

            if path.startswith("/preview-file/"):
                # Built-in Zero-Server Static HTML + Asset Previewer (serves landing/index.html, CSS, JS, images, and Range-streamed MP4s!)
                rest = unquote(path[len("/preview-file/"):]).lstrip("/")
                if "/" not in rest:
                    self._send_json({"error": "invalid preview-file path"}, 400)
                    return
                repo_key, rel_part = rest.split("/", 1)
                rel_clean = rel_part.lstrip("/")
                allowed_list = _collect_all_allowed_roots(store, live_cache)
                matching_roots: list[Path] = []
                # Prioritize explicitly configured board workspaces before ambient discovered repos
                for b_cfg in store.list_boards():
                    ws_cfg = str(b_cfg.get("workspace_root") or "").strip()
                    if ws_cfg:
                        try:
                            rp_cfg = Path(ws_cfg).resolve()
                            if rp_cfg.name == repo_key and rp_cfg not in matching_roots:
                                matching_roots.append(rp_cfg)
                        except OSError:
                            pass
                for r in sorted(allowed_list):
                    try:
                        rp = Path(r).resolve()
                        if rp.name == repo_key and rp not in matching_roots:
                            matching_roots.append(rp)
                    except OSError:
                        pass
                owner_root: Path | None = None
                for cand_root in matching_roots:
                    if (cand_root / rel_clean).is_file():
                        owner_root = cand_root
                        break
                if owner_root is None and matching_roots:
                    owner_root = matching_roots[0]
                if not owner_root:
                    owner_root = _resolve_agy_brain_conv_dir(repo_key)
                if not owner_root:
                    self._send_json({"error": f"workspace not found: {repo_key}"}, 404)
                    return
                is_agy_upload_rel = (
                    owner_root.is_relative_to(_AGY_BRAIN_ROOT)
                    and Path(rel_clean).parts[:1] == (".user_uploaded",)
                    and Path(rel_clean).suffix.lower() in _ALLOWED_MEDIA_EXTS
                )
                if not is_agy_upload_rel and _has_sensitive_rel_parts(rel_clean):
                    self._send_json({"error": "forbidden path"}, 403)
                    return
                cand_paths = [owner_root / rel_clean]
                # Helpful fallbacks when an HTML page references /public/... or /media/...
                if rel_clean.startswith(("public/", "media/", "assets/", "static/")):
                    cand_paths.append(owner_root / "landing" / rel_clean)
                    cand_paths.append(owner_root / "web" / rel_clean)
                target: Path | None = None
                for cp in cand_paths:
                    try:
                        res_p = cp.resolve()
                        if res_p.is_file() and res_p.is_relative_to(owner_root):
                            target = res_p
                            break
                    except OSError:
                        pass
                if not target:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if _is_sensitive_served_file(target, owner_root):
                    self._send_json({"error": "forbidden path"}, 403)
                    return

                suffix = target.suffix.lower()
                if suffix in (".html", ".htm"):
                    is_dedicated_preview = bool(getattr(self.server, "is_preview_server", False))
                    prev_p = int(getattr(self.server, "preview_port", 0) or 0)
                    sfm_nav = (self.headers.get("Sec-Fetch-Mode") or "").strip().lower()
                    if not is_dedicated_preview and prev_p > 0 and sfm_nav == "navigate":
                        self.send_response(302)
                        self.send_header("Location", f"http://127.0.0.1:{prev_p}{self.path}")
                        self.send_header("Content-Length", "0")
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        return
                    html_txt = target.read_text(encoding="utf-8", errors="replace")
                    prefix = f"/preview-file/{repo_key}/"
                    rel_parent = target.relative_to(owner_root).parent.as_posix()
                    base_href = prefix if rel_parent in ("", ".") else f"{prefix}{rel_parent}/"
                    # Rewrite root-relative asset paths (/public/..., /web/..., /landing/..., /static/..., /assets/..., /media/..., /data/...)
                    root_asset_dirs = r"(?:public|web|landing|static|assets|media|data)"
                    html_txt = re.sub(
                        rf"""((?:src|href|poster)\s*=\s*["'])/(?={root_asset_dirs}/)""",
                        rf"\1{prefix}",
                        html_txt,
                        flags=re.I,
                    )
                    html_txt = re.sub(
                        rf"""(url\(\s*["']?)/(?={root_asset_dirs}/)""",
                        rf"\1{prefix}",
                        html_txt,
                        flags=re.I,
                    )
                    # Also rewrite JS string literals like '/public/media/...' or "/public/media/..."
                    html_txt = re.sub(
                        rf"""(["'])/(?={root_asset_dirs}/)""",
                        rf"\1{prefix}",
                        html_txt,
                    )
                    if "<base " not in html_txt.lower():
                        html_txt = re.sub(r"(<head\b[^>]*>)", rf'\1<base href="{base_href}" />', html_txt, count=1, flags=re.I)
                    is_embed_q = (qs.get("embed") or [""])[0].strip() in ("1", "true", "yes")
                    theme_q = (qs.get("theme") or [""])[0].strip()
                    html_txt = _inject_embed_widget_chrome(
                        html_txt,
                        is_embed=is_embed_q,
                        theme_hint=theme_q,
                        owner_root=owner_root,
                        allowed_roots=allowed_list,
                        prefer_preview_file=is_dedicated_preview,
                    )
                    finder_bridge_tag = _build_preview_finder_bridge_js(owner_root, rel_parent)
                    agent_tag = f"{finder_bridge_tag}<script>{BROWSER_AGENT_JS}</script>"
                    if re.search(r"<head\b[^>]*>", html_txt, flags=re.I):
                        html_txt = re.sub(r"(<head\b[^>]*>)", lambda mm: mm.group(1) + agent_tag, html_txt, count=1, flags=re.I)
                    else:
                        html_txt = agent_tag + html_txt
                    body = html_txt.encode("utf-8")
                    is_dedicated_preview = bool(getattr(self.server, "is_preview_server", False))
                    csp_val = (
                        "frame-ancestors 'self' http://127.0.0.1:* http://localhost:*"
                        if is_dedicated_preview
                        else "sandbox allow-scripts allow-forms allow-popups; frame-ancestors 'self' http://127.0.0.1:* http://localhost:*"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Security-Policy", csp_val)
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                ctype, _ = mimetypes.guess_type(str(target))
                if suffix == ".js":
                    ctype = "application/javascript; charset=utf-8"
                elif suffix == ".css":
                    ctype = "text/css; charset=utf-8"
                elif suffix == ".mp4":
                    ctype = "video/mp4"
                st = target.stat()
                file_size = st.st_size
                etag = f'"{st.st_mtime_ns:x}-{file_size:x}"'
                cache_hdr = "private, max-age=3600" if (qs.get("v") or [""])[0].strip() else "private, no-cache"
                range_hdr = self.headers.get("Range")
                if not range_hdr and (self.headers.get("If-None-Match") or "").strip() == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", cache_hdr)
                    self.end_headers()
                    return
                if range_hdr and range_hdr.startswith("bytes="):
                    try:
                        spec = range_hdr.removeprefix("bytes=").split(",")[0].strip()
                        s_str, e_str = spec.split("-", 1)
                        start = int(s_str) if s_str else 0
                        end = int(e_str) if e_str else file_size - 1
                        start = max(0, min(start, file_size - 1))
                        end = max(start, min(end, file_size - 1))
                        length = end - start + 1
                        with target.open("rb") as fh:
                            fh.seek(start)
                            chunk = fh.read(length)
                        self.send_response(206)
                        self.send_header("Content-Type", ctype or "application/octet-stream")
                        self.send_header("Content-Security-Policy", "frame-ancestors 'self' http://127.0.0.1:* http://localhost:*")
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.send_header("ETag", etag)
                        self.send_header("Cache-Control", cache_hdr)
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                    except Exception:
                        pass
                body = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype or "application/octet-stream")
                self.send_header("Content-Security-Policy", "frame-ancestors 'self' http://127.0.0.1:* http://localhost:*")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cache_hdr)
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/preview-file-url":
                raw_p = unquote((qs.get("path") or [""])[0]).strip()
                req_root = (qs.get("root") or [""])[0].strip()
                if not raw_p:
                    self._send_json({"error": "missing path"}, 400)
                    return
                if raw_p.startswith("file://"):
                    raw_p = raw_p[7:]
                raw_p = raw_p.split("#", 1)[0].split("?", 1)[0]
                allowed_list = _collect_all_allowed_roots(store, live_cache)
                roots_order: list[Path] = []
                if req_root:
                    try:
                        rr = Path(req_root).expanduser().resolve()
                        if rr.is_dir():
                            roots_order.append(rr)
                    except OSError:
                        pass
                for r in allowed_list:
                    rp = Path(r).resolve()
                    if rp.is_dir() and rp not in roots_order:
                        roots_order.append(rp)
                target: Path | None = None
                owner_root: Path | None = None
                cand = Path(raw_p).expanduser()
                if cand.is_absolute():
                    try:
                        res_p = cand.resolve()
                        if res_p.is_file():
                            for rp in roots_order:
                                if res_p.is_relative_to(rp):
                                    target = res_p
                                    owner_root = rp
                                    break
                            if not target and res_p.is_relative_to(_AGY_BRAIN_ROOT):
                                rel_parts = res_p.relative_to(_AGY_BRAIN_ROOT).parts
                                if len(rel_parts) >= 2:
                                    cand_conv = _resolve_agy_brain_conv_dir(rel_parts[0])
                                    if cand_conv and res_p.is_relative_to(cand_conv):
                                        target = res_p
                                        owner_root = cand_conv
                    except OSError:
                        pass
                else:
                    clean_rel = raw_p.lstrip("./")
                    for rp in roots_order:
                        try:
                            res_p = (rp / clean_rel).resolve()
                            if res_p.is_file() and res_p.is_relative_to(rp):
                                target = res_p
                                owner_root = rp
                                break
                        except OSError:
                            pass
                if not target or not owner_root:
                    self._send_json({"error": f"file not found: {raw_p}"}, 404)
                    return
                rel_str = target.relative_to(owner_root).as_posix()
                repo_key = owner_root.name
                self._send_json(
                    {
                        "ok": True,
                        "url": f"/preview-file/{repo_key}/{rel_str}",
                        "label": rel_str,
                        "repo": repo_key,
                        "root": str(owner_root),
                        "abs_path": str(target),
                    }
                )
                return

            if path == "/api/media":
                rel = (qs.get("path") or [""])[0].strip()
                req_root = (qs.get("root") or [""])[0].strip()
                if not rel:
                    self._send_json({"error": "missing path"}, 400)
                    return
                allowed = _collect_all_allowed_roots(store, live_cache)
                target: Path | None = None
                matched_owner: Path | None = None
                cand_path = Path(rel).expanduser()
                if cand_path.is_absolute():
                    resolved = cand_path.resolve()
                    for r in allowed:
                        rp = Path(r).resolve()
                        if resolved.is_relative_to(rp):
                            target = resolved
                            matched_owner = rp
                            break
                    if not target and resolved.is_relative_to(_AGY_BRAIN_ROOT):
                        target = resolved
                        matched_owner = _AGY_BRAIN_ROOT
                elif req_root:
                    r_resolved = Path(req_root).expanduser().resolve()
                    if str(r_resolved) in allowed or r_resolved.is_relative_to(_AGY_BRAIN_ROOT):
                        resolved = (r_resolved / rel).resolve()
                        if resolved.is_relative_to(r_resolved):
                            target = resolved
                            matched_owner = r_resolved
                if target and matched_owner and _is_sensitive_served_file(target, matched_owner):
                    self._send_json({"error": "forbidden media path"}, 403)
                    return
                if not target and _has_sensitive_rel_parts(rel):
                    self._send_json({"error": "forbidden media path"}, 403)
                    return
                ext = target.suffix.lower() if target else ""
                if target and ext in _SENSITIVE_SERVED_EXTS:
                    self._send_json({"error": "forbidden media path"}, 403)
                    return
                if not target or not target.is_file() or ext not in _ALLOWED_MEDIA_EXTS:
                    self._send_json({"error": "media not found"}, 404)
                    return
                ctype_map = {
                    ".mp4": "video/mp4",
                    ".m4v": "video/mp4",
                    ".mov": "video/quicktime",
                    ".webm": "video/webm",
                }
                ctype = ctype_map.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
                st = target.stat()
                file_size = st.st_size
                etag = f'"{st.st_mtime_ns:x}-{file_size:x}"'
                cache_hdr = "private, max-age=3600" if (qs.get("v") or [""])[0].strip() else "private, no-cache"
                range_hdr = (self.headers.get("Range") or "").strip()
                if not range_hdr.startswith("bytes=") and (self.headers.get("If-None-Match") or "").strip() == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", cache_hdr)
                    self.end_headers()
                    return
                if range_hdr.startswith("bytes="):
                    try:
                        spec = range_hdr[6:].split(",", 1)[0].strip()
                        s_str, e_str = spec.split("-", 1)
                        if s_str:
                            start = int(s_str)
                            end = int(e_str) if e_str else file_size - 1
                        else:
                            suffix = int(e_str)
                            start = max(0, file_size - suffix)
                            end = file_size - 1
                        end = min(end, file_size - 1)
                        if start < 0 or start > end or start >= file_size:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{file_size}")
                            self.end_headers()
                            return
                        length = end - start + 1
                        self.send_response(206)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                        self.send_header("Content-Length", str(length))
                        self.send_header("ETag", etag)
                        self.send_header("Cache-Control", cache_hdr)
                        self.end_headers()
                        with target.open("rb") as fh:
                            fh.seek(start)
                            rem = length
                            while rem > 0:
                                chunk = fh.read(min(262144, rem))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                rem -= len(chunk)
                        return
                    except Exception:
                        pass
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(file_size))
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cache_hdr)
                self.end_headers()
                with target.open("rb") as fh:
                    while True:
                        chunk = fh.read(262144)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                return

            if path == "/api/thread-future":
                sid = (qs.get("session_id") or [""])[0].strip()
                force_ref = (qs.get("refresh") or [""])[0].strip() == "1"
                if not sid:
                    self._send_json({"error": "session_id required"}, 400)
                    return
                if force_ref:
                    if getattr(self.server, "require_token", True) and not self._has_valid_auth():
                        self._send_json({"error": "unauthorized"}, 401)
                        return
                    clear_ai_cache_for_session(sid)
                out = compute_session_future_sync(sid, on_ai_ready=_on_ai_ready)
                if out.get("ok") and out.get("future"):
                    ub_mem = live_cache.get("universe")
                    if isinstance(ub_mem, dict):
                        for b_item in (ub_mem.get("bubbles") or []):
                            cd_item = b_item.get("chat_digest")
                            if isinstance(cd_item, dict) and str(cd_item.get("session_id") or "").startswith(sid):
                                cd_item["exp_future"] = out["future"]
                                if "needs_user_input" in out:
                                    cd_item["needs_user_input"] = bool(out.get("needs_user_input"))
                                    cd_item["pending_questions"] = list(out.get("pending_questions") or [])
                                    cd_item["pending_question_step"] = int(out.get("pending_question_step", -1))
                                if cd_item.get("needs_user_input"):
                                    cd_item["is_working"] = False
                                    cd_item["working_phase"] = ""
                                elif out["future"].get("agent_responding"):
                                    cd_item["is_working"] = True
                                    cd_item["working_phase"] = str(out["future"].get("working_phase") or ("typing" if str(out["future"].get("wip_note") or "").strip() else "thinking"))
                                    cd_item["wip_note"] = str(out["future"].get("wip_note") or "")
                                    cd_item["client_reply_pending"] = bool(out["future"].get("client_reply_pending"))
                                if isinstance(out.get("latest_turn"), dict) and out["latest_turn"].get("ready"):
                                    cd_item["latest_turn"] = out["latest_turn"]
                                live_cache.bump("universe")
                self._send_json(out, 200 if out.get("ok") else 404)
                return

            if path == "/api/doc-simple":
                bid = (qs.get("board") or [""])[0].strip() or store.default_board_id()
                rel = (qs.get("path") or [""])[0].strip()
                req_root = (qs.get("root") or [""])[0].strip()
                title = (qs.get("title") or [Path(rel).stem])[0].strip()
                refresh = (qs.get("refresh") or [""])[0].strip() == "1"
                if not rel:
                    self._send_json({"error": "missing path"}, 400)
                    return
                try:
                    ws = _board_workspace(bid, req_root)
                    doc = _read_workspace_doc(ws, rel)
                    raw_content = doc.get("content", "")
                    simple = get_simple_doc_explanation(
                        f"{Path(ws).name}:{rel}",
                        title,
                        raw_content,
                        repo_root=ws,
                        force_refresh=refresh,
                    )
                    tree = parse_markdown_tree(raw_content, title=title)
                    linked_pages = extract_linked_html_pages(
                        raw_content,
                        _collect_all_allowed_roots(store, live_cache),
                        doc_root=ws,
                    )
                    self._send_json({"ok": True, "path": rel, "root": ws, **simple, "tree": tree, "linked_pages": linked_pages})
                except PermissionError as exc:
                    self._send_json({"error": str(exc)}, 403)
                except (FileNotFoundError, ValueError) as exc:
                    self._send_json({"error": str(exc)}, 404)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 500)
                return

            if path == "/api/preferences":
                self._send_json({"ok": True, "preferences": prefs_store.get()})
                return

            if path == "/api/ai-config":
                refresh_ol = (qs.get("refresh") or [""])[0].strip() == "1"
                self._send_json(get_public_ai_config_snapshot(refresh_ollama=refresh_ol))
                return

            if path == "/api/calendar":
                payload = cal_store.build_payload(_collect_all_workspaces(store, live_cache), include_auto=False)
                self._send_json(payload)
                return

            if path == "/api/bug-reports":
                self._send_json(bug_store.build_payload())
                return

            if path == "/api/automations":
                snap = automations_store.snapshot()
                st_filter = (qs.get("status") or [""])[0].strip().lower()
                if st_filter:
                    snap["items"] = [it for it in snap.get("items") or [] if str(it.get("status") or "").lower() == st_filter]
                self._send_json(snap)
                return

            if path == "/api/briefing":
                workspaces = _collect_all_workspaces(store, live_cache)
                dm = _dismissed_map()
                ub = live_cache.get("universe")
                if not isinstance(ub, dict):
                    ub = filter_board_dismissed_threads(
                        build_universe_board(
                            workspaces,
                            enable_ai=enable_live_context,
                            on_ai_ready=_on_ai_ready,
                        ),
                        dm,
                    )
                    live_cache["universe"] = ub
                cal_payload = cal_store.build_payload(workspaces)
                active_bid = (qs.get("active") or [""])[0].strip()
                brief = build_overnight_briefing(
                    workspaces,
                    universe_board=ub,
                    calendar_payload=cal_payload,
                    checked_decisions=progress_store.get_checked(),
                    active_bubble_id=active_bid,
                    enable_ai=enable_live_context,
                    on_ai_ready=_on_ai_ready,
                    temp_cadence=prefs_store.get().get("temp_cadence"),
                )
                brief = filter_briefing_dismissed_threads(brief, dm)
                self._send_json(brief)
                return

            if path == "/api/dispatch-status":
                self._send_json(
                    {
                        "ok": True,
                        "ax_trusted": is_accessibility_trusted(),
                        "jobs": list_dispatch_jobs(),
                        "editors": list_available_editors(),
                    }
                )
                return

            if path == "/api/browser/status":
                ch = (qs.get("channel") or [""])[0].strip().lower() or None
                self._send_json(browser_bridge.get_status(ch))
                return

            if path == "/api/browser/human-yield":
                hy = browser_bridge.get_human_yield()
                self._send_json({"ok": True, "active": bool(hy), "human_yield": hy})
                return

            if path == "/api/browser/agent-script":
                self._send_bytes(BROWSER_AGENT_JS.encode("utf-8"), "application/javascript; charset=utf-8")
                return

            if path == "/api/agents/status":
                self._send_json(get_agent_connect_status())
                return

            if path == "/api/onboarding/status":
                cur_prefs = prefs_store.get_readonly()
                refresh_ol = (qs.get("refresh_ollama") or [""])[0].strip() in ("1", "true")
                try:
                    c_profiles = list_local_chrome_profiles()
                except Exception:
                    c_profiles = []
                browser_labels = sorted(
                    {
                        str(p.get("browser_label") or p.get("browser_id") or "").strip()
                        for p in c_profiles
                        if str(p.get("browser_label") or p.get("browser_id") or "").strip()
                    }
                )
                home_dir = Path.home().resolve()
                ws_list: list[str] = []
                for raw_ws in _collect_all_workspaces(store, live_cache)[:8]:
                    try:
                        rel_ws = Path(raw_ws).resolve().relative_to(home_dir)
                        ws_list.append(f"~/{rel_ws.as_posix()}")
                    except Exception:
                        ws_list.append(str(raw_ws))
                if not ws_list and (home_dir / "repos").is_dir():
                    ws_list.append("~/repos")
                self._send_json(
                    {
                        "ok": True,
                        "onboarding_completed": bool(cur_prefs.get("onboarding_completed", False)),
                        "onboarding_version": int(cur_prefs.get("onboarding_version", 1)),
                        "accessibility_trusted": bool(is_accessibility_trusted()),
                        "has_onboarding_clip": (web_dir / "assets" / "onboarding.mp4").is_file(),
                        "agents": get_agent_connect_status(),
                        "editors": list_available_editors(),
                        "chrome_profiles_count": len(c_profiles),
                        "chrome_browsers": browser_labels,
                        "workspaces": ws_list,
                        "ai": get_public_ai_config_snapshot(refresh_ollama=refresh_ol),
                    }
                )
                return

            if path == "/api/browser/chrome-profiles":
                self._send_json({"ok": True, "profiles": list_local_chrome_profiles()})
                return

            if path == "/api/browser/external-browsers":
                cur_prefs = prefs_store.get()
                pref_id = str(cur_prefs.get("preferred_external_browser") or "auto")
                info = resolve_external_browser(pref_id)
                self._send_json({"ok": True, **info})
                return

            if path == "/api/browser/adblock":
                self._send_json(adblock_engine.get_adblock_status())
                return

            if path == "/api/browser/history":
                try:
                    lim = int((qs.get("limit") or ["250"])[0] or "250")
                except ValueError:
                    lim = 250
                self._send_json({"ok": True, "history": history_store.list_entries(limit=max(1, min(500, lim)))})
                return

            if path == "/api/browser/context":
                ch = (qs.get("channel") or ["web"])[0].strip().lower() or "web"
                res = browser_bridge.execute_command(ch, "read", {}, hub.broadcast, timeout=2.5)
                self._send_json(res, 200 if res.get("ok") else 404)
                return

            if path == "/api/browser/snapshot":
                ch = (qs.get("channel") or ["dev"])[0].strip().lower() or "dev"
                lim = int((qs.get("limit") or ["90"])[0] or "90")
                res = browser_bridge.execute_command(ch, "snapshot", {"limit": lim}, hub.broadcast, timeout=2.5)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            if path.startswith("/api/reply-attachments/file/"):
                fname = unquote(path[len("/api/reply-attachments/file/"):]).strip()
                hit = resolve_staged_reply_image(fname)
                if not hit:
                    self._send_json({"error": "attachment not found"}, 404)
                    return
                target_file, mime_type = hit
                try:
                    data_bytes = target_file.read_bytes()
                except OSError:
                    self._send_json({"error": "attachment unreadable"}, 404)
                    return
                self._send_bytes(data_bytes, mime_type, cache="private, max-age=3600")
                return

            if path == "/api/doc":
                bid = (qs.get("board") or [""])[0].strip() or store.default_board_id()
                rel = (qs.get("path") or [""])[0].strip()
                req_root = (qs.get("root") or [""])[0].strip()
                if not rel:
                    self._send_json({"error": "missing path"}, 400)
                    return
                try:
                    ws = _board_workspace(bid, req_root)
                    self._send_json(_read_workspace_doc(ws, rel))
                except PermissionError:
                    self._send_json({"error": "forbidden path"}, 403)
                except (FileNotFoundError, ValueError):
                    self._send_json({"error": "doc not found"}, 404)
                return

            if path == "/api/events":
                raw_ev_filter = (qs.get("events") or [""])[0].strip()
                ev_filter = {e.strip() for e in raw_ev_filter.split(",") if e.strip()} if raw_ev_filter else None
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                q = hub.subscribe(allowed_events=ev_filter)
                try:
                    hello = f"event: hello\ndata: {json.dumps({'ok': True, 'boot_id': boot_id})}\n\n"
                    self.wfile.write(hello.encode("utf-8"))
                    self.wfile.flush()
                    while not stop_event.is_set():
                        try:
                            msg = q.get(timeout=15.0)
                            if msg is None:
                                break
                            self.wfile.write(msg.encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            ping_evt = f"event: ping\ndata: {json.dumps({'ts': int(time.time())})}\n\n"
                            self.wfile.write(ping_evt.encode("utf-8"))
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    hub.unsubscribe(q)
                return

            self._send_json({"error": "not found"}, 404)

        def _handle_reveal_file(self, body: dict[str, Any]) -> None:
            raw_rel = str(body.get("path") or "").strip()
            req_root = str(body.get("root") or "").strip()
            page_dir = str(body.get("page_dir") or "").strip().strip("/")
            open_folder = bool(body.get("open_folder")) or str(body.get("mode") or "").strip().lower() == "open_folder"
            dry_run = bool(body.get("dry_run"))
            if not raw_rel and req_root:
                raw_rel = "."
            if not raw_rel:
                self._send_json({"ok": False, "error": "missing path"}, 400)
                return

            # Normalize file://, /preview-file/<repo>/<rel>, or /api/media?path=... URLs transparently
            rel = raw_rel
            if rel.lower().startswith("file://"):
                rel = unquote(urlparse(rel).path)
            elif rel.startswith("/preview-file/") or "/preview-file/" in rel:
                pf_part = unquote(urlparse(rel).path)
                if pf_part.startswith("/preview-file/"):
                    rest_pf = pf_part[len("/preview-file/"):].lstrip("/")
                    if "/" in rest_pf:
                        pf_repo, pf_rel = rest_pf.split("/", 1)
                        if not req_root:
                            req_root = pf_repo
                        rel = pf_rel
            elif "/api/media" in rel and "?" in rel:
                mq = parse_qs(urlparse(rel).query)
                if mq.get("path"):
                    rel = mq["path"][0]
                if not req_root and mq.get("root"):
                    req_root = mq["root"][0]

            # Strip optional line/anchor suffix like #L10-L20 or :42
            rel = unquote(rel.split("?", 1)[0])
            rel = re.sub(r"(?:#L\d+(?:-L?\d+)?|:\d+(?:-\d+)?)$", "", rel).strip()
            if not rel:
                self._send_json({"ok": False, "error": "missing path"}, 400)
                return

            allowed = _collect_all_allowed_roots(store, live_cache)
            allowed_paths: list[Path] = []
            for r in allowed:
                try:
                    rp = Path(r).resolve()
                    if rp not in allowed_paths:
                        allowed_paths.append(rp)
                except OSError:
                    continue

            def _matching_owner_root(p: Path) -> Path | None:
                best: Path | None = None
                for rp in allowed_paths:
                    if p == rp or p.is_relative_to(rp):
                        if best is None or len(str(rp)) > len(str(best)):
                            best = rp
                if best is not None:
                    return best
                if p.is_relative_to(_AGY_BRAIN_ROOT) and p != _AGY_BRAIN_ROOT:
                    parts = p.relative_to(_AGY_BRAIN_ROOT).parts
                    if parts:
                        return (_AGY_BRAIN_ROOT / parts[0]).resolve()
                return None

            def _is_safe_reveal_target(p: Path) -> bool:
                owner = _matching_owner_root(p)
                if owner is None:
                    return False
                if p == owner:
                    return not owner.is_relative_to(_AGY_BRAIN_ROOT)
                return not _is_sensitive_served_file(p, owner)

            target: Path | None = None
            cand_path = Path(rel).expanduser()
            if cand_path.is_absolute():
                try:
                    resolved = cand_path.resolve()
                    if resolved.exists():
                        if not _is_safe_reveal_target(resolved):
                            self._send_json({"ok": False, "error": "forbidden path"}, 403)
                            return
                        target = resolved
                except OSError:
                    pass
            else:
                clean_rel = "." if rel in (".", "./") else rel.removeprefix("./").lstrip("/")
                roots_order: list[Path] = []
                if req_root:
                    try:
                        rr_cand = Path(req_root).expanduser()
                        if rr_cand.is_absolute():
                            rr = rr_cand.resolve()
                            if rr.is_dir() and _matching_owner_root(rr) is not None:
                                roots_order.append(rr)
                        else:
                            for rp in allowed_paths:
                                if rp.name == req_root and rp.is_dir() and rp not in roots_order:
                                    roots_order.append(rp)
                    except OSError:
                        pass
                for rp in allowed_paths:
                    if rp.is_dir() and rp not in roots_order:
                        roots_order.append(rp)

                rel_candidates = [clean_rel]
                if page_dir and clean_rel != "." and not clean_rel.startswith(f"{page_dir}/"):
                    # Support HTML page-relative paths like "./marks/logo.svg" inside "brand/index.html"
                    rel_candidates = [f"{page_dir}/{clean_rel}", clean_rel]

                blocked_hit = False
                for rp in roots_order:
                    for rc in rel_candidates:
                        try:
                            resolved = rp if rc == "." else (rp / rc).resolve()
                            if resolved.exists() and (resolved == rp or resolved.is_relative_to(rp)):
                                if not _is_safe_reveal_target(resolved):
                                    blocked_hit = True
                                    continue
                                target = resolved
                                break
                        except OSError:
                            pass
                    if target is not None:
                        break

                # If still not found and bare filename (e.g. "cuts.json"), check common top subdirs inside preferred roots
                if target is None and "/" not in clean_rel and clean_rel != ".":
                    for rp in roots_order[:3]:
                        for sub in (
                            "brand",
                            "brand/marks",
                            "brand/web",
                            "brand/app-icons",
                            "brand/svg",
                            "brand/png",
                            "brand/social",
                            "brand/x/rebrand",
                            "brand/x/classic",
                            "site/brand",
                            "site/assets/clips",
                            "site/assets/real",
                            "scripts",
                            "docs/superpowers/reports",
                            "docs",
                            "site",
                            "web",
                            "landing/public/brand",
                            "landing/public/media",
                            "mindboard",
                            "macos",
                        ):
                            try:
                                resolved = (rp / sub / clean_rel).resolve()
                                if resolved.exists() and resolved.is_relative_to(rp) and _is_safe_reveal_target(resolved):
                                    target = resolved
                                    break
                            except OSError:
                                pass
                        if target is not None:
                            break
                if target is None and blocked_hit:
                    self._send_json({"ok": False, "error": "forbidden path"}, 403)
                    return

            if target is None or not target.exists():
                self._send_json({"ok": False, "error": f"file not found: {raw_rel}"}, 404)
                return

            # Prefer the real project Finder mirror if an Antigravity brain file was already synced to docs/superpowers/reports/
            if target.is_relative_to(_AGY_BRAIN_ROOT) and target.is_file():
                for rp in allowed_paths:
                    if rp.is_relative_to(_AGY_BRAIN_ROOT):
                        continue
                    mirrored = (rp / "docs" / "superpowers" / "reports" / target.name).resolve()
                    if mirrored.is_file():
                        target = mirrored
                        break

            folder_path = target if target.is_dir() else target.parent
            try:
                if not dry_run:
                    _reveal_in_macos_finder(target, open_folder=open_folder)
                self._send_json(
                    {
                        "ok": True,
                        "path": str(target),
                        "folder": str(folder_path),
                        "is_dir": target.is_dir(),
                        "opened_folder": bool(open_folder),
                    }
                )
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 500)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            on_preview_srv = bool(getattr(self.server, "is_preview_server", False))
            is_preview_unauthed = on_preview_srv and (
                parsed.path.startswith("/_preview/") or parsed.path == "/preview-file/__reveal__"
            )
            allow_raw = parsed.path in ("/api/voice/transcribe", "/api/reply-attachments/upload") or parsed.path.startswith("/_preview/")
            if not self._check_request_security(require_token=not is_preview_unauthed, allow_raw_body=allow_raw):
                return
            if self._proxy_localhost_preview("POST"):
                return
            if on_preview_srv and parsed.path != "/preview-file/__reveal__":
                self._send_json({"error": "preview server serves only isolated previews"}, 403)
                return
            qs = parse_qs(parsed.query)
            length = int(self.headers.get("Content-Length") or "0")

            if on_preview_srv and parsed.path == "/preview-file/__reveal__":
                raw_rev = self.rfile.read(min(length, 65_536))
                try:
                    rev_body = json.loads(raw_rev.decode("utf-8") or "{}")
                except json.JSONDecodeError:
                    self._send_json({"ok": False, "error": "invalid json"}, 400)
                    return
                if not isinstance(rev_body, dict):
                    self._send_json({"ok": False, "error": "invalid json"}, 400)
                    return
                self._handle_reveal_file(rev_body)
                return

            # Binary/large audio upload path for BYOK Voice STT (OpenAI Whisper / Groq / Deepgram / Custom)
            if parsed.path == "/api/voice/transcribe":
                raw_payload = self.rfile.read(min(length, 12_000_000))
                ctype = str(self.headers.get("Content-Type") or "").lower()
                audio_bytes = b""
                mime_type = "audio/webm"
                filename = "voice.webm"
                if "application/json" in ctype:
                    try:
                        jbody = json.loads(raw_payload.decode("utf-8") or "{}")
                        b64_str = str(jbody.get("audio_b64") or "").strip()
                        if "," in b64_str and b64_str.startswith("data:"):
                            b64_str = b64_str.split(",", 1)[1]
                        audio_bytes = base64.b64decode(b64_str) if b64_str else b""
                        mime_type = str(jbody.get("mime_type") or "audio/webm").strip()
                        filename = str(jbody.get("filename") or "voice.webm").strip()
                    except Exception:
                        self._send_json({"ok": False, "error": "invalid audio json"}, 400)
                        return
                else:
                    audio_bytes = raw_payload
                    mime_type = (ctype.split(";", 1)[0].strip() or "audio/webm")
                    ext = "wav" if "wav" in mime_type else ("mp4" if "mp4" in mime_type or "m4a" in mime_type else ("ogg" if "ogg" in mime_type else "webm"))
                    filename = f"voice.{ext}"
                res = transcribe_voice_audio(audio_bytes, mime_type=mime_type, filename=filename)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            max_json_body = (
                45_000_000
                if parsed.path in ("/api/reply-attachments/stage", "/api/reply-chat", "/api/new-chat")
                else 2_000_000
            )
            raw = self.rfile.read(min(length, max_json_body))
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                self._send_json({"error": "invalid json"}, 400)
                return

            if parsed.path == "/api/reply-attachments/stage":
                raw_imgs = body.get("images") if isinstance(body.get("images"), list) else []
                staged = stage_reply_images(raw_imgs)
                self._send_json({"ok": True, "images": staged}, 200)
                return

            if parsed.path == "/api/reply-attachments/pick":
                res = pick_reply_images_macos()
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            if parsed.path == "/api/ai-config/test":
                pid = str(body.get("provider") or "").strip().lower()
                override = body.get("override") if isinstance(body.get("override"), dict) else {}
                res = test_ai_provider(pid, override=override)
                self._send_json(res, 200)
                return

            if parsed.path == "/api/voice/dictation-arm":
                active = bool(body.get("active", True))
                ttl_s = max(5.0, min(90.0, float(body.get("ttl_s") or 45.0)))
                live_cache["voice_dictation_arm_until"] = (time.time() + ttl_s) if active else 0.0
                self._send_json({"ok": True, "active": active}, 200)
                return

            if parsed.path == "/api/voice/speak":
                text = str(body.get("text") or "").strip()
                try:
                    audio_bytes, content_type, used_prov = synthesize_voice_tts(text)
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(audio_bytes)))
                    self.send_header("X-Voice-Provider", used_prov)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(audio_bytes)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if parsed.path == "/api/automations/propose":
                try:
                    card = automations_store.propose(body if isinstance(body, dict) else {})
                    snap = automations_store.snapshot()
                    hub.broadcast("automations_updated", snap)
                    self._send_json({"ok": True, "item": card, "counts": snap.get("counts")})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if parsed.path == "/api/automations/heartbeat":
                try:
                    rec = automations_store.heartbeat(body if isinstance(body, dict) else {})
                    snap = automations_store.snapshot()
                    hub.broadcast("automations_updated", snap)
                    self._send_json({"ok": True, "run": rec, "counts": snap.get("counts")})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if parsed.path == "/api/automations/action":
                item_id = str(body.get("id") or "").strip()
                act = str(body.get("action") or "").strip().lower()
                if not act:
                    self._send_json({"ok": False, "error": "action is required"}, 400)
                    return
                try:
                    if act == "set_mode":
                        settings = automations_store.update_settings({"default_approve_mode": body.get("mode")})
                        snap = automations_store.snapshot()
                        hub.broadcast("automations_updated", snap)
                        self._send_json({"ok": True, "settings": settings, "snapshot": snap})
                        return

                    if act == "rebalance_cadence":
                        start_now = bool(body.get("start_first_now", True))
                        reb = automations_store.rebalance_scheduled_cadence(start_first_now=start_now)
                        for iid in reb.get("immediate_ids") or []:
                            _run_automation_item_async(iid)
                        snap = automations_store.snapshot()
                        hub.broadcast("automations_updated", snap)
                        self._send_json({"ok": True, "rebalance": reb, "snapshot": snap})
                        return

                    if act == "approve_all":
                        mode = str(body.get("mode") or automations_store.get_settings().get("default_approve_mode") or "natural_cadence").lower()
                        snap_pre = automations_store.snapshot()
                        ready = [
                            it
                            for it in (snap_pre.get("items") or [])
                            if it.get("status") in ("pending_approval", "tweak_requested", "failed")
                            and not (isinstance(it.get("lint"), dict) and it["lint"].get("ok") is False)
                        ]
                        ready.sort(
                            key=lambda it: (
                                0 if ("v10" in str(it.get("id") or "").lower() and it.get("format") != "quote_tweet")
                                else (1 if "pinned" in str(it.get("id") or "").lower() else (2 if it.get("format") == "quote_tweet" else 3)),
                                0 if str(it.get("account") or "").lower() == "@sparemonitor" else 1,
                            )
                        )
                        approved_ids: list[str] = []
                        for it in ready:
                            iid = str(it.get("id") or "")
                            if mode == "now":
                                _run_automation_item_async(iid)
                            else:
                                slot = automations_store.compute_natural_cadence_slot(it)
                                if slot is None:
                                    _run_automation_item_async(iid)
                                else:
                                    automations_store.update_item(
                                        iid,
                                        {
                                            "status": "scheduled",
                                            "scheduled_at": slot.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                            "last_error": "",
                                        },
                                    )
                            approved_ids.append(iid)
                        snap = automations_store.snapshot()
                        hub.broadcast("automations_updated", snap)
                        self._send_json({"ok": True, "approved_ids": approved_ids, "snapshot": snap})
                        return

                    if not item_id:
                        self._send_json({"ok": False, "error": "id is required"}, 400)
                        return
                    if act == "delete":
                        removed = automations_store.delete_item(item_id)
                        snap = automations_store.snapshot()
                        hub.broadcast("automations_updated", snap)
                        self._send_json({"ok": removed, "snapshot": snap})
                        return
                    cur = automations_store.get_item(item_id)
                    if cur is None:
                        self._send_json({"ok": False, "error": f"item '{item_id}' not found"}, 404)
                        return
                    edit_patch: dict[str, Any] = {}
                    for fld in ("subject", "body", "reply"):
                        if fld in body and isinstance(body.get(fld), str):
                            edit_patch[fld] = str(body.get(fld) or "").strip()
                    if act == "edit":
                        updated = automations_store.update_item(item_id, edit_patch)
                    elif act == "approve":
                        lint_info = cur.get("lint") if isinstance(cur.get("lint"), dict) else {}
                        if lint_info.get("ok") is False:
                            errs = lint_info.get("errors") or ["Pre-flight checks failed"]
                            self._send_json({"ok": False, "error": "; ".join(str(e) for e in errs)}, 400)
                            return
                        if edit_patch:
                            cur = automations_store.update_item(item_id, edit_patch)
                        mode = str(body.get("mode") or automations_store.get_settings().get("default_approve_mode") or "natural_cadence").lower()
                        if mode == "now":
                            _run_automation_item_async(item_id)
                            updated = automations_store.get_item(item_id) or cur
                        else:
                            slot = automations_store.compute_natural_cadence_slot(cur)
                            if slot is None:
                                _run_automation_item_async(item_id)
                                updated = automations_store.get_item(item_id) or cur
                            else:
                                updated = automations_store.update_item(
                                    item_id,
                                    {
                                        "status": "scheduled",
                                        "scheduled_at": slot.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                        "last_error": "",
                                    },
                                )
                    elif act == "approve_now":
                        lint_info = cur.get("lint") if isinstance(cur.get("lint"), dict) else {}
                        if lint_info.get("ok") is False:
                            errs = lint_info.get("errors") or ["Pre-flight checks failed"]
                            self._send_json({"ok": False, "error": "; ".join(str(e) for e in errs)}, 400)
                            return
                        if edit_patch:
                            automations_store.update_item(item_id, edit_patch)
                        _run_automation_item_async(item_id)
                        updated = automations_store.get_item(item_id) or cur
                    elif act == "schedule":
                        sched_at = str(body.get("scheduled_at") or "").strip()
                        if not sched_at:
                            self._send_json({"ok": False, "error": "scheduled_at ISO timestamp required"}, 400)
                            return
                        lint_info = cur.get("lint") if isinstance(cur.get("lint"), dict) else {}
                        if lint_info.get("ok") is False:
                            errs = lint_info.get("errors") or ["Pre-flight checks failed"]
                            self._send_json({"ok": False, "error": "; ".join(str(e) for e in errs)}, 400)
                            return
                        edit_patch.update({"status": "scheduled", "scheduled_at": sched_at, "last_error": ""})
                        updated = automations_store.update_item(item_id, edit_patch)
                    elif act == "tweak":
                        note = str(body.get("note") or body.get("tweak_note") or "").strip()
                        edit_patch.update({"status": "tweak_requested", "tweak_note": note})
                        updated = automations_store.update_item(item_id, edit_patch)
                    elif act == "skip":
                        edit_patch.update({"status": "skipped", "scheduled_at": ""})
                        updated = automations_store.update_item(item_id, edit_patch)
                    elif act == "reopen":
                        edit_patch.update({"status": "pending_approval", "scheduled_at": "", "last_error": ""})
                        updated = automations_store.update_item(item_id, edit_patch)
                    else:
                        self._send_json({"ok": False, "error": f"Unknown action: {act}"}, 400)
                        return
                    snap = automations_store.snapshot()
                    hub.broadcast("automations_updated", snap)
                    self._send_json({"ok": True, "item": updated, "snapshot": snap})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if parsed.path == "/api/briefing/check":
                item_id = str(body.get("id") or "").strip()
                if not item_id:
                    self._send_json({"error": "id required"}, 400)
                    return
                try:
                    done_val = bool(body.get("done", True))
                    checked = progress_store.set_checked(
                        item_id,
                        done_val,
                        text=str(body.get("text") or ""),
                        project=str(body.get("project") or ""),
                        bubble_id=str(body.get("bubble_id") or ""),
                    )
                    workspaces = _collect_all_workspaces(store, live_cache)
                    ub = live_cache.get("universe")
                    if not isinstance(ub, dict):
                        ub = build_universe_board(workspaces, enable_ai=enable_live_context, on_ai_ready=_on_ai_ready)
                        live_cache["universe"] = ub
                    cal_payload = cal_store.build_payload(workspaces)
                    brief = build_overnight_briefing(
                        workspaces,
                        universe_board=ub,
                        calendar_payload=cal_payload,
                        checked_decisions=checked,
                        active_bubble_id=str(body.get("active_bubble_id") or ""),
                        enable_ai=enable_live_context,
                        trigger_ai_async=False,
                        temp_cadence=prefs_store.get().get("temp_cadence"),
                    )
                    brief = filter_briefing_dismissed_threads(brief, _dismissed_map())
                    hub.broadcast("briefing_updated", {"id": item_id, "done": done_val, "at": now_iso()})
                    self._send_json({"ok": True, "briefing": brief})
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                return

            if parsed.path == "/api/threads/dismiss":
                try:
                    bid = str(body.get("bubble_id") or "").strip()
                    sid = str(body.get("session_id") or "").strip()
                    source = str(body.get("source") or "").strip().lower()
                    dismissed = bool(body.get("dismissed", True))
                    mt = float(body.get("mtime") or 0.0)
                    if sid and (not bid or bid in ("active-chat", "surrounding-hub", "waiting-chat") or bid.startswith(("turn-", "ai-locked-", "ai-next-"))):
                        bid = f"chat-{sid[:10]}"
                    keys = [k for k in (bid, sid) if k and k not in ("active-chat", "surrounding-hub", "waiting-chat")]
                    dt = prefs_store.set_thread_dismissed(keys, dismissed, mtime=mt)
                    live_cache.bump("dismissed")
                    workspaces = _collect_all_workspaces(store, live_cache)
                    raw_ub = build_universe_board(
                        workspaces,
                        enable_ai=enable_live_context,
                        on_ai_ready=_on_ai_ready,
                    )
                    ub = filter_board_dismissed_threads(raw_ub, dt)
                    live_cache["universe"] = ub
                    cal_payload = cal_store.build_payload(workspaces)
                    brief = build_overnight_briefing(
                        workspaces,
                        universe_board=ub,
                        calendar_payload=cal_payload,
                        checked_decisions=progress_store.get_checked(),
                        active_bubble_id=str(body.get("active_bubble_id") or ""),
                        enable_ai=enable_live_context,
                        trigger_ai_async=False,
                        temp_cadence=prefs_store.get().get("temp_cadence"),
                    )
                    brief = filter_briefing_dismissed_threads(brief, dt)
                    hub.broadcast("prefs", prefs_store.get())
                    hub.broadcast("board", ub)
                    hub.broadcast("briefing_updated", {"bubble_id": bid, "dismissed": dismissed, "at": now_iso()})
                    agy_sync_queued = False
                    if dismissed and source != "claude" and bool(prefs_store.get().get("sync_antigravity_read", True)):
                        sync_ids = [sid] if sid else ([bid] if bid else [])
                        if sync_ids:
                            def _on_agy_read_done(res: dict[str, Any]) -> None:
                                if isinstance(res, dict) and int(res.get("cleared_count") or 0) > 0:
                                    hub.broadcast("antigravity_read_synced", {**res, "at": now_iso()})
                            agy_sync_queued = queue_antigravity_read_sync(sync_ids, on_done=_on_agy_read_done)
                    self._send_json({
                        "ok": True,
                        "dismissed_threads": dt,
                        "briefing": brief,
                        "antigravity_read_sync_queued": agy_sync_queued,
                    })
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if parsed.path == "/api/threads/sync-antigravity-read":
                raw_ids = body.get("session_ids")
                if isinstance(raw_ids, list) and raw_ids:
                    target_ids = [str(x or "").strip() for x in raw_ids if str(x or "").strip()]
                else:
                    dm = _dismissed_map()
                    target_ids = list(dm.keys())
                res = sync_antigravity_read_indicators(target_ids)
                if int(res.get("cleared_count") or 0) > 0:
                    hub.broadcast("antigravity_read_synced", {**res, "at": now_iso()})
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            if parsed.path == "/api/calendar/items":
                try:
                    item = cal_store.add_item(
                        title=str(body.get("title") or ""),
                        start_date=str(body.get("start_date") or ""),
                        end_date=str(body.get("end_date") or ""),
                        kind=str(body.get("kind") or "event"),
                        project=str(body.get("project") or ""),
                        detail=str(body.get("detail") or ""),
                    )
                    payload = cal_store.build_payload(_collect_all_workspaces(store, live_cache), include_auto=False)
                    hub.broadcast("calendar", payload)
                    self._send_json({"ok": True, "item": item, "calendar": payload}, 201)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                return

            if parsed.path == "/api/bug-reports":
                try:
                    include_diag = body.get("include_diagnostics", True) is not False
                    send_remote = body.get("send_remote", True) is not False and bool(resolved_bug_endpoint)
                    report = bug_store.add_report(
                        description=str(body.get("description") or ""),
                        kind=str(body.get("kind") or "bug"),
                        area=str(body.get("area") or "general"),
                        contact=str(body.get("contact") or ""),
                        context=body.get("context") if isinstance(body.get("context"), dict) else None,
                        recent_errors=body.get("recent_errors") if isinstance(body.get("recent_errors"), list) else None,
                        include_diagnostics=include_diag,
                        delivery_status="queued" if send_remote else "local",
                    )
                    delivered = False
                    delivery_error = ""
                    if send_remote:
                        delivered, remote_id, delivery_error = submit_bug_report_remote(
                            report, resolved_bug_endpoint
                        )
                        updated = bug_store.mark_delivery(
                            report["id"],
                            delivered=delivered,
                            remote_id=remote_id,
                            error=delivery_error,
                        )
                        if updated:
                            report = updated
                    payload = bug_store.build_payload()
                    hub.broadcast("bug_reports", payload)
                    self._send_json(
                        {
                            "ok": True,
                            "delivered": delivered,
                            "delivery_status": report.get("delivery_status", "queued"),
                            "delivery_error": delivery_error,
                            "fallback_email": DEFAULT_BUG_EMAIL,
                            "report": report,
                            "bug_reports": payload,
                        },
                        201,
                    )
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                return

            if parsed.path.startswith("/api/bug-reports/") and parsed.path.endswith("/email"):
                report_id = parsed.path.removeprefix("/api/bug-reports/").removesuffix("/email").strip("/")
                existing = bug_store.get_report(report_id)
                if not existing:
                    self._send_json({"error": "Bug report not found"}, 404)
                    return
                mailto_url = build_bug_mailto_url(existing, to_email=DEFAULT_BUG_EMAIL)
                opened = False
                if body.get("open_app", True) is not False and sys.platform == "darwin":
                    try:
                        subprocess.Popen(
                            ["open", mailto_url],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        opened = True
                    except Exception:
                        opened = False
                self._send_json({"ok": True, "opened": opened, "mailto": mailto_url})
                return

            if parsed.path.startswith("/api/bug-reports/") and parsed.path.endswith("/send"):
                report_id = parsed.path.removeprefix("/api/bug-reports/").removesuffix("/send").strip("/")
                existing = bug_store.get_report(report_id)
                if not existing:
                    self._send_json({"error": "Bug report not found"}, 404)
                    return
                delivered, remote_id, delivery_error = submit_bug_report_remote(
                    existing, resolved_bug_endpoint or DEFAULT_BUG_INTAKE_URL
                )
                updated = bug_store.mark_delivery(
                    report_id,
                    delivered=delivered,
                    remote_id=remote_id,
                    error=delivery_error,
                ) or existing
                payload = bug_store.build_payload()
                hub.broadcast("bug_reports", payload)
                self._send_json(
                    {
                        "ok": True,
                        "delivered": delivered,
                        "delivery_status": updated.get("delivery_status", "queued"),
                        "delivery_error": delivery_error,
                        "fallback_email": DEFAULT_BUG_EMAIL,
                        "report": updated,
                        "bug_reports": payload,
                    }
                )
                return

            if parsed.path == "/api/pick-folder":
                if sys.platform != "darwin":
                    self._send_json({"ok": False, "error": "Native folder picker is only supported on macOS"}, 501)
                    return
                prompt_txt = str(body.get("prompt") or "Choose a project folder for SpareMonitor").strip()[:120]
                safe_prompt = prompt_txt.replace("\\", "\\\\").replace('"', '\\"')
                try:
                    proc = subprocess.run(
                        ["osascript", "-e", f'POSIX path of (choose folder with prompt "{safe_prompt}")'],
                        capture_output=True,
                        text=True,
                        timeout=120,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    self._send_json({"ok": False, "cancelled": True, "error": "Folder picker timed out"}, 408)
                    return
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 500)
                    return
                if proc.returncode != 0:
                    self._send_json({"ok": False, "cancelled": True}, 200)
                    return
                chosen = (proc.stdout or "").strip()
                if len(chosen) > 1:
                    chosen = chosen.rstrip("/")
                if not chosen:
                    self._send_json({"ok": False, "cancelled": True}, 200)
                    return
                chosen_path = Path(chosen).expanduser().resolve()
                safe_ok, safe_reason = is_safe_workspace_root(chosen_path)
                if not safe_ok:
                    self._send_json({"ok": False, "error": safe_reason}, 400)
                    return
                self._send_json({"ok": True, "path": str(chosen_path)}, 200)
                return

            if parsed.path == "/api/boards":
                title = str(body.get("title") or "").strip()
                if not title:
                    self._send_json({"error": "title required"}, 400)
                    return
                ws_root = str(body.get("workspace_root") or "").strip()
                auto_pop = bool(body.get("auto_populate_docs", bool(ws_root)))
                try:
                    created = store.create_board(
                        title,
                        subtitle=str(body.get("subtitle") or ""),
                        workspace_root=ws_root,
                        auto_populate_docs=auto_pop,
                    )
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                hub.broadcast("boards_changed", {"boards": _all_boards(store, live_cache, enable_live_context)})
                self._send_json({"ok": True, "board": created}, 201)
                return

            if parsed.path == "/api/doc":
                bid = (qs.get("board") or [""])[0].strip() or str(body.get("board_id") or "").strip() or "universe"
                rel = str(body.get("path") or "").strip()
                req_root = str(body.get("root") or "").strip()
                content = body.get("content")
                if not rel or not isinstance(content, str):
                    self._send_json({"error": "path and string content required"}, 400)
                    return
                try:
                    ws = _board_workspace(bid, req_root)
                    edit_src = str(body.get("source") or "mindboard_edit")
                    saved = write_workspace_doc(ws, rel, content, source=edit_src)
                    hub.broadcast(
                        "doc_updated",
                        {"board_id": bid, "path": saved["path"], "root": ws, "mtime": saved["mtime"], "at": now_iso()},
                    )
                    if bid == "universe":
                        ub = build_universe_board(
                            _collect_all_workspaces(store, live_cache),
                            enable_ai=True,
                            on_ai_ready=_on_ai_ready,
                        )
                        live_cache["universe"] = ub
                        hub.broadcast("board", ub)
                    elif bid == "docs" and ws:
                        db = build_startup_docs_board(Path(ws), board_id="docs", enable_ai=True, on_ai_ready=_on_ai_ready)
                        live_cache["docs_board"] = db
                        hub.broadcast("board", db)
                    elif bid not in ("live", "docs"):
                        try:
                            b_meta = store.read_board(bid)
                            if b_meta.get("auto_docs") and ws:
                                auto_b = build_startup_docs_board(Path(ws), board_id=bid)
                                if b_meta.get("title"):
                                    auto_b["title"] = b_meta["title"]
                                hub.broadcast("board", auto_b)
                        except Exception:
                            pass
                    self._send_json({"ok": True, **saved})
                except (FileNotFoundError, ValueError) as exc:
                    self._send_json({"error": str(exc)}, 400)
                return

            if parsed.path == "/api/enhance-prompt":
                draft = str(body.get("draft") or "").strip()
                session_id = str(body.get("session_id") or "").strip()
                bubble_title = str(body.get("bubble_title") or "").strip()
                repo_root = str(body.get("repo_root") or "").strip()
                viewing_context = str(body.get("viewing_context") or "").strip()
                if not draft:
                    self._send_json({"error": "draft required"}, 400)
                    return
                out = enhance_session_prompt_for_founder(
                    draft,
                    session_id=session_id,
                    bubble_title=bubble_title,
                    repo_root=repo_root,
                    viewing_context=viewing_context,
                )
                self._send_json(out, 200 if out.get("ok") else 400)
                return

            if parsed.path == "/api/handoff-thread":
                session_id = str(body.get("session_id") or "").strip()
                mode = str(body.get("mode") or "launch").strip().lower()
                custom_note = str(body.get("note") or "").strip()
                if not session_id:
                    self._send_json({"error": "session_id required"}, 400)
                    return
                built = build_thread_handoff_prompt(session_id, custom_note=custom_note)
                if not built.get("ok"):
                    self._send_json(built, 404)
                    return
                res = spawn_fresh_handoff_chat(
                    agent=str(built.get("agent") or "antigravity"),
                    prev_session_id=str(built.get("session_id") or session_id),
                    title=str(built.get("title") or "Previous thread"),
                    handoff_prompt=str(built.get("handoff_prompt") or ""),
                    repo_root=str(built.get("repo_root") or ""),
                    copy_only=(mode == "copy"),
                )
                self._send_json({**res, "title": built.get("title"), "agent": built.get("agent")}, 200 if res.get("ok") else 500)
                return

            if parsed.path == "/api/capture-preview":
                try:
                    rx = int(round(float(body.get("x", 0))))
                    ry = int(round(float(body.get("y", 0))))
                    rw = int(round(float(body.get("w", 0))))
                    rh = int(round(float(body.get("h", 0))))
                except (TypeError, ValueError):
                    self._send_json({"error": "invalid capture coordinates"}, 400)
                    return
                if rw < 40 or rh < 40:
                    self._send_json({"error": "capture region too small"}, 400)
                    return
                native_mac = bool(body.get("native_mac"))
                detached_role = str(body.get("detached_role") or "").strip()
                rel_x: int | None = None
                rel_y: int | None = None
                viewport_w = 0
                viewport_h = 0
                screen_y: int | None = None
                try:
                    if body.get("rel_x") is not None:
                        rel_x = int(round(float(body.get("rel_x"))))
                    if body.get("rel_y") is not None:
                        rel_y = int(round(float(body.get("rel_y"))))
                    if body.get("viewport_w") is not None:
                        viewport_w = int(round(float(body.get("viewport_w"))))
                    if body.get("viewport_h") is not None:
                        viewport_h = int(round(float(body.get("viewport_h"))))
                    if body.get("screen_y") is not None:
                        screen_y = int(round(float(body.get("screen_y"))))
                except (TypeError, ValueError):
                    pass
                out = capture_screen_region_to_clipboard(
                    rx,
                    ry,
                    rw,
                    rh,
                    native_mac=native_mac,
                    detached_role=detached_role,
                    rel_x=rel_x,
                    rel_y=rel_y,
                    viewport_w=viewport_w,
                    viewport_h=viewport_h,
                    screen_y=screen_y,
                )
                if not out.get("ok") and native_mac:
                    snap = browser_bridge.execute_command("web", "screenshot", {}, hub.broadcast, timeout=4.5)
                    snap_path = str(snap.get("path") or "").strip() if isinstance(snap, dict) else ""
                    if isinstance(snap, dict) and snap.get("ok") and snap_path and copy_png_file_to_clipboard(snap_path):
                        out = {"ok": True, "mode": "webview_snapshot", "path": snap_path}
                self._send_json(out, 200 if out.get("ok") else 500)
                return

            if parsed.path == "/api/focus-chat":
                agent = str(body.get("agent") or "").strip()
                session_id = str(body.get("session_id") or "").strip()
                chat_title = str(body.get("chat_title") or "").strip()
                raw_title = str(body.get("raw_title") or "").strip()
                repo_root = str(body.get("repo_root") or "").strip()
                out = focus_chat_in_editor(
                    agent=agent,
                    session_id=session_id,
                    chat_title=chat_title,
                    raw_title=raw_title,
                    repo_root=repo_root,
                )
                self._send_json(out, 200 if out.get("ok") else 400)
                return

            if parsed.path == "/api/reply-chat":
                message = str(body.get("message") or "").strip()
                agent = str(body.get("agent") or "").strip()
                session_id = str(body.get("session_id") or "").strip()
                chat_title = str(body.get("chat_title") or "").strip()
                raw_title = str(body.get("raw_title") or "").strip()
                repo_root = str(body.get("repo_root") or "").strip()
                auto_submit = bool(body.get("auto_submit", True))
                open_chat_in_env = bool(body.get("open_chat_in_env", False))
                baseline_turns = int(body.get("baseline_turns") or 0)

                raw_images: list[dict[str, Any]] = []
                if isinstance(body.get("images"), list):
                    for it in body["images"]:
                        if isinstance(it, dict):
                            raw_images.append(it)
                        elif isinstance(it, str) and it.strip():
                            raw_images.append({"path": it.strip()})
                if isinstance(body.get("image_paths"), list):
                    for p_str in body["image_paths"]:
                        if isinstance(p_str, str) and p_str.strip():
                            raw_images.append({"path": p_str.strip()})
                staged_imgs = stage_reply_images(raw_images) if raw_images else []
                staged_paths = [str(it["path"]) for it in staged_imgs if it.get("path")]

                if not message and not staged_paths:
                    self._send_json({"error": "Enter a message or drop an image"}, 400)
                    return
                if message and (open_chat_in_env or is_in_chat_walkthrough_prompt(message)):
                    _mark_walkthrough_in_chat(session_id, baseline_turns=baseline_turns)

                def _on_dispatch_done(job: Any) -> None:
                    try:
                        hub.broadcast(
                            "dispatch_done",
                            {
                                "job_id": job.job_id,
                                "agent": job.agent,
                                "chat_title": job.chat_title,
                                "status": job.status,
                                "detail": job.detail,
                                "error": job.error,
                                "at": now_iso(),
                            },
                        )
                    except Exception:
                        pass

                out = dispatch_chat_reply(
                    agent=agent,
                    message=message,
                    image_paths=staged_paths,
                    session_id=session_id,
                    chat_title=chat_title,
                    raw_title=raw_title,
                    repo_root=repo_root,
                    auto_submit=auto_submit,
                    open_chat_in_env=open_chat_in_env,
                    on_complete=_on_dispatch_done,
                )
                if out.get("ok") and session_id and message:
                    record_pending_dispatch_prompt(
                        session_id,
                        message,
                        baseline_turns=baseline_turns,
                    )
                    if enable_live_context:
                        try:
                            from mindboard.ai_engine import get_cached_thread_title

                            get_cached_thread_title(
                                session_id,
                                message,
                                repo_name=Path(repo_root).name if repo_root else "",
                                repo_root=repo_root,
                                source_turns=max(1, baseline_turns + 1),
                                trigger_async=True,
                                on_ready=_on_ai_ready,
                            )
                        except Exception:
                            pass
                    hub.broadcast("briefing_updated", {"at": now_iso(), "reason": "reply_dispatched"})
                self._send_json(out, 200 if out.get("ok") else 400)
                return

            if parsed.path == "/api/new-chat":
                agent = str(body.get("agent") or "antigravity").strip()
                repo_root = str(body.get("repo_root") or "").strip()
                message = str(body.get("message") or "").strip()
                auto_submit = bool(body.get("auto_submit", True))

                raw_images: list[dict[str, Any]] = []
                if isinstance(body.get("images"), list):
                    for it in body["images"]:
                        if isinstance(it, dict):
                            raw_images.append(it)
                        elif isinstance(it, str) and it.strip():
                            raw_images.append({"path": it.strip()})
                if isinstance(body.get("image_paths"), list):
                    for p_str in body["image_paths"]:
                        if isinstance(p_str, str) and p_str.strip():
                            raw_images.append({"path": p_str.strip()})
                staged_imgs = stage_reply_images(raw_images) if raw_images else []
                staged_paths = [str(it["path"]) for it in staged_imgs if it.get("path")]

                if not message and not staged_paths:
                    self._send_json({"ok": False, "error": "Enter a message or attach an image"}, 400)
                    return

                def _on_new_chat_done(job: Any) -> None:
                    try:
                        hub.broadcast(
                            "dispatch_done",
                            {
                                "job_id": job.job_id,
                                "agent": job.agent,
                                "chat_title": job.chat_title,
                                "status": job.status,
                                "detail": job.detail,
                                "error": job.error,
                                "at": now_iso(),
                            },
                        )
                    except Exception:
                        pass

                out = dispatch_new_chat(
                    agent=agent,
                    message=message,
                    image_paths=staged_paths,
                    repo_root=repo_root,
                    auto_submit=auto_submit,
                    on_complete=_on_new_chat_done,
                )
                self._send_json(out, 200 if out.get("ok") else 400)
                return

            if parsed.path == "/api/answer-question":
                agent = str(body.get("agent") or "antigravity").strip()
                session_id = str(body.get("session_id") or "").strip()
                chat_title = str(body.get("chat_title") or "").strip()
                raw_title = str(body.get("raw_title") or "").strip()
                repo_root = str(body.get("repo_root") or "").strip()
                answers = body.get("answers")
                if not isinstance(answers, list) or not answers:
                    self._send_json({"ok": False, "error": "answers list required"}, 400)
                    return

                def _on_qa_done(job: Any) -> None:
                    try:
                        hub.broadcast(
                            "dispatch_done",
                            {
                                "job_id": job.job_id,
                                "agent": job.agent,
                                "chat_title": job.chat_title,
                                "status": job.status,
                                "detail": job.detail,
                                "error": job.error,
                                "at": now_iso(),
                            },
                        )
                    except Exception:
                        pass

                out = dispatch_question_answer(
                    agent=agent,
                    answers=answers,
                    session_id=session_id,
                    chat_title=chat_title,
                    raw_title=raw_title,
                    repo_root=repo_root,
                    on_complete=_on_qa_done,
                )
                self._send_json(out, 200 if out.get("ok") else 400)
                return

            if parsed.path == "/api/ai-prompt":
                bid = (qs.get("board") or [""])[0].strip() or str(body.get("board_id") or "").strip() or "universe"
                prompt_text = str(body.get("prompt") or "").strip()
                if not prompt_text:
                    self._send_json({"error": "prompt required"}, 400)
                    return
                bubble_title = str(body.get("title") or "Selected Bubble")
                bubble_cat = str(body.get("category") or "doc")
                bubble_summary = str(body.get("summary") or "")
                doc_path = str(body.get("doc_path") or "").strip()
                doc_root = str(body.get("doc_root") or "").strip()
                related = body.get("related") if isinstance(body.get("related"), list) else []

                ws = ""
                doc_content = ""
                try:
                    ws = _board_workspace(bid, doc_root)
                    if doc_path and ws:
                        doc_content = _read_workspace_doc(ws, doc_path).get("content", "")
                except Exception:
                    pass

                try:
                    res = run_contextual_ai_prompt(
                        prompt_text,
                        bubble_title=bubble_title,
                        bubble_category=bubble_cat,
                        bubble_summary=bubble_summary,
                        doc_path=doc_path,
                        doc_content=doc_content,
                        related=related,
                        repo_root=ws,
                    )
                    applied = False
                    updated_md = res.get("updated_markdown") or ""
                    if updated_md.strip() and doc_path and doc_path.lower().endswith(".md") and ws:
                        saved = write_workspace_doc(ws, doc_path, updated_md, source="mindboard_ai")
                        applied = True
                        hub.broadcast(
                            "doc_updated",
                            {"board_id": bid, "path": saved["path"], "root": ws, "mtime": saved["mtime"], "at": now_iso()},
                        )
                        if bid == "universe":
                            ub = build_universe_board(
                                _collect_all_workspaces(store, live_cache),
                                enable_ai=True,
                                on_ai_ready=_on_ai_ready,
                            )
                            live_cache["universe"] = ub
                            hub.broadcast("board", ub)
                    self._send_json(
                        {
                            "ok": True,
                            "reply": res.get("reply") or "",
                            "applied": applied,
                            "previous_markdown": doc_content if applied else "",
                            "updated_markdown": updated_md if applied else "",
                            "provider": res.get("provider") or "",
                        }
                    )
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 500)
                return

            if parsed.path == "/api/voice-command":
                transcript = str(body.get("transcript") or body.get("text") or "").strip()
                bid = str(body.get("board_id") or "").strip() or "universe"
                arm_until = float(live_cache.get("voice_dictation_arm_until") or 0.0)
                if arm_until > time.time() and not body.get("dry_run"):
                    live_cache["voice_dictation_arm_until"] = 0.0
                    self._send_json(
                        {
                            "ok": True,
                            "action": "dictation_insert",
                            "transcript": transcript,
                            "text": transcript,
                            "label": "Dictated",
                            "board_id": bid,
                            "at": now_iso(),
                        },
                        200,
                    )
                    return
                target_board: dict[str, Any] | None = None
                if bid == "universe":
                    ub = live_cache.get("universe")
                    if not isinstance(ub, dict) or not ub.get("bubbles"):
                        ub = build_universe_board(
                            _collect_all_workspaces(store, live_cache),
                            enable_ai=False,
                        )
                        live_cache["universe"] = ub
                    target_board = ub
                elif bid == "docs":
                    target_board = live_cache.get("docs_board") if isinstance(live_cache.get("docs_board"), dict) else None
                elif bid == "live":
                    target_board = live_cache.get("board") if isinstance(live_cache.get("board"), dict) else None
                else:
                    try:
                        target_board = store.read_board(bid)
                    except FileNotFoundError:
                        target_board = live_cache.get("universe") if isinstance(live_cache.get("universe"), dict) else None

                res = resolve_voice_command(transcript, target_board or {})
                res["board_id"] = bid
                res["at"] = now_iso()
                if not body.get("dry_run") and os.environ.get("MINDBOARD_DEBUG") == "1":
                    print(
                        f"[voice] {transcript!r} -> action={res.get('action')} val={res.get('value')} ok={res.get('ok')} label={res.get('label')!r}",
                        file=sys.stderr,
                        flush=True,
                    )
                if res.get("ok") and not body.get("dry_run"):
                    hub.broadcast("voice_command", res)
                self._send_json(res, 200 if res.get("ok") else 200)
                return

            if parsed.path == "/api/reveal-file":
                self._handle_reveal_file(body if isinstance(body, dict) else {})
                return

            if parsed.path == "/api/ai-refresh":
                sid = str(body.get("session_id") or "").strip()
                scope = str(body.get("scope") or "summary").strip().lower()
                if scope not in {"summary", "future", "all"}:
                    scope = "summary"
                if sid:
                    clear_ai_cache_for_session(sid, scope=scope)
                if enable_live_context:
                    dm = _dismissed_map()
                    prev_uni = live_cache.get("universe")
                    uni = filter_board_dismissed_threads(
                        build_universe_board(
                            _collect_all_workspaces(store, live_cache),
                            enable_ai=True,
                            on_ai_ready=_on_ai_ready,
                        ),
                        dm,
                    )
                    live_cache["universe"] = uni
                    _broadcast_board_or_patch(hub, prev_uni, uni)
                    lb = filter_board_dismissed_threads(
                        build_live_context_board(enable_ai=True, on_ai_ready=_on_ai_ready),
                        dm,
                    )
                    live_cache["board"] = lb
                    hub.broadcast("board", lb)
                    self._send_json({"ok": True, "board": uni})
                    return
                self._send_json({"ok": True})
                return

            if parsed.path == "/api/sync-docs":
                bid = (qs.get("board") or [""])[0].strip() or str(body.get("board_id") or "").strip() or "universe"
                if bid == "universe":
                    ub = build_universe_board(
                        _collect_all_workspaces(store, live_cache),
                        enable_ai=True,
                        on_ai_ready=_on_ai_ready,
                    )
                    live_cache["universe"] = ub
                    hub.broadcast("board", ub)
                    self._send_json({"ok": True, "board_id": "universe", "added": len(ub.get("watched_docs") or []), "board": ub})
                    return
                if bid == "docs":
                    req_ws = str(body.get("workspace_root") or "").strip()
                    if req_ws:
                        try:
                            ws_cand = Path(req_ws).expanduser().resolve()
                        except OSError:
                            self._send_json({"error": "invalid workspace_root"}, 403)
                            return
                        allowed_roots = _collect_all_allowed_roots(store, live_cache)
                        safe_ok, _ = is_safe_workspace_root(ws_cand)
                        if str(ws_cand) not in allowed_roots or not safe_ok:
                            self._send_json({"error": "workspace_root outside allowed roots"}, 403)
                            return
                        ws = str(ws_cand)
                    else:
                        ws = _resolve_active_workspace(store, live_cache)
                    if not ws or not Path(ws).is_dir():
                        self._send_json({"error": "no active workspace found"}, 400)
                        return
                    db = build_startup_docs_board(Path(ws), board_id="docs")
                    live_cache["docs_board"] = db
                    hub.broadcast("board", db)
                    self._send_json({"ok": True, "board_id": "docs", "added": len(db.get("watched_docs") or []), "board": db})
                    return
                try:
                    b_meta = store.read_board(bid)
                    if b_meta.get("auto_docs") and b_meta.get("workspace_root") and Path(str(b_meta["workspace_root"])).is_dir():
                        auto_b = build_startup_docs_board(Path(str(b_meta["workspace_root"])), board_id=bid)
                        if b_meta.get("title"):
                            auto_b["title"] = b_meta["title"]
                        hub.broadcast("board", auto_b)
                        self._send_json({"ok": True, "board_id": bid, "added": len(auto_b.get("watched_docs") or []), "board": auto_b})
                        return
                    updated, added = store.sync_workspace_docs(bid)
                    hub.broadcast("board", updated)
                    self._send_json({"ok": True, "board_id": bid, "added": added, "board": updated})
                except (FileNotFoundError, ValueError) as exc:
                    self._send_json({"error": str(exc)}, 400)
                return

            if parsed.path == "/api/bubbles":
                bid = (
                    (qs.get("board") or [""])[0].strip()
                    or str(body.get("board_id") or "").strip()
                    or store.default_board_id()
                )
                # Allow popping/removing pinned web tabs directly from the unified universe canvas!
                if body.get("action") == "delete" and str(body.get("id") or "").startswith("webpin-"):
                    removed = pin_store.remove_pin(str(body.get("id") or ""))
                    if enable_live_context:
                        ub = build_universe_board(
                            _collect_all_workspaces(store, live_cache),
                            enable_ai=True,
                            on_ai_ready=_on_ai_ready,
                        )
                        live_cache["universe"] = ub
                        hub.broadcast("board", ub)
                    self._send_json({"ok": True, "removed": removed, "id": body.get("id")})
                    return
                # If user adds a spark while viewing a virtual live board, promote it onto the default curated board
                if bid in ("live", "docs", "universe"):
                    bid = store.default_board_id()
                try:
                    updated, bubble_id = store.mutate_bubble(bid, body)
                    self._send_json({"ok": True, "id": bubble_id, "board_id": bid, "board": updated})
                except (FileNotFoundError, ValueError) as exc:
                    self._send_json({"error": str(exc)}, 400)
                return

            if parsed.path == "/api/agents/connect":
                dry_run = bool(body.get("dry_run", False))
                uninstall = bool(body.get("uninstall", False))
                res = connect_all_agents(dry_run=dry_run, uninstall=uninstall)
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            if parsed.path == "/api/onboarding/open-privacy":
                pane = str(body.get("pane") or "").strip().lower()
                privacy_urls = {
                    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
                    "automation": "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation",
                    "microphone": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
                    "speech": "x-apple.systempreferences:com.apple.preference.security?Privacy_SpeechRecognition",
                    "files": "x-apple.systempreferences:com.apple.preference.security?Privacy_FilesAndFolders",
                }
                target_url = privacy_urls.get(pane)
                if not target_url:
                    self._send_json({"ok": False, "error": "invalid privacy pane"}, 400)
                    return
                opened = False
                if sys.platform == "darwin" and not bool(body.get("dry_run", False)):
                    try:
                        subprocess.Popen(
                            ["/usr/bin/open", target_url],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        opened = True
                    except OSError:
                        opened = False
                self._send_json(
                    {
                        "ok": True,
                        "pane": pane,
                        "opened": opened,
                        "accessibility_trusted": bool(is_accessibility_trusted()),
                    }
                )
                return

            if parsed.path == "/api/browser/adblock/refresh":
                force = bool(body.get("force", True))
                res = adblock_engine.refresh_easylist(force=force)
                self._send_json(res, 200 if res.get("ok") else 502)
                return

            if parsed.path == "/api/browser/mode":
                try:
                    raw_mode = body.get("mode")
                    raw_cd = body["confirm_destructive"] if "confirm_destructive" in body else None
                    if (raw_mode is None or not str(raw_mode).strip()) and raw_cd is None:
                        raise ValueError("Specify `mode` ('readonly'|'copilot'|'auto') and/or `confirm_destructive` (bool).")
                    next_state = browser_bridge.set_web_mode(
                        str(raw_mode) if raw_mode is not None else None,
                        confirm_destructive=bool(raw_cd) if raw_cd is not None else None,
                    )
                    prefs_store.update(
                        {
                            "browser_agent_mode": str(next_state.get("mode") or "copilot"),
                            "browser_confirm_destructive": bool(next_state.get("confirm_destructive", True)),
                        }
                    )
                    hub.broadcast("browser_state", {"channel": "web", "state": next_state, "at": now_iso()})
                    self._send_json({"ok": True, "channel": "web", "state": next_state})
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if parsed.path == "/api/browser/popout":
                req_browser = str(body.get("browser_id") or "").strip().lower()
                if body.get("save_preference") and req_browser:
                    updated_prefs = prefs_store.update({"preferred_external_browser": req_browser})
                    hub.broadcast("prefs", updated_prefs)
                if body.get("set_preferred_only"):
                    cur_pref = str(prefs_store.get().get("preferred_external_browser") or "auto")
                    info = resolve_external_browser(cur_pref)
                    self._send_json({"ok": True, **info})
                    return
                eff_pref = req_browser or str(prefs_store.get().get("preferred_external_browser") or "auto")
                res = popout_in_external_browser(
                    str(body.get("url") or ""),
                    browser_id=eff_pref,
                    pane_rect=body.get("pane_rect") if isinstance(body.get("pane_rect"), dict) else None,
                    window_metrics=body.get("window_metrics") if isinstance(body.get("window_metrics"), dict) else None,
                    dry_run=bool(body.get("dry_run")),
                )
                self._send_json(res, 200 if res.get("ok") else 400)
                return

            if parsed.path == "/api/browser/history":
                act = str(body.get("action") or "record").strip().lower()
                if act == "remove":
                    removed = history_store.remove(str(body.get("url") or ""))
                    self._send_json({"ok": True, "removed": removed})
                    return
                if act == "clear":
                    history_store.clear()
                    self._send_json({"ok": True})
                    return
                rec = history_store.record(
                    str(body.get("url") or ""),
                    str(body.get("title") or ""),
                    typed=bool(body.get("typed")),
                )
                self._send_json({"ok": True, "entry": rec})
                return

            if parsed.path == "/api/browser/sync":
                ch = str(body.get("channel") or "web").strip().lower()
                try:
                    st = browser_bridge.update_channel_state(ch, body)
                    sync_url = str(body.get("url") or "").strip()
                    if sync_url and not body.get("is_blank"):
                        history_store.record(sync_url, str(body.get("title") or ""), typed=False)
                    if body.get("broadcast"):
                        hub.broadcast("browser_state", {"channel": ch, "state": st, "at": now_iso()})
                    self._send_json({"ok": True, "channel": ch, "state": st})
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            if parsed.path == "/api/browser/cmd-result":
                cid = str(body.get("cmd_id") or "").strip()
                res_obj = body.get("result") if isinstance(body.get("result"), dict) else body
                matched = browser_bridge.complete_command(cid, res_obj)
                self._send_json({"ok": True, "matched": matched})
                return

            if parsed.path == "/api/browser/human-yield":
                hy_act = str(body.get("action") or "complete").strip().lower()
                hy_id = str(body.get("yield_id") or "").strip() or None
                hy_res = str(body.get("resolution") or "").strip()
                resolved = browser_bridge.resolve_human_yield(
                    hy_id,
                    action=hy_act,
                    resolution=hy_res,
                    broadcast_fn=hub.broadcast,
                )
                self._send_json(resolved, 200 if resolved.get("ok") else 409)
                return

            if parsed.path == "/api/browser/act":
                ch = str(body.get("channel") or "dev").strip().lower()
                act = str(body.get("action") or "snapshot").strip().lower()
                payload = {k: v for k, v in body.items() if k not in ("channel", "action", "user_initiated")}
                if act in ("open", "navigate", "new_tab") and payload.get("url"):
                    raw_u = str(payload["url"]).strip()
                    caller_ws = str(payload.pop("workspace_root", "") or "").strip()
                    srv_port = int(self.server.server_address[1]) or port or 8844
                    if raw_u.startswith(("/preview-file/", "/_preview/")):
                        payload["url"] = f"http://127.0.0.1:{srv_port}{raw_u}"
                    elif not re.match(r"^(?:https?://|about:|:\d{2,5}|(?:localhost|127\.0\.0\.1)(?::\d{2,5})?(?:/|$)|\d{4,5}(?:/|$))", raw_u, re.IGNORECASE):
                        is_file_scheme = raw_u.lower().startswith("file://")
                        file_candidate = raw_u[7:] if is_file_scheme else raw_u
                        clean_p = unquote(file_candidate.split("#", 1)[0].split("?", 1)[0]).strip()
                        suffix_q = file_candidate[len(file_candidate.split("#", 1)[0].split("?", 1)[0]):]
                        looks_like_local_path = (
                            is_file_scheme
                            or raw_u.startswith(("/", "~", "./", "../"))
                            or (bool(clean_p) and Path(clean_p).expanduser().is_file())
                        )
                        if clean_p:
                            allowed_set = {Path(r).resolve() for r in _collect_all_allowed_roots(store, live_cache) if Path(r).is_dir()}
                            allowed_roots: list[Path] = []
                            seen_roots: set[Path] = set()
                            priority_candidates = [caller_ws, _resolve_active_workspace(store, live_cache)] + [
                                str(b.get("workspace_root") or "") for b in store.list_boards()
                            ]
                            for cand_r in priority_candidates:
                                if not cand_r:
                                    continue
                                try:
                                    pr = Path(cand_r).expanduser().resolve()
                                    if pr in allowed_set and pr not in seen_roots:
                                        allowed_roots.append(pr)
                                        seen_roots.add(pr)
                                except OSError:
                                    pass
                            for pr in sorted(allowed_set):
                                if pr not in seen_roots:
                                    allowed_roots.append(pr)
                                    seen_roots.add(pr)
                            matched_file: Path | None = None
                            matched_root: Path | None = None
                            cp_obj = Path(clean_p).expanduser()
                            if cp_obj.is_absolute():
                                try:
                                    rp_abs = cp_obj.resolve()
                                    if rp_abs.is_file():
                                        for ar in allowed_roots:
                                            if rp_abs.is_relative_to(ar):
                                                matched_file, matched_root = rp_abs, ar
                                                break
                                        if not matched_file and rp_abs.is_relative_to(_AGY_BRAIN_ROOT):
                                            rel_parts = rp_abs.relative_to(_AGY_BRAIN_ROOT).parts
                                            if len(rel_parts) >= 2:
                                                cand_conv = _resolve_agy_brain_conv_dir(rel_parts[0])
                                                if cand_conv and rp_abs.is_relative_to(cand_conv):
                                                    matched_file, matched_root = rp_abs, cand_conv
                                except OSError:
                                    pass
                            else:
                                rel_trim = clean_p.lstrip("./")
                                for ar in allowed_roots:
                                    try:
                                        rp_rel = (ar / rel_trim).resolve()
                                        if rp_rel.is_file() and rp_rel.is_relative_to(ar):
                                            matched_file, matched_root = rp_rel, ar
                                            break
                                    except OSError:
                                        pass
                            if matched_file and matched_root:
                                if _is_sensitive_served_file(matched_file, matched_root):
                                    self._send_json({"ok": False, "error": "Sensitive local file is blocked"}, 403)
                                    return
                                rel_posix = matched_file.relative_to(matched_root).as_posix()
                                payload["url"] = f"http://127.0.0.1:{srv_port}/preview-file/{matched_root.name}/{rel_posix}{suffix_q}"
                            elif looks_like_local_path:
                                self._send_json({"ok": False, "error": "Local file path is outside allowed workspaces"}, 403)
                                return
                    history_store.record(str(payload.get("url") or raw_u), "", typed=False)
                req_timeout = float(body["timeout"]) if body.get("timeout") is not None else None
                res = browser_bridge.execute_command(ch, act, payload, hub.broadcast, timeout=req_timeout)
                status_code = 200 if res.get("ok") else (
                    403 if res.get("status") in ("readonly_blocked", "yield_to_human", "eval_blocked")
                    else (
                        409 if res.get("status") in ("human_cancelled", "stale_ref", "busy_awaiting_human", "browser_busy")
                        else 400
                    )
                )
                self._send_json(res, status_code)
                return

            if parsed.path == "/api/browser/pin":
                ch = str(body.get("channel") or "web").strip().lower()
                raw_url = str(body.get("url") or "").strip()
                raw_title = str(body.get("title") or "").strip()
                raw_summary = str(body.get("summary") or "").strip()
                raw_quote = str(body.get("quote") or "").strip()
                if not raw_url:
                    read_res = browser_bridge.execute_command(ch, "read", {}, hub.broadcast, timeout=2.0)
                    raw_url = str(read_res.get("url") or "").strip()
                    raw_title = raw_title or str(read_res.get("title") or "").strip()
                    raw_quote = raw_quote or str(read_res.get("selection") or "").strip()
                    md_txt = str(read_res.get("markdown") or "").strip()
                    if not raw_summary and md_txt:
                        paras = [ln.strip() for ln in md_txt.splitlines() if ln.strip() and not ln.strip().startswith("#")]
                        raw_summary = " ".join(paras[:2])[:420]
                if not raw_url:
                    self._send_json({"ok": False, "error": f"No active URL open in `{ch}` browser to pin."}, 400)
                    return
                ws_root = str(body.get("workspace_root") or "").strip() or _resolve_active_workspace(store, live_cache)
                parent_id = str(body.get("parent_id") or "").strip()
                try:
                    pin = pin_store.add_pin(
                        url=normalize_browser_url(raw_url),
                        title=raw_title,
                        summary=raw_summary,
                        quote=raw_quote,
                        workspace_root=ws_root,
                        parent_id=parent_id,
                        channel=ch,
                    )
                    target_bid = str(body.get("board_id") or "").strip()
                    if target_bid and target_bid not in ("universe", "live", "docs"):
                        try:
                            updated, _ = store.mutate_bubble(
                                target_bid,
                                {
                                    "action": "upsert",
                                    "parent_id": parent_id,
                                    "link_label": f"web · {pin['domain'][:16]}",
                                    "bubble": {
                                        "id": pin["id"],
                                        "title": pin["title"][:38],
                                        "subtitle": f"Web · {pin['domain']}",
                                        "category": "product",
                                        "status": "live",
                                        "size": "sm",
                                        "summary": pin["summary"],
                                        "quote": pin["quote"],
                                        "bullets": [pin["url"]],
                                        "external_url": pin["url"],
                                    },
                                },
                            )
                            hub.broadcast("board", updated)
                        except Exception:
                            pass
                    if enable_live_context:
                        ub = build_universe_board(
                            _collect_all_workspaces(store, live_cache),
                            enable_ai=True,
                            on_ai_ready=_on_ai_ready,
                        )
                        live_cache["universe"] = ub
                        hub.broadcast("board", ub)
                    self._send_json({"ok": True, "pin": pin})
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            self._send_json({"error": "not found"}, 404)

    class ReusableThreadingServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True
        block_on_close = False
        preview_server: ThreadingHTTPServer | None = None

        def shutdown(self) -> None:
            stop_event.set()
            hub.close_all()
            if self.preview_server is not None:
                try:
                    self.preview_server.shutdown()
                except Exception:
                    pass
            super().shutdown()

        def server_close(self) -> None:
            stop_event.set()
            hub.close_all()
            if self.preview_server is not None:
                try:
                    self.preview_server.server_close()
                except Exception:
                    pass
            super().server_close()

    server = ReusableThreadingServer((host, port), Handler)
    actual_port = int(server.server_address[1])
    server.auth_token = auth_token  # type: ignore[attr-defined]
    server.require_token = bool(require_token)  # type: ignore[attr-defined]
    server.is_preview_server = False  # type: ignore[attr-defined]
    server.main_port = actual_port  # type: ignore[attr-defined]
    server.preview_port = 0  # type: ignore[attr-defined]

    # Spin up dedicated origin-isolated loopback listener solely for untrusted /preview-file/* & /_preview/* HTML
    try:
        preview_srv = ReusableThreadingServer(("127.0.0.1", 0), Handler)
        preview_srv.auth_token = ""  # type: ignore[attr-defined]
        preview_srv.require_token = False  # type: ignore[attr-defined]
        preview_srv.is_preview_server = True  # type: ignore[attr-defined]
        preview_srv.main_port = actual_port  # type: ignore[attr-defined]
        preview_port_val = int(preview_srv.server_address[1])
        preview_srv.preview_port = preview_port_val  # type: ignore[attr-defined]
        server.preview_port = preview_port_val  # type: ignore[attr-defined]
        server.preview_server = preview_srv
        threading.Thread(
            target=preview_srv.serve_forever,
            daemon=True,
            name="sparemonitor-preview-origin",
        ).start()
    except OSError:
        pass

    if port != 0:
        try:
            write_token_file(auth_token)
            write_server_info(
                port=actual_port,
                preview_port=int(getattr(server, "preview_port", 0) or 0),
                boot_id=boot_id,
            )
        except OSError:
            pass
    return server, store, hub, stop_event
