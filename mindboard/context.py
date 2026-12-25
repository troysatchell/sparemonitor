"""Ambient context engine: scans active & surrounding AI chats + local repo brain.

Reads documented local session transcripts (Antigravity brain logs + Claude Code
project transcripts) and active git/markdown repo metadata to synthesize a live
spatial bubble graph with rich, scannable chat digests (zero API calls, 100% local).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from mindboard.ai_engine import (
    detect_provider,
    distill_prompt_to_topic_title,
    enhance_founder_prompt,
    get_cached_chat_summary,
    get_cached_constellation_summary,
    get_cached_human_brief,
    get_cached_overnight_brief,
    get_cached_thread_future,
    get_cached_thread_title,
    get_cached_turn_brief,
    looks_like_raw_prompt_title,
    synthesize_active_turn_fused,
)
from mindboard.docs_engine import (
    DocSummary,
    _brand_for_workspace,
    _kw_in_text,
    detect_workspace_kind,
    get_workspace_meta_cached,
    scan_startup_docs,
)
from mindboard.paths import get_state_file, is_safe_workspace_root

CHAT_ACTIVE_TTL_SECONDS = 3600  # 1 hour: chats untouched for >1h are expired/dead, never active threads
PAST_THREAD_RETENTION_SECONDS = 180  # 3 minutes: expired/cleared threads disappear from Active Threads after 3m

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
SYSTEM_XML_BLOCK_RE = re.compile(
    r"<(?:system-reminder|local-command-[a-z-]+|command-[a-z-]+|ide_[a-z_]+|ADDITIONAL_METADATA|CONTEXT_SUMMARY|SYSTEM_MESSAGE)[^>]*>.*?</(?:system-reminder|local-command-[a-z-]+|command-[a-z-]+|ide_[a-z_]+|ADDITIONAL_METADATA|CONTEXT_SUMMARY|SYSTEM_MESSAGE)>",
    re.DOTALL | re.IGNORECASE,
)
SYSTEM_XML_TAG_RE = re.compile(
    r"</?(?:system-reminder|local-command-[a-z-]+|command-[a-z-]+|ide_[a-z_]+|USER_REQUEST|ADDITIONAL_METADATA|CONTEXT_SUMMARY|SYSTEM_MESSAGE|agent-embed)[^>]*>",
    re.IGNORECASE,
)
DANGLING_TITLE_WORDS = {
    "a", "an", "the", "to", "of", "in", "on", "at", "for", "with", "into",
    "from", "by", "as", "and", "or", "but", "that", "which", "what", "who",
    "i", "we", "you", "my", "our", "your", "is", "are", "was", "were", "be",
    "this", "these", "those", "it", "its", "so", "if", "when", "about",
}
REPO_PATH_RE = re.compile(r"(/(?:Users|home|tmp|var/folders|private/var/folders)/[^\s\"'<>\\]{1,120}/repos/[^/\s\"'<>\\]+)")
ABS_FILE_RE = re.compile(r"(/(?:Users|home|tmp|var/folders|private/var/folders)/[^\s\"'<>\\]{1,120}/repos/[^/\s\"'<>\\]+/[^\s\"')><\\]+)")
WORKSPACE_PARENT_RE = re.compile(
    r"(/(?:Users|home|tmp|var/folders|private/var/folders)/[^\s\"'<>\\]{1,120}/(?:Documents|Desktop|Projects|Books|Writing|Notes|Workspaces?))/"
)
TRACKED_FILE_EXTS = (".md", ".py", ".js", ".ts", ".tsx", ".css", ".html", ".swift", ".json", ".sh", ".txt")
_FILE_WRITE_TOOL_NAMES = frozenset({
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "create_file",
    "Write",
    "Edit",
    "MultiEdit",
    "NotebookEdit",
})
_INTERNAL_MD_SKIP_SEGMENTS = (
    "/.gemini/antigravity/brain/",
    "/.claude/projects/",
    "/.codex/sessions/",
    "/.cursor/projects/",
    "/.system_generated/",
    "/browser_sandbox/",
    "/node_modules/",
    "/.git/",
)
MEDIA_EXT_TUPLE = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".mp4", ".mov", ".webm", ".m4v")
EMBED_EXT_TUPLE = MEDIA_EXT_TUPLE + (".html", ".htm")
ABS_MEDIA_RE = re.compile(
    r"(?:file://)?(/(?:Users|home|tmp|var/folders|private/var/folders)/[^\s\"'<>`)\[\]\\]{1,280}\.(?:jpg|jpeg|png|webp|gif|svg|mp4|mov|webm|m4v))(?=$|[\s\"'<>`)\[\]\\,;:!?])",
    re.IGNORECASE,
)
MD_IMG_EMBED_RE = re.compile(r"!\[([^\]]*)\]\(([^)\n]+)\)")
MD_IMAGE_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\n]+?\.(?:png|jpg|jpeg|webp|gif|svg)(?:[?#][^)\n]*)?)\)", re.IGNORECASE)
MD_VIDEO_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\n]+?\.(?:mp4|mov|webm|m4v)(?:[?#][^)\n]*)?)\)", re.IGNORECASE)
BARE_VIDEO_NAME_RE = re.compile(r"(?<![/\w.-])([A-Za-z0-9][A-Za-z0-9_.-]{1,120}\.(?:mp4|mov|webm|m4v))(?=$|[\s\"'<>`)\],;:!?])", re.IGNORECASE)
AGENT_EMBED_RE = re.compile(r"""<agent-embed\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
HTML_IMG_TAG_RE = re.compile(r"""<img\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
USER_UPLOAD_PATH_RE = re.compile(
    r"(?:file://)?(/(?:Users|home|tmp|var/folders|private/var/folders)/[^\s\"'<>`)\[\]\\]{1,280}/\.user_uploaded/[^\s\"'<>`)\[\]\\]{1,160}\.(?:jpg|jpeg|png|webp|gif|svg|mp4|mov|webm|m4v))",
    re.IGNORECASE,
)
_MEDIA_SKIP_SEGMENTS = (
    ".user_uploaded",
    # Antigravity internal read_file/media cache (e.g. brain/<id>/.tempmediaStorage/media_<hex>.jpg) — blocked as dot-dir by /api/media
    ".tempmediastorage",
    # Agent screen captures (Peekaboo etc.) land in the OS temp dir — never surface them as chat visuals
    "/var/folders/",
    "peekaboo-",
    ".system_generated",
    "browser_evidence",
    "browser_sandbox",
    "/node_modules/",
    "/.git/",
    "/.next/",
    "/dist/",
    "/build/",
    "/__pycache__/",
    "/tmp/",
    "/private/tmp/",
    "favicon",
    "apple-touch-icon",
)
_REL_WS_FILE_RE = re.compile(
    r"^/([^\n\r\"'<>`)\]]+?\.(?:md|py|js|ts|tsx|css|html|swift|json|sh|txt))(?=$|[\s\"'<>`)\],;:!?])",
    re.I,
)
_SUBDIR_CACHE: dict[str, tuple[float, list[str]]] = {}
_IS_DIR_CACHE: dict[str, tuple[float, bool]] = {}
_IS_FILE_CACHE: dict[str, tuple[float, bool]] = {}
_CTX_CACHE_LOCK = threading.Lock()
_TRANSCRIPT_CACHE: dict[str, tuple[int, int, Any]] = {}  # path_str -> (mtime_ns, size, ChatSession | None)
_GIT_SUMMARY_CACHE: dict[str, tuple[float, int, int, float, dict[str, Any]]] = {}
_PORT_PROBE_CACHE: dict[tuple[str, int], tuple[float, bool]] = {}
_ARTIFACT_FILE_CACHE: dict[str, tuple[int, int, str, Any]] = {}  # md_path -> (md_mtime_ns, meta_mtime_ns, sess_repo, ChatArtifact | None)
_CHAT_VISUALS_CACHE: dict[str, tuple[float, tuple[Any, ...], list[dict[str, Any]]]] = {}
_REPO_MEDIA_INDEX_CACHE: dict[tuple[str, int], tuple[float, dict[str, Path]]] = {}
_DISCOVER_CHATS_INDEX_CACHE: dict[str, Any] = {
    "swept_at": 0.0,
    "agy_dir_ns": -1,
    "claude_dir_ns": -1,
    "codex_dir_ns": -1,
    "cursor_dir_ns": -1,
    "claude_sub_ns": {},
    "agy_paths": {},       # session_id -> transcript_path_str
    "claude_by_sub": {},   # project_dir_str -> list[jsonl_path_str]
    "cold_entries": [],    # list[(base_mtime, mtime_ns, size, kind, path_str, sid)]
    "hot_paths": set(),    # top recent + running transcript paths re-statted every tick
}
_DISCOVER_RECENT_RESULT_CACHE: dict[int, tuple[float, list[Any]]] = {}
_WEB_PIN_STORE_SINGLETON: Any = None


def _agent_display_name(source: str) -> str:
    s = str(source or "").strip().lower()
    return {
        "antigravity": "Antigravity",
        "claude": "Claude Code",
        "codex": "Codex",
        "cursor": "Cursor",
        "devin": "Devin",
        "windsurf": "Devin",
        "vscode": "VS Code",
    }.get(s, s.title() or "Agent")


def _agent_short_tag(source: str) -> str:
    s = str(source or "").strip().lower()
    return {
        "antigravity": "AGY",
        "claude": "Claude",
        "codex": "Codex",
        "cursor": "Cursor",
        "devin": "Devin",
        "windsurf": "Devin",
        "vscode": "VS Code",
    }.get(s, s.title() or "Chat")


def _cached_is_dir(p_str: str) -> bool:
    now = time.time()
    with _CTX_CACHE_LOCK:
        hit = _IS_DIR_CACHE.get(p_str)
        if hit is not None and (now - hit[0]) < 8.0:
            return hit[1]
    val = os.path.isdir(p_str)
    with _CTX_CACHE_LOCK:
        if len(_IS_DIR_CACHE) > 2048:
            _IS_DIR_CACHE.clear()
        _IS_DIR_CACHE[p_str] = (now, val)
    return val


def _cached_is_file(p_str: str) -> bool:
    now = time.time()
    with _CTX_CACHE_LOCK:
        hit = _IS_FILE_CACHE.get(p_str)
        if hit is not None and (now - hit[0]) < 5.0:
            return hit[1]
    val = os.path.isfile(p_str)
    with _CTX_CACHE_LOCK:
        if len(_IS_FILE_CACHE) > 4096:
            _IS_FILE_CACHE.clear()
        _IS_FILE_CACHE[p_str] = (now, val)
    return val


def _cached_subdirs(parent_dir: str) -> list[str]:
    """Return subdirectory names of parent_dir (sorted longest-first for exact prefix matching, 10s TTL)."""
    now = time.time()
    with _CTX_CACHE_LOCK:
        hit = _SUBDIR_CACHE.get(parent_dir)
        if hit and (now - hit[0]) < 10.0:
            return list(hit[1])
    names: list[str] = []
    try:
        with os.scandir(parent_dir) as it:
            for entry in it:
                if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=True):
                    names.append(entry.name)
    except OSError:
        pass
    names.sort(key=len, reverse=True)
    with _CTX_CACHE_LOCK:
        if len(_SUBDIR_CACHE) > 512:
            _SUBDIR_CACHE.clear()
        _SUBDIR_CACHE[parent_dir] = (now, names)
    return list(names)


def _extract_workspace_mentions(
    raw_line: str,
    repo_counts: dict[str, int],
    seen_files: set[str],
    touched: list[str],
    *,
    max_files: int = 24,
) -> None:
    """Extract both /repos/<name> and non-repo user workspace folders (e.g. ~/Documents/MyBook)."""
    text = unquote(raw_line) if "%20" in raw_line else raw_line

    if "/repos/" in text:
        for rm in REPO_PATH_RE.findall(text):
            cleaned = rm if _cached_is_dir(rm) else rm.rstrip(".,;:")
            if cleaned == rm or _cached_is_dir(cleaned):
                if _cached_is_dir(cleaned):
                    repo_counts[cleaned] = repo_counts.get(cleaned, 0) + 1
        for fm in ABS_FILE_RE.findall(text):
            cleaned = fm.rstrip(".,;:)'\"`")
            if cleaned not in seen_files and len(touched) < max_files:
                if any(cleaned.endswith(ext) for ext in TRACKED_FILE_EXTS):
                    seen_files.add(cleaned)
                    touched.append(cleaned)

    # Non-/repos/ workspaces (e.g. ~/Documents/..., ~/Projects/..., ~/Books/...)
    if any(k in text for k in ("/Documents/", "/Desktop/", "/Projects/", "/Books/", "/Writing/", "/Notes/", "/Workspace")):
        for m in WORKSPACE_PARENT_RE.finditer(text):
            parent_dir = m.group(1)
            rest = text[m.end() : m.end() + 260]
            subdirs = _cached_subdirs(parent_dir)
            matched_sub = ""
            for sub in subdirs:
                if rest.startswith(sub):
                    after = rest[len(sub) : len(sub) + 1]
                    if not after or after in ("/", "\"", "'", ")", "]", "`", " ", ",", ".", ";", ":", "\n", "\r", "\\"):
                        matched_sub = sub
                        break
            if not matched_sub:
                continue
            ws_root = f"{parent_dir}/{matched_sub}"
            repo_counts[ws_root] = repo_counts.get(ws_root, 0) + 1
            after_ws = rest[len(matched_sub) :]
            if after_ws.startswith("/") and len(touched) < max_files:
                rel_m = _REL_WS_FILE_RE.match(after_ws)
                if rel_m:
                    fpath = f"{ws_root}/{rel_m.group(1)}"
                    if fpath not in seen_files and _cached_is_file(fpath):
                        seen_files.add(fpath)
                        touched.append(fpath)


def _unwrap_tool_arg_str(val: Any) -> str:
    """Unwrap plain or JSON-quoted string tool arguments (Antigravity logs string args JSON-encoded)."""
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str):
                s = decoded.strip()
        except Exception:
            s = s[1:-1].strip()
    if "%20" in s:
        s = unquote(s)
    return s


def _extract_written_file_paths(tool_name: str, raw_args: Any) -> list[str]:
    """Extract target file path(s) explicitly created or modified by a write/edit tool call."""
    tname = (tool_name or "").strip()
    if not tname:
        return []
    args = raw_args
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    out: list[str] = []
    if tname in _FILE_WRITE_TOOL_NAMES and isinstance(args, dict):
        for key in ("Path", "TargetFile", "file_path", "path", "FilePath"):
            fp = _unwrap_tool_arg_str(args.get(key))
            if fp:
                out.append(fp)
                break
    elif tname in ("apply_patch", "patch"):
        patch_txt = ""
        if isinstance(raw_args, str):
            patch_txt = _unwrap_tool_arg_str(raw_args)
        elif isinstance(args, dict):
            for key in ("patch", "input", "Patch", "content", "Content"):
                cand = _unwrap_tool_arg_str(args.get(key))
                if cand:
                    patch_txt = cand
                    break
        if patch_txt:
            for m in re.finditer(r"^\*\*\*\s+(?:Add|Update)\s+File:\s*(.+)$", patch_txt, re.MULTILINE):
                fp = m.group(1).strip()
                if fp and fp not in out:
                    out.append(fp)
    return out


def _is_internal_md_path(path_str: str) -> bool:
    norm = str(path_str or "").replace("\\", "/").lower()
    return any(seg in norm for seg in _INTERNAL_MD_SKIP_SEGMENTS)


def _record_mention_ts(mention_ts_map: dict[str, float] | None, path_or_name: str, mention_ts: float) -> None:
    if mention_ts_map is None or mention_ts <= 0.0 or not path_or_name:
        return
    prev = mention_ts_map.get(path_or_name, 0.0)
    if mention_ts > prev:
        mention_ts_map[path_or_name] = mention_ts
    base = os.path.basename(path_or_name)
    if base and base != path_or_name:
        prev_b = mention_ts_map.get(base, 0.0)
        if mention_ts > prev_b:
            mention_ts_map[base] = mention_ts


def _extract_media_mentions(
    raw_line: str,
    seen_media: set[str],
    touched_media: list[str],
    *,
    max_media: int = 32,
    mention_ts: float = 0.0,
    mention_ts_map: dict[str, float] | None = None,
) -> None:
    """Extract media paths mentioned in a transcript line using a sliding recency window so late renders never get dropped."""
    if not raw_line:
        return
    low = raw_line.lower()
    if not any(ext in low for ext in MEDIA_EXT_TUPLE):
        return
    text = unquote(raw_line) if "%20" in raw_line else raw_line

    def _record_sliding(cleaned: str) -> None:
        if not cleaned:
            return
        low_p = cleaned.lower()
        if any(seg in low_p for seg in _MEDIA_SKIP_SEGMENTS):
            return
        if cleaned in seen_media:
            try:
                touched_media.remove(cleaned)
            except ValueError:
                pass
            touched_media.append(cleaned)
        else:
            seen_media.add(cleaned)
            touched_media.append(cleaned)
            while len(touched_media) > max_media:
                oldest = touched_media.pop(0)
                seen_media.discard(oldest)
        _record_mention_ts(mention_ts_map, cleaned, mention_ts)

    for m in ABS_MEDIA_RE.finditer(text):
        _record_sliding(m.group(1).rstrip(".,;:)'\"`"))
    if any(vext in low for vext in (".mp4", ".mov", ".webm", ".m4v")):
        for m in BARE_VIDEO_NAME_RE.finditer(text):
            _record_sliding(m.group(1).rstrip(".,;:)'\"`"))


def _extract_reply_media_embeds(
    reply: str,
    seen_reply_media: set[str],
    reply_media: list[str],
    *,
    mention_ts: float = 0.0,
    mention_ts_map: dict[str, float] | None = None,
) -> None:
    """Capture images, videos, and interactive <agent-embed> HTML widgets presented by the assistant in replies."""
    if not reply:
        return

    def _record(raw_target: str, *, allow_html: bool = False) -> None:
        t = raw_target.strip().strip("<>\"'")
        if not t or t.startswith(("http://", "https://", "data:")) or "<" in t or ">" in t:
            return
        if t.startswith("file://"):
            t = t[7:]
        cleaned = unquote(t).split("?", 1)[0].split("#", 1)[0].strip()
        if not cleaned:
            return
        if any(seg in cleaned.lower() for seg in (".tempmediastorage", ".system_generated", "browser_evidence", "browser_sandbox")):
            return
        ext = os.path.splitext(cleaned)[1].lower()
        allowed = EMBED_EXT_TUPLE if allow_html else MEDIA_EXT_TUPLE
        if ext not in allowed:
            return
        if cleaned in seen_reply_media:
            try:
                reply_media.remove(cleaned)
            except ValueError:
                pass
            reply_media.append(cleaned)
        else:
            seen_reply_media.add(cleaned)
            reply_media.append(cleaned)
        _record_mention_ts(mention_ts_map, cleaned, mention_ts)

    low_reply = reply.lower()
    if "<agent-embed" in low_reply:
        for m in AGENT_EMBED_RE.finditer(reply):
            _record(m.group(1), allow_html=True)
    if "![" in reply:
        for m in MD_IMG_EMBED_RE.finditer(reply):
            _record(m.group(2))
    if "<img" in low_reply:
        for m in HTML_IMG_TAG_RE.finditer(reply):
            _record(m.group(1))
    if "](" in reply and any(iext in low_reply for iext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg")):
        for m in MD_IMAGE_LINK_RE.finditer(reply):
            _record(m.group(1))
    if any(vext in low_reply for vext in (".mp4", ".mov", ".webm", ".m4v")):
        for m in MD_VIDEO_LINK_RE.finditer(reply):
            _record(m.group(1))
        for m in ABS_MEDIA_RE.finditer(reply):
            if os.path.splitext(m.group(1))[1].lower() in (".mp4", ".mov", ".webm", ".m4v"):
                _record(m.group(1))
        for m in BARE_VIDEO_NAME_RE.finditer(reply):
            _record(m.group(1))


def _extract_user_uploaded_media(
    obj: dict[str, Any],
    seen_user_media: set[str],
    user_media: list[str],
    *,
    max_items: int = 16,
    mention_ts: float = 0.0,
    mention_ts_map: dict[str, float] | None = None,
) -> None:
    """Capture images/videos explicitly uploaded or pasted by the user in USER_INPUT steps (sliding window of most recent)."""
    def _record_user(raw_uri: str) -> None:
        t = str(raw_uri or "").strip().strip("<>\"'")
        if not t or t.startswith(("http://", "https://", "data:")):
            return
        if t.startswith("file://"):
            t = t[7:]
        cleaned = unquote(t).split("?", 1)[0].split("#", 1)[0].strip()
        if not cleaned:
            return
        if any(seg in cleaned.lower() for seg in (".tempmediastorage", ".system_generated")):
            return
        ext = os.path.splitext(cleaned)[1].lower()
        if ext not in MEDIA_EXT_TUPLE:
            return
        if cleaned in seen_user_media:
            try:
                user_media.remove(cleaned)
            except ValueError:
                pass
            user_media.append(cleaned)
        else:
            seen_user_media.add(cleaned)
            user_media.append(cleaned)
            while len(user_media) > max_items:
                oldest = user_media.pop(0)
                seen_user_media.discard(oldest)
        _record_mention_ts(mention_ts_map, cleaned, mention_ts)

    media_list = obj.get("media")
    if isinstance(media_list, list):
        for item in media_list:
            if isinstance(item, dict) and item.get("uri"):
                _record_user(str(item["uri"]))
    raw_c = str(obj.get("content") or "")
    if ".user_uploaded/" in raw_c:
        for m in USER_UPLOAD_PATH_RE.finditer(raw_c):
            _record_user(m.group(1))
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
LOCAL_URL_RE = re.compile(r"https?://(?:127\.0\.0\.1|localhost):(\d{2,5})(?:/[^\s\"'<>`)\]]*)?", re.IGNORECASE)


@dataclass
class ChatExchange:
    turn: int
    ask: str
    outcome: str = ""
    raw_reply: str = ""
    wip_note: str = ""
    highlights: list[str] = field(default_factory=list)


@dataclass
class ChatSession:
    session_id: str
    source: str  # "antigravity" | "claude"
    path: Path
    mtime: float
    repo_root: str = ""
    related_repo_roots: list[str] = field(default_factory=list)
    user_messages: list[str] = field(default_factory=list)
    exchanges: list[ChatExchange] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    touched_files: list[str] = field(default_factory=list)
    edited_files: list[str] = field(default_factory=list)
    touched_media: list[str] = field(default_factory=list)
    reply_media: list[str] = field(default_factory=list)
    user_media: list[str] = field(default_factory=list)
    media_mention_ts: dict[str, float] = field(default_factory=dict)
    created_at: float = 0.0
    engine_running: bool = False
    engine_idle_confirmed: bool = False
    stop_reason: str = ""
    transcript_mtime: float = 0.0
    transcript_last_step: int = -1
    client_reply_pending: bool = False
    pending_questions: list[dict[str, Any]] = field(default_factory=list)
    pending_question_step: int = -1
    native_title: str = ""
    turn_started_at: float = 0.0

    def __post_init__(self) -> None:
        if self.repo_root and os.path.islink(self.repo_root):
            try:
                resolved = os.path.realpath(self.repo_root)
                if os.path.isdir(resolved):
                    self.repo_root = resolved
            except OSError:
                pass
        if self.related_repo_roots:
            norm_rel: list[str] = []
            for rr in self.related_repo_roots:
                if rr and os.path.islink(rr):
                    try:
                        r_res = os.path.realpath(rr)
                        rr = r_res if os.path.isdir(r_res) else rr
                    except OSError:
                        pass
                if rr and rr != self.repo_root and rr not in norm_rel:
                    norm_rel.append(rr)
            self.related_repo_roots = norm_rel

    @property
    def repo_name(self) -> str:
        return Path(self.repo_root).name if self.repo_root else "general"

    def _first_clean_prompt(self) -> str:
        for msg in self.user_messages:
            cleaned = _strip_md(msg)
            if len(cleaned) >= 8:
                return cleaned
        return _strip_md(self.user_messages[0]) if self.user_messages else ""

    def _umbrella_from_outcomes(self, max_len: int) -> str:
        """Synthesize a useful umbrella/category title from what this chat SHIPPED or DECIDED (never raw Turn 1 prompt)."""
        skip_labels = {
            "for callers", "for creators", "for creators and yc", "for users",
            "why", "why it matters", "result", "note", "notes", "next", "next step",
            "verified", "verified live", "status", "summary", "in-character stays untouched",
            "before", "after", "outcome", "impact", "fix", "fixed",
            "when you stop", "while you speak", "when you start", "how it works",
            "what it does", "what changed",
        }
        topics: list[str] = []
        seen: set[str] = set()
        # Scan newest shipped decisions first so the title reflects what this chat represents NOW
        for dec in reversed(self.decisions[-12:]):
            clean = _strip_md(dec)
            if ":" in clean:
                head = clean.split(":", 1)[0].strip(" -•·—")
                head = re.sub(r"\s*\([^)]*\)\s*", " ", head).strip()
                head = re.sub(r"^(?:stripped|removed|added|updated|fixed|wired|shipped|locked)\s+", "", head, flags=re.IGNORECASE).strip()
                norm = head.lower()
                if (
                    3 <= len(head) <= 34
                    and norm not in skip_labels
                    and norm not in seen
                    and not norm.startswith(("a ", "b ", "c ", "when ", "while ", "if ", "once ", "after "))
                ):
                    seen.add(norm)
                    if not head.startswith(".") and head[0].islower():
                        head = head[0].upper() + head[1:]
                    topics.append(head)
                    if len(topics) >= 2:
                        break
        if topics:
            # Join 2 topics ONLY if both fit completely without chopping; otherwise use the crispest single umbrella!
            if len(topics) >= 2 and len(f"{topics[0]} & {topics[1]}") <= max_len:
                return f"{topics[0]} & {topics[1]}"
            return _clean_snippet(topics[0], max_len, title_mode=True)
        # Next: derive a crisp topic from the latest assistant outcome sentence (never Turn 1 user prompt!)
        for ex in reversed(self.exchanges[-4:]):
            if ex.outcome:
                out = _strip_md(ex.outcome)
                out = re.sub(r"^(?:Done(?:\s+on\s+[ABC])?|Agreed|Locked|Shipped|Verified(?:\s+clean)?|Updated|Fixed|Added)\s*[:—,-]\s*", "", out, flags=re.IGNORECASE).strip()
                out = re.sub(r"https?://\S+", "", out).strip(" .,;:-—")
                if len(out) >= 10:
                    return _clean_snippet(out, max_len, title_mode=True)
        return ""

    def _clean_native_title(self, max_len: int) -> str:
        nt = _strip_md(self.native_title or "").strip()
        if not nt or len(nt) < 4:
            return ""
        last_ask = self.exchanges[-1].ask if self.exchanges else (self.user_messages[-1] if self.user_messages else "")
        first_ask = self._first_clean_prompt()
        if looks_like_raw_prompt_title(nt, last_ask, first_ask):
            return ""
        return _clean_snippet(nt, max_len, title_mode=True)

    def _distilled_topic_title(self, max_len: int) -> str:
        last_ex = self.exchanges[-1] if self.exchanges else None
        raw_ask = (last_ex.ask if last_ex and last_ex.ask else "") or self._first_clean_prompt()
        pq_txt = ""
        if self.pending_questions and isinstance(self.pending_questions[0], dict):
            pq_txt = str(self.pending_questions[0].get("question") or "")
        wip_txt = str(last_ex.wip_note or "") if last_ex else ""
        return distill_prompt_to_topic_title(
            raw_ask,
            pending_question=pq_txt,
            wip_note=wip_txt,
            repo_name=self.repo_name,
            touched=self.touched_files,
            max_len=max_len,
        )

    def _has_unanswered_followup(self) -> bool:
        if len(self.exchanges) <= 1:
            return False
        last_ex = self.exchanges[-1]
        return bool(last_ex.ask and not (last_ex.outcome or last_ex.raw_reply or "").strip())

    @property
    def title(self) -> str:
        if self._has_unanswered_followup():
            distilled = self._distilled_topic_title(40)
            if distilled:
                return distilled
        umbrella = self._umbrella_from_outcomes(36)
        if umbrella and not looks_like_raw_prompt_title(umbrella):
            return umbrella
        native = self._clean_native_title(42)
        if native:
            return native
        return self._distilled_topic_title(40) or f"{self.source} chat"

    @property
    def full_title(self) -> str:
        if self._has_unanswered_followup():
            distilled = self._distilled_topic_title(48)
            if distilled:
                return distilled
        umbrella = self._umbrella_from_outcomes(64)
        if umbrella and not looks_like_raw_prompt_title(umbrella):
            return umbrella
        native = self._clean_native_title(56)
        if native:
            return native
        return self._distilled_topic_title(48) or f"{self.source} chat"

    @property
    def age_label(self) -> str:
        secs = max(0, int(time.time() - self.mtime))
        if secs < 60:
            return "just now"
        if secs < 3600:
            return f"{secs // 60}m ago"
        if secs < 86400:
            return f"{secs // 3600}h ago"
        return f"{secs // 86400}d ago"


def _strip_md(text: str) -> str:
    s = SYSTEM_XML_BLOCK_RE.sub(" ", text or "")
    s = SYSTEM_XML_TAG_RE.sub(" ", s)
    s = MD_LINK_RE.sub(r"\1", s)
    s = re.sub(r"[`*_~#]+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _clean_snippet(text: str, max_len: int = 80, *, title_mode: bool = False) -> str:
    s = _strip_md(text)
    if len(s) <= max_len:
        return s
    # Always clip on a whole-word boundary — never slice words in half!
    words = s.split()
    kept: list[str] = []
    budget = max(8, max_len - 1)
    for w in words:
        candidate = (" ".join(kept) + " " + w).strip() if kept else w
        if len(candidate) > budget and kept:
            break
        kept.append(w)
    if title_mode:
        # Never end a short title on a dangling preposition/pronoun like "... into what I"
        while len(kept) > 2 and kept[-1].rstrip(" .,;:-—").lower() in DANGLING_TITLE_WORDS:
            kept.pop()
    out = " ".join(kept).rstrip(" .,;:-—")
    if not out:
        out = s[:budget].rstrip(" .,;:-—")
    return out + "…"


def _summarize_assistant_reply(raw: str) -> tuple[str, list[str]]:
    """Extract a crisp 1-sentence outcome + up to 3 bullet highlights from an assistant reply."""
    if not raw or not raw.strip():
        return "", []
    outcome = ""
    highlights: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("```"):
            continue
        if s.startswith(("- ", "* ")):
            item = _clean_snippet(s[2:], 280)
            if item and len(item) >= 12 and len(highlights) < 3:
                # Skip option prompts like "A (Recommended):" so highlights stay focused on outcomes
                if not re.match(r"^[ABC]\s*(\(|:)", item):
                    highlights.append(item)
            continue
        if not outcome and not s.startswith(("#", "|", ">")) and len(_strip_md(s)) >= 14:
            outcome = _clean_snippet(s, 280)
    return outcome, highlights


def _infer_turn1_workspace_from_prompt(first_prompt: str) -> str:
    """Resolve explicit project/repo name mentions on Turn 1 before tool calls emit absolute paths."""
    norm = re.sub(r"[^a-z0-9. ]+", " ", (first_prompt or "").lower())
    norm = re.sub(r"\s+", " ", norm).strip()
    if not norm:
        return ""
    home = Path.home()
    # Generic exact folder-name match when user explicitly says "in (the) <repo> repo/folder/project"
    m = re.search(r"\b(?:in|for|inside)\s+(?:the\s+)?([a-z0-9._-]{3,32})\s+(?:repo|repository|folder|workspace|project)\b", norm)
    if m:
        cand_name = m.group(1)
        for parent in (home / "repos", home / "Documents", home / "Projects"):
            for sub in _cached_subdirs(str(parent)):
                if sub.lower().replace(" ", "") == cand_name.replace(" ", ""):
                    p = parent / sub
                    if p.is_dir():
                        return str(p)
    return ""


def _preserve_head_and_tail(text: str, head: int = 2400, tail: int = 2800) -> str:
    """Keep both the opening summary AND the full closing options/questions of long replies!"""
    s = (text or "").strip()
    if len(s) <= head + tail:
        return s
    return s[:head] + "\n...\n" + s[-tail:]


def _recover_full_tail_if_truncated(compact_path: Path, step_idx: int | None, cur_reply: str) -> str:
    """If transcript.jsonl truncated a huge reply's content, grab the full content from transcript_full.jsonl (<2ms tail read)."""
    full_path = compact_path.parent / "transcript_full.jsonl"
    if not full_path.is_file():
        return cur_reply
    try:
        with full_path.open("rb") as fb:
            fb.seek(0, os.SEEK_END)
            size = fb.tell()
            fb.seek(max(0, size - 131072), os.SEEK_SET)
            chunk = fb.read().decode("utf-8", errors="replace")
        for raw_line in reversed(chunk.splitlines()):
            raw_line = raw_line.strip()
            if not raw_line or not raw_line.startswith("{"):
                continue
            try:
                obj = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if obj.get("source") == "MODEL" and obj.get("type") == "PLANNER_RESPONSE":
                if step_idx is None or obj.get("step_index") == step_idx:
                    full_c = str(obj.get("content") or "").strip()
                    if len(full_c) > len(cur_reply):
                        return full_c
                    break
    except OSError:
        pass
    return cur_reply


_AGY_RUN_DB = Path.home() / ".gemini" / "antigravity" / "conversation_summaries.db"


def _parse_iso_timestamp(val: Any) -> float:
    """Parse SQLite/ISO datetime strings (e.g. '2026-12-15 05:30:50.424+00:00') to Unix epoch float."""
    s = str(val or "").strip()
    if not s or s.startswith("0001-01-01"):
        return 0.0
    try:
        norm = s.replace(" ", "T", 1)
        if norm.endswith("Z"):
            norm = norm[:-1] + "+00:00"
        return float(datetime.fromisoformat(norm).timestamp())
    except Exception:
        return 0.0


_AGY_DB_LOCK = threading.Lock()
_AGY_DB_STATE: dict[str, tuple[sqlite3.Connection, int, dict[str, dict[str, Any]]]] = {}


def _read_antigravity_run_states(db_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Batch-read running status & user-input timestamps using a persistent RO SQLite handle + PRAGMA data_version (<5µs warm!)."""
    target = db_path if db_path is not None else _AGY_RUN_DB
    if not target:
        return {}
    t_str = str(target)
    if not os.path.isfile(t_str):
        return {}

    with _AGY_DB_LOCK:
        entry = _AGY_DB_STATE.get(t_str)
        conn: sqlite3.Connection | None = None
        if entry is not None:
            conn, prev_ver, prev_out = entry
            try:
                cur_ver = int(conn.execute("PRAGMA data_version").fetchone()[0])
                if cur_ver == prev_ver:
                    return prev_out
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                _AGY_DB_STATE.pop(t_str, None)
                conn = None

        out: dict[str, dict[str, Any]] = {}
        try:
            if conn is None:
                conn = sqlite3.connect(f"file:{t_str}?mode=ro", uri=True, timeout=0.4, check_same_thread=False)
            cur_ver = int(conn.execute("PRAGMA data_version").fetchone()[0])
            try:
                rows = conn.execute(
                    """
                    SELECT conversation_id, status, not_fully_idle, step_count,
                           last_user_input_step_index, last_user_input_time, last_modified_time, title
                    FROM conversation_summaries
                    WHERE status LIKE '%RUNNING%' OR not_fully_idle = 1
                    UNION
                    SELECT conversation_id, status, not_fully_idle, step_count,
                           last_user_input_step_index, last_user_input_time, last_modified_time, title
                    FROM (
                        SELECT conversation_id, status, not_fully_idle, step_count,
                               last_user_input_step_index, last_user_input_time, last_modified_time, title
                        FROM conversation_summaries
                        ORDER BY last_modified_time DESC
                        LIMIT 80
                    )
                    """
                ).fetchall()
                has_title_col = True
            except sqlite3.OperationalError:
                rows = conn.execute(
                    """
                    SELECT conversation_id, status, not_fully_idle, step_count,
                           last_user_input_step_index, last_user_input_time, last_modified_time
                    FROM conversation_summaries
                    WHERE status LIKE '%RUNNING%' OR not_fully_idle = 1
                    UNION
                    SELECT conversation_id, status, not_fully_idle, step_count,
                           last_user_input_step_index, last_user_input_time, last_modified_time
                    FROM (
                        SELECT conversation_id, status, not_fully_idle, step_count,
                               last_user_input_step_index, last_user_input_time, last_modified_time
                        FROM conversation_summaries
                        ORDER BY last_modified_time DESC
                        LIMIT 80
                    )
                    """
                ).fetchall()
                has_title_col = False
            for row in rows:
                cid, status, not_idle, step_cnt, lui_step, lui_time, mod_time = row[:7]
                native_ttl = str(row[7] or "").strip() if (has_title_col and len(row) > 7) else ""
                cid_s = str(cid or "").strip()
                if not cid_s:
                    continue
                st_str = str(status or "").upper()
                out[cid_s] = {
                    "running": ("RUNNING" in st_str) or bool(not_idle),
                    "status_running": ("RUNNING" in st_str),
                    "step_count": int(step_cnt or 0),
                    "last_user_step": int(lui_step) if lui_step is not None else -1,
                    "user_ts": _parse_iso_timestamp(lui_time),
                    "mod_ts": _parse_iso_timestamp(mod_time),
                    "title": native_ttl,
                }
            # Keep persistent handle only for the primary host DB (avoid leaking FDs on temporary test DBs)
            if target == _AGY_RUN_DB:
                _AGY_DB_STATE[t_str] = (conn, cur_ver, out)
            else:
                conn.close()
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                _AGY_DB_STATE.pop(t_str, None)
        return out


def _is_antigravity_session_running(conv_id: str, mtime: float, db_path: Path | None = None) -> bool:
    """Return True if Antigravity's engine reports this conversation is actively running tools/thinking."""
    target = db_path if db_path is not None else _AGY_RUN_DB
    if not conv_id or not target or not target.is_file():
        return False
    try:
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=0.4)
        try:
            row = conn.execute(
                "SELECT status, not_fully_idle, last_user_input_time, last_modified_time "
                "FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                (conv_id,),
            ).fetchone()
            if row:
                st_str = str(row[0] or "").upper()
                not_idle = bool(row[1])
                db_ts = max(_parse_iso_timestamp(row[2]), _parse_iso_timestamp(row[3]), float(mtime or 0.0))
                if (time.time() - db_ts) > 900:
                    return False
                return ("RUNNING" in st_str) or not_idle
        finally:
            conn.close()
    except Exception:
        pass
    return False


_USAGE_LIMIT_RE = re.compile(
    r"(?:usage\s+limit|quota\s+(?:exceeded|exhausted|reached|limit)|rate\s+limit(?:ed)?|"
    r"hit\s+your\s+(?:usage\s+)?limit|out\s+of\s+(?:credits|quota)|credit\s+balance\s+is\s+too\s+low|"
    r"insufficient_quota|overloaded_error|capacity\s+limit|limit\s+reached\s+for\s+this\s+model)",
    re.I,
)


def _detect_session_stop(session: ChatSession, now_ts: float | None = None) -> tuple[bool, str]:
    """Detect when an agent turn stopped without replying (usage/quota limit, error, or stopped mid-turn)."""
    if bool(getattr(session, "pending_questions", None)):
        return (False, "")
    if bool(getattr(session, "engine_running", False)) or bool(getattr(session, "client_reply_pending", False)):
        return (False, "")
    explicit = str(getattr(session, "stop_reason", "") or "").strip()
    if explicit:
        return (True, explicit)
    last_ex = session.exchanges[-1] if session.exchanges else None
    if not last_ex:
        return (False, "")
    reply_txt = str(last_ex.raw_reply or last_ex.outcome or "").strip()
    wip_txt = str(last_ex.wip_note or "").strip()
    if reply_txt and len(reply_txt) <= 450 and _USAGE_LIMIT_RE.search(reply_txt):
        return (True, "Hit model usage/quota limit — switch models or retry.")
    if wip_txt and _USAGE_LIMIT_RE.search(wip_txt):
        return (True, "Hit model usage/quota limit — switch models or retry.")
    if not reply_txt:
        now = time.time() if now_ts is None else now_ts
        age = max(0.0, now - float(session.mtime or 0.0))
        if bool(getattr(session, "engine_idle_confirmed", False)):
            ag_name = _agent_display_name(session.source)
            return (True, f"{ag_name} stopped before replying — you may have hit a usage limit or error. Switch models or send again.")
        if session.source != "antigravity" and age > 120:
            ag_name = _agent_display_name(session.source)
            return (True, f"{ag_name} stopped before replying — check for a usage limit or error.")
    return (False, "")


def _is_session_working(session: ChatSession, now_ts: float | None = None) -> bool:
    """Single source of truth for whether a chat session is waiting on the agent to finish responding."""
    now = time.time() if now_ts is None else now_ts
    if (now - float(session.mtime or 0.0)) > 900:
        return False
    # An unanswered ask_question / AskUserQuestion tool call means the agent is paused waiting ON THE USER!
    if bool(getattr(session, "pending_questions", None)) and not bool(getattr(session, "client_reply_pending", False)):
        return False
    if bool(getattr(session, "engine_running", False)) or bool(getattr(session, "client_reply_pending", False)):
        return True
    stopped, _ = _detect_session_stop(session, now_ts=now)
    if stopped:
        return False
    last_ex = session.exchanges[-1] if session.exchanges else None
    return bool(last_ex and not (last_ex.raw_reply or last_ex.outcome))


def _resolve_working_phase(
    is_working: bool,
    *,
    wip_note: str = "",
    latest_reply: str = "",
    client_reply_pending: bool = False,
) -> str:
    """Return 'thinking' before the agent has emitted text for the active turn, or 'typing' once text is arriving."""
    if not is_working:
        return ""
    if client_reply_pending:
        return "thinking"
    if str(wip_note or "").strip() or str(latest_reply or "").strip():
        return "typing"
    return "thinking"


def _iter_jsonl_head_and_tail(path: Path, *, max_full_bytes: int = 6_000_000, head_lines: int = 120, tail_bytes: int = 4_000_000):
    """Yield lines from a JSONL transcript; for giant files (>6MB) yield head + tail so latest turns are NEVER missed."""
    try:
        fsize = path.stat().st_size
    except OSError:
        return
    with path.open("rb") as fb:
        if fsize <= max_full_bytes:
            for raw in fb:
                yield raw.decode("utf-8", errors="replace")
            return
        for _ in range(head_lines):
            raw = fb.readline()
            if not raw:
                return
            yield raw.decode("utf-8", errors="replace")
        head_end = fb.tell()
        tail_start = max(head_end, fsize - tail_bytes)
        if tail_start > head_end:
            fb.seek(tail_start, os.SEEK_SET)
            fb.readline()  # discard partial line at seek boundary
        for raw in fb:
            yield raw.decode("utf-8", errors="replace")


_RECOMMENDED_TAG_RE = re.compile(r"^\s*\(recommended\)\s*|\s*\(recommended\)\s*$", re.IGNORECASE)


def _normalize_pending_questions(raw_questions: Any) -> list[dict[str, Any]]:
    """Normalize Antigravity `ask_question` and Claude Code `AskUserQuestion` payloads into a unified schema."""
    items = raw_questions
    if isinstance(items, str):
        s = items.strip()
        if not s:
            return []
        try:
            items = json.loads(s)
        except Exception:
            return []
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []

    out: list[dict[str, Any]] = []
    for q_obj in items:
        if not isinstance(q_obj, dict):
            continue
        q_text = str(q_obj.get("question") or "").strip()
        raw_opts = q_obj.get("options") or []
        if not q_text and not raw_opts:
            continue
        is_multi = bool(q_obj.get("is_multi_select") or q_obj.get("multiSelect") or q_obj.get("multi_select"))
        header = str(q_obj.get("header") or "").strip()
        norm_opts: list[dict[str, Any]] = []
        if isinstance(raw_opts, list):
            for idx, opt in enumerate(raw_opts, start=1):
                if isinstance(opt, str):
                    raw_s = opt.strip()
                    if not raw_s:
                        continue
                    is_rec = bool(_RECOMMENDED_TAG_RE.search(raw_s))
                    clean_lbl = _RECOMMENDED_TAG_RE.sub("", raw_s).strip() or raw_s
                    norm_opts.append(
                        {
                            "index": idx,
                            "label": clean_lbl,
                            "description": "",
                            "recommended": is_rec,
                            "raw": raw_s,
                        }
                    )
                elif isinstance(opt, dict):
                    raw_lbl = str(opt.get("label") or opt.get("title") or opt.get("text") or "").strip()
                    desc = str(opt.get("description") or "").strip()
                    if not raw_lbl and not desc:
                        continue
                    is_rec = bool(
                        opt.get("recommended")
                        or _RECOMMENDED_TAG_RE.search(raw_lbl)
                        or _RECOMMENDED_TAG_RE.search(desc)
                    )
                    clean_lbl = _RECOMMENDED_TAG_RE.sub("", raw_lbl).strip() or raw_lbl
                    raw_full = f"{raw_lbl} — {desc}".strip(" —") if desc else raw_lbl
                    norm_opts.append(
                        {
                            "index": idx,
                            "label": clean_lbl,
                            "description": desc,
                            "recommended": is_rec,
                            "raw": raw_full,
                        }
                    )
        if not norm_opts and not q_text:
            continue
        out.append(
            {
                "question": q_text,
                "header": header,
                "is_multi_select": is_multi,
                "options": norm_opts,
            }
        )
    return out


# Uncommon Win #3: Stateful Byte-Offset JSONL Append Cursors for streaming Antigravity & Claude transcripts (<50µs incremental parse!)
_AGY_INCREMENTAL_STATE: dict[str, dict[str, Any]] = {}
_CLAUDE_INCREMENTAL_STATE: dict[str, dict[str, Any]] = {}
_TRANSCRIPT_PATH_LOCKS: dict[str, threading.Lock] = {}
# Stable first-seen timestamp when an older (>15m) Antigravity chat starts a new step before DB/transcript mtimes flush
_AGY_EXTERNAL_RUN_START: dict[tuple[str, int, float], float] = {}


def _get_transcript_path_lock(p_str: str) -> threading.Lock:
    with _CTX_CACHE_LOCK:
        lk = _TRANSCRIPT_PATH_LOCKS.get(p_str)
        if lk is None:
            if len(_TRANSCRIPT_PATH_LOCKS) > 256:
                # Evict unlocked entries to keep memory bounded without breaking active waiters
                for old_k in list(_TRANSCRIPT_PATH_LOCKS.keys())[:128]:
                    cand = _TRANSCRIPT_PATH_LOCKS.get(old_k)
                    if cand is not None and not cand.locked():
                        _TRANSCRIPT_PATH_LOCKS.pop(old_k, None)
            lk = threading.Lock()
            _TRANSCRIPT_PATH_LOCKS[p_str] = lk
        return lk


def _consume_agy_jsonl_line(line: str, state: dict[str, Any]) -> None:
    if not line.strip():
        return
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return

    step_i = obj.get("step_index")
    if isinstance(step_i, int) and step_i > state["last_step_index"]:
        state["last_step_index"] = step_i

    state.setdefault("pending_questions", [])
    state.setdefault("pending_question_step", -1)
    state.setdefault("pending_question_solo", True)
    state.setdefault("user_media", [])
    state.setdefault("seen_user_media", set())
    state.setdefault("media_mention_ts", {})
    state.setdefault("last_line_ts", 0.0)
    state.setdefault("edited_files", [])
    state.setdefault("seen_edited", set())

    line_ts = _parse_iso_timestamp(obj.get("created_at"))
    if line_ts > 0.0:
        state["last_line_ts"] = max(float(state.get("last_line_ts") or 0.0), line_ts)
    eff_ts = line_ts or float(state.get("last_line_ts") or 0.0)
    mention_ts_map: dict[str, float] = state["media_mention_ts"]

    src = obj.get("source")
    typ = obj.get("type")
    user_msgs: list[str] = state["user_msgs"]
    exchanges: list[ChatExchange] = state["exchanges"]
    decisions: list[str] = state["decisions"]

    if (src == "USER_EXPLICIT" and typ == "USER_INPUT") or (typ == "USER_INPUT" and src not in ("SYSTEM", "MODEL", "TOOL")):
        raw = str(obj.get("content") or "")
        m = USER_REQ_RE.search(raw)
        msg = (m.group(1) if m else raw).strip()
        if not msg:
            msg = "(Sent attachment)"
        user_msgs.append(msg)
        exchanges.append(ChatExchange(turn=len(user_msgs), ask=_clean_snippet(msg, 180)))
        u_ts = line_ts
        if u_ts > 0.0:
            state["last_user_input_ts"] = u_ts
        _extract_user_uploaded_media(
            obj,
            state["seen_user_media"],
            state["user_media"],
            mention_ts=eff_ts,
            mention_ts_map=mention_ts_map,
        )
        state["last_reply_truncated"] = False
        state["pending_questions"] = []
        state["pending_question_step"] = -1
        state["pending_question_solo"] = True
    elif src == "MODEL" and typ == "PLANNER_RESPONSE" and exchanges:
        reply = str(obj.get("content") or "").strip()
        tool_calls = obj.get("tool_calls") or []
        has_tool_calls = bool(tool_calls)
        asked_questions: list[dict[str, Any]] = []
        if has_tool_calls:
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                tc_name = str(tc.get("name") or "").strip()
                tc_args = tc.get("args") or tc.get("arguments") or tc.get("input") or {}
                for written_fp in _extract_written_file_paths(tc_name, tc_args):
                    if written_fp in state["seen_edited"]:
                        try:
                            state["edited_files"].remove(written_fp)
                        except ValueError:
                            pass
                        state["edited_files"].append(written_fp)
                    else:
                        state["seen_edited"].add(written_fp)
                        state["edited_files"].append(written_fp)
                        while len(state["edited_files"]) > 32:
                            oldest_ed = state["edited_files"].pop(0)
                            state["seen_edited"].discard(oldest_ed)
                    _record_mention_ts(mention_ts_map, written_fp, eff_ts)
                if tc_name in ("ask_question", "AskUserQuestion"):
                    if isinstance(tc_args, str):
                        try:
                            tc_args = json.loads(tc_args)
                        except Exception:
                            tc_args = {}
                    if isinstance(tc_args, dict):
                        asked_questions.extend(_normalize_pending_questions(tc_args.get("questions")))
            if reply:
                _extract_reply_media_embeds(
                    reply,
                    state["seen_reply_media"],
                    state["reply_media"],
                    mention_ts=eff_ts,
                    mention_ts_map=mention_ts_map,
                )
            if asked_questions:
                state["pending_questions"] = asked_questions
                state["pending_question_step"] = step_i if isinstance(step_i, int) else state["last_step_index"]
                state["pending_question_solo"] = len(tool_calls) == 1
                if exchanges[-1].raw_reply:
                    exchanges[-1].wip_note = exchanges[-1].outcome or exchanges[-1].wip_note
                    exchanges[-1].raw_reply = ""
                    exchanges[-1].outcome = ""
                q_preview = asked_questions[0].get("question") or reply
                if q_preview:
                    exchanges[-1].wip_note = _clean_snippet(q_preview, 180)
            else:
                state["pending_questions"] = []
                state["pending_question_step"] = -1
                state["pending_question_solo"] = True
                if exchanges[-1].raw_reply:
                    exchanges[-1].wip_note = exchanges[-1].outcome or exchanges[-1].wip_note
                    exchanges[-1].raw_reply = ""
                    exchanges[-1].outcome = ""
                if reply:
                    exchanges[-1].wip_note = _clean_snippet(reply, 180)
        elif reply:
            state["pending_questions"] = []
            state["pending_question_step"] = -1
            state["pending_question_solo"] = True
            trunc_fields = obj.get("truncated_fields") or []
            state["last_reply_truncated"] = isinstance(trunc_fields, list) and ("content" in trunc_fields)
            state["last_reply_step_idx"] = step_i if isinstance(step_i, int) else None
            state["last_full_reply"] = reply
            _extract_reply_media_embeds(
                reply,
                state["seen_reply_media"],
                state["reply_media"],
                mention_ts=eff_ts,
                mention_ts_map=mention_ts_map,
            )
            exchanges[-1].raw_reply = _preserve_head_and_tail(reply)
            outcome, highlights = _summarize_assistant_reply(reply)
            if outcome:
                exchanges[-1].outcome = outcome
            if highlights:
                exchanges[-1].highlights = highlights
                for h in highlights:
                    if h not in decisions:
                        decisions.append(h)
    elif (
        (src == "MODEL" and typ == "GENERIC")
        or (src in ("SYSTEM", "TOOL") and typ not in ("SYSTEM_NOTE", "CHECKPOINT"))
    ):
        if state.get("pending_questions"):
            raw_gen = str(obj.get("content") or "")
            if state.get("pending_question_solo", True) or re.search(r"(?:^|\n)\s*(?:A1:|Skipped|Declined|Answered)", raw_gen, re.I):
                state["pending_questions"] = []
                state["pending_question_step"] = -1
                state["pending_question_solo"] = True
                if exchanges:
                    exchanges[-1].wip_note = ""
        if exchanges and exchanges[-1].raw_reply:
            exchanges[-1].wip_note = exchanges[-1].outcome or exchanges[-1].wip_note
            exchanges[-1].raw_reply = ""
            exchanges[-1].outcome = ""

    prev_touched_len = len(state["touched"])
    _extract_workspace_mentions(line, state["repo_counts"], state["seen_files"], state["touched"], max_files=24)
    if eff_ts > 0.0 and (len(state["touched"]) > prev_touched_len or ".html" in line.lower()):
        for tf in state["touched"][prev_touched_len:]:
            if os.path.splitext(tf)[1].lower() in (".html", ".htm"):
                _record_mention_ts(mention_ts_map, tf, eff_ts)
        if ".html" in line.lower():
            for tf in state["touched"]:
                if os.path.splitext(tf)[1].lower() in (".html", ".htm") and os.path.basename(tf) in line:
                    _record_mention_ts(mention_ts_map, tf, eff_ts)
    _extract_media_mentions(
        line,
        state["seen_media"],
        state["touched_media"],
        max_media=32,
        mention_ts=eff_ts,
        mention_ts_map=mention_ts_map,
    )
    if typ in ("USER_INPUT", "PLANNER_RESPONSE"):
        raw_c = str(obj.get("content") or "")
        if raw_c:
            _extract_workspace_mentions(raw_c, state["strict_repo_counts"], set(), [], max_files=10)
        for tc in obj.get("tool_calls") or []:
            if isinstance(tc, dict) and tc.get("name") in ("read_file", "edit_file", "write_file"):
                args = tc.get("args") or tc.get("arguments") or tc.get("input") or {}
                if isinstance(args, dict) and args.get("Path"):
                    _extract_workspace_mentions(_unwrap_tool_arg_str(args["Path"]), state["strict_repo_counts"], set(), [], max_files=10)


def _parse_antigravity_transcript(path: Path) -> ChatSession | None:
    try:
        st = path.stat()
    except OSError:
        return None
    p_str = str(path)
    conv_id = path.parent.parent.parent.name

    path_lock = _get_transcript_path_lock(p_str)
    with path_lock:
        with _CTX_CACHE_LOCK:
            prev_st = _AGY_INCREMENTAL_STATE.get(p_str)
        if (
            prev_st is not None
            and prev_st.get("ino") == st.st_ino
            and prev_st.get("offset", 0) > 0
            and st.st_size >= prev_st["offset"]
        ):
            # Fast incremental append path: seek directly to previous byte offset & parse ONLY new lines!
            state = prev_st
            try:
                with path.open("rb") as fb:
                    fb.seek(state["offset"], os.SEEK_SET)
                    delta = fb.read()
                    new_offset = fb.tell()
                if delta:
                    if delta.endswith(b"\n"):
                        text_chunk = delta.decode("utf-8", errors="replace")
                        state["offset"] = new_offset
                    else:
                        last_nl = delta.rfind(b"\n")
                        if last_nl >= 0:
                            text_chunk = delta[: last_nl + 1].decode("utf-8", errors="replace")
                            state["offset"] = state["offset"] + last_nl + 1
                        else:
                            text_chunk = ""
                    for line in text_chunk.splitlines():
                        _consume_agy_jsonl_line(line, state)
            except OSError:
                return None
        else:
            state = {
                "ino": st.st_ino,
                "offset": 0,
                "user_msgs": [],
                "exchanges": [],
                "decisions": [],
                "repo_counts": {},
                "strict_repo_counts": {},
                "touched": [],
                "seen_files": set(),
                "edited_files": [],
                "seen_edited": set(),
                "touched_media": [],
                "seen_media": set(),
                "reply_media": [],
                "seen_reply_media": set(),
                "user_media": [],
                "seen_user_media": set(),
                "media_mention_ts": {},
                "last_line_ts": 0.0,
                "last_reply_truncated": False,
                "last_reply_step_idx": None,
                "last_step_index": -1,
                "last_full_reply": "",
                "pending_questions": [],
                "pending_question_step": -1,
                "pending_question_solo": True,
                "last_user_input_ts": 0.0,
            }
            try:
                for line in _iter_jsonl_head_and_tail(path):
                    _consume_agy_jsonl_line(line, state)
                state["offset"] = st.st_size
            except OSError:
                return None
            with _CTX_CACHE_LOCK:
                if len(_AGY_INCREMENTAL_STATE) > 96:
                    _AGY_INCREMENTAL_STATE.clear()
                _AGY_INCREMENTAL_STATE[p_str] = state

        user_msgs: list[str] = state["user_msgs"]
        if not user_msgs:
            return None
        exchanges: list[ChatExchange] = state["exchanges"]
        last_comp_ex = next((ex for ex in reversed(exchanges) if ex.raw_reply), None)
        if state["last_reply_truncated"] and last_comp_ex:
            recovered = _recover_full_tail_if_truncated(path, state["last_reply_step_idx"], state["last_full_reply"])
            if len(recovered) > len(state["last_full_reply"]):
                last_comp_ex.raw_reply = _preserve_head_and_tail(recovered)
                state["last_full_reply"] = recovered
                state["last_reply_truncated"] = False

        repo_counts = state["repo_counts"]
        strict_repo_counts = state["strict_repo_counts"]
        repo_root = ""
        if repo_counts:
            repo_root = max(repo_counts.items(), key=lambda kv: kv[1])[0]
        elif user_msgs:
            repo_root = _infer_turn1_workspace_from_prompt(user_msgs[0])
        related_roots = [
            r for r, _ in sorted(strict_repo_counts.items(), key=lambda kv: kv[1], reverse=True)
            if r != repo_root
        ]

        birth_ts = float(getattr(st, "st_birthtime", 0.0) or 0.0)
        if birth_ts <= 0.0:
            birth_ts = max(0.0, st.st_mtime - 3600.0)

        return ChatSession(
            session_id=conv_id,
            source="antigravity",
            path=path,
            mtime=st.st_mtime,
            repo_root=repo_root,
            related_repo_roots=related_roots[:3],
            user_messages=list(user_msgs),
            exchanges=[replace(ex, highlights=list(ex.highlights)) for ex in exchanges],
            decisions=list(state["decisions"]),
            touched_files=list(state["touched"]),
            edited_files=list(state["edited_files"]),
            touched_media=list(state["touched_media"]),
            reply_media=list(state["reply_media"]),
            user_media=list(state.get("user_media") or []),
            media_mention_ts=dict(state.get("media_mention_ts") or {}),
            created_at=birth_ts,
            engine_running=False,
            transcript_mtime=st.st_mtime,
            transcript_last_step=state["last_step_index"],
            client_reply_pending=False,
            pending_questions=[dict(q) for q in (state.get("pending_questions") or [])],
            pending_question_step=int(state.get("pending_question_step", -1)),
            turn_started_at=float(state.get("last_user_input_ts") or 0.0),
        )


def _consume_claude_jsonl_line(line: str, state: dict[str, Any]) -> None:
    state["line_num"] += 1
    if not line.strip():
        return
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return
    if not state["cwd"] and isinstance(obj.get("cwd"), str) and _cached_is_dir(obj["cwd"]):
        state["cwd"] = obj["cwd"]
    state.setdefault("media_mention_ts", {})
    state.setdefault("last_line_ts", 0.0)
    c_line_ts = _parse_iso_timestamp(obj.get("timestamp"))
    if c_line_ts > 0.0:
        state["last_line_ts"] = max(float(state.get("last_line_ts") or 0.0), c_line_ts)
    c_eff_ts = c_line_ts or float(state.get("last_line_ts") or 0.0)
    c_mention_ts_map: dict[str, float] = state["media_mention_ts"]
    typ = obj.get("type")
    user_msgs: list[str] = state["user_msgs"]
    exchanges: list[ChatExchange] = state["exchanges"]
    decisions: list[str] = state["decisions"]

    if typ == "user" and not obj.get("isMeta"):
        had_pending_q = bool(state["pending_questions"])
        state["pending_questions"] = []
        state["pending_question_step"] = -1
        content = (obj.get("message") or {}).get("content", "")
        is_tool_result = isinstance(content, list) and any(
            isinstance(p, dict) and p.get("type") == "tool_result" for p in content
        )
        if is_tool_result:
            # Tool output fed back to Claude mid-turn: clear any premature text reply (and reset question preview)!
            if had_pending_q and exchanges:
                exchanges[-1].wip_note = ""
            if exchanges and exchanges[-1].raw_reply:
                exchanges[-1].wip_note = exchanges[-1].outcome or exchanges[-1].wip_note
                exchanges[-1].raw_reply = ""
                exchanges[-1].outcome = ""
        else:
            has_image = isinstance(content, list) and any(
                isinstance(p, dict) and p.get("type") == "image" for p in content
            )
            if isinstance(content, str):
                text = content.strip()
            elif isinstance(content, list):
                parts = [
                    str(p.get("text") or "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                ]
                text = " ".join(parts).strip()
            else:
                text = ""
            cleaned_u = _strip_md(text)
            if not cleaned_u and has_image:
                cleaned_u = "(Sent image)"
            if cleaned_u and not text.startswith("<command-") and not text.startswith("<local-command-"):
                user_msgs.append(cleaned_u)
                exchanges.append(ChatExchange(turn=len(user_msgs), ask=_clean_snippet(cleaned_u, 220)))
                u_ts = _parse_iso_timestamp(obj.get("timestamp"))
                if u_ts > 0.0:
                    state["last_user_input_ts"] = u_ts
    elif typ == "assistant" and exchanges:
        msg_obj = obj.get("message") or {}
        content = msg_obj.get("content", "")
        stop_reason = msg_obj.get("stop_reason")
        has_tool_use = (stop_reason == "tool_use")
        has_thinking = False
        text = ""
        asked_q: list[dict[str, Any]] = []
        if isinstance(content, str):
            text = content.strip()
        elif isinstance(content, list):
            for p in content:
                if not isinstance(p, dict):
                    continue
                if p.get("type") == "tool_use":
                    has_tool_use = True
                    p_name = str(p.get("name") or "").strip()
                    p_inp = p.get("input") or {}
                    for written_fp in _extract_written_file_paths(p_name, p_inp):
                        if written_fp in state["seen_edited"]:
                            try:
                                state["edited_files"].remove(written_fp)
                            except ValueError:
                                pass
                            state["edited_files"].append(written_fp)
                        else:
                            state["seen_edited"].add(written_fp)
                            state["edited_files"].append(written_fp)
                            while len(state["edited_files"]) > 32:
                                oldest_ed = state["edited_files"].pop(0)
                                state["seen_edited"].discard(oldest_ed)
                        _record_mention_ts(c_mention_ts_map, written_fp, c_eff_ts)
                    if p_name in ("AskUserQuestion", "ask_question"):
                        if isinstance(p_inp, dict):
                            asked_q.extend(_normalize_pending_questions(p_inp.get("questions")))
                elif p.get("type") == "thinking":
                    has_thinking = True
            parts = [
                str(p.get("text") or "")
                for p in content
                if isinstance(p, dict) and p.get("type") == "text"
            ]
            text = "\n".join(parts).strip()
        if asked_q:
            state["pending_questions"] = asked_q
            state["pending_question_step"] = state["line_num"]
        elif has_tool_use or text:
            state["pending_questions"] = []
            state["pending_question_step"] = -1
        if has_tool_use:
            # Claude invoked tools — turn is still in progress even when content has no text!
            if text:
                _extract_reply_media_embeds(
                    text,
                    state["seen_reply_media"],
                    state["reply_media"],
                    mention_ts=c_eff_ts,
                    mention_ts_map=c_mention_ts_map,
                )
            if exchanges[-1].raw_reply:
                exchanges[-1].wip_note = exchanges[-1].outcome or exchanges[-1].wip_note
                exchanges[-1].raw_reply = ""
                exchanges[-1].outcome = ""
            q_preview = asked_q[0].get("question") if asked_q else text
            if q_preview:
                exchanges[-1].wip_note = _clean_snippet(q_preview, 180)
        elif has_thinking and not text:
            if exchanges[-1].raw_reply:
                exchanges[-1].wip_note = exchanges[-1].outcome or exchanges[-1].wip_note
                exchanges[-1].raw_reply = ""
                exchanges[-1].outcome = ""
        elif text:
            _extract_reply_media_embeds(
                text,
                state["seen_reply_media"],
                state["reply_media"],
                mention_ts=c_eff_ts,
                mention_ts_map=c_mention_ts_map,
            )
            exchanges[-1].raw_reply = _preserve_head_and_tail(text)
            outcome, highlights = _summarize_assistant_reply(text)
            if outcome:
                exchanges[-1].outcome = outcome
            if highlights:
                exchanges[-1].highlights = highlights
                for h in highlights:
                    if h not in decisions:
                        decisions.append(h)

    c_prev_touched_len = len(state["touched"])
    _extract_workspace_mentions(line, {}, state["seen_files"], state["touched"], max_files=18)
    if c_eff_ts > 0.0 and (len(state["touched"]) > c_prev_touched_len or ".html" in line.lower()):
        for tf in state["touched"][c_prev_touched_len:]:
            if os.path.splitext(tf)[1].lower() in (".html", ".htm"):
                _record_mention_ts(c_mention_ts_map, tf, c_eff_ts)
        if ".html" in line.lower():
            for tf in state["touched"]:
                if os.path.splitext(tf)[1].lower() in (".html", ".htm") and os.path.basename(tf) in line:
                    _record_mention_ts(c_mention_ts_map, tf, c_eff_ts)
    _extract_media_mentions(
        line,
        state["seen_media"],
        state["touched_media"],
        max_media=24,
        mention_ts=c_eff_ts,
        mention_ts_map=c_mention_ts_map,
    )


def _parse_claude_transcript(path: Path) -> ChatSession | None:
    try:
        st = path.stat()
    except OSError:
        return None
    p_str = str(path)
    session_id = path.stem

    path_lock = _get_transcript_path_lock(p_str)
    with path_lock:
        with _CTX_CACHE_LOCK:
            prev_st = _CLAUDE_INCREMENTAL_STATE.get(p_str)
        if (
            prev_st is not None
            and prev_st.get("ino") == st.st_ino
            and prev_st.get("offset", 0) > 0
            and st.st_size >= prev_st["offset"]
        ):
            state = prev_st
            try:
                with path.open("rb") as fb:
                    fb.seek(state["offset"], os.SEEK_SET)
                    delta = fb.read()
                    new_offset = fb.tell()
                if delta:
                    if delta.endswith(b"\n"):
                        text_chunk = delta.decode("utf-8", errors="replace")
                        state["offset"] = new_offset
                    else:
                        last_nl = delta.rfind(b"\n")
                        if last_nl >= 0:
                            text_chunk = delta[: last_nl + 1].decode("utf-8", errors="replace")
                            state["offset"] = state["offset"] + last_nl + 1
                        else:
                            text_chunk = ""
                    for line in text_chunk.splitlines():
                        _consume_claude_jsonl_line(line, state)
            except OSError:
                return None
        else:
            state = {
                "ino": st.st_ino,
                "offset": 0,
                "line_num": 0,
                "cwd": "",
                "user_msgs": [],
                "exchanges": [],
                "decisions": [],
                "touched": [],
                "seen_files": set(),
                "edited_files": [],
                "seen_edited": set(),
                "touched_media": [],
                "seen_media": set(),
                "reply_media": [],
                "seen_reply_media": set(),
                "media_mention_ts": {},
                "last_line_ts": 0.0,
                "pending_questions": [],
                "pending_question_step": -1,
                "last_user_input_ts": 0.0,
            }
            try:
                for line in _iter_jsonl_head_and_tail(path):
                    _consume_claude_jsonl_line(line, state)
                state["offset"] = st.st_size
            except OSError:
                return None
            with _CTX_CACHE_LOCK:
                if len(_CLAUDE_INCREMENTAL_STATE) > 96:
                    _CLAUDE_INCREMENTAL_STATE.clear()
                _CLAUDE_INCREMENTAL_STATE[p_str] = state

        if not state["user_msgs"]:
            return None

        birth_ts = float(getattr(st, "st_birthtime", 0.0) or 0.0)
        if birth_ts <= 0.0:
            birth_ts = max(0.0, st.st_mtime - 3600.0)

        return ChatSession(
            session_id=session_id,
            source="claude",
            path=path,
            mtime=st.st_mtime,
            repo_root=state["cwd"],
            user_messages=list(state["user_msgs"]),
            exchanges=[replace(ex, highlights=list(ex.highlights)) for ex in state["exchanges"]],
            decisions=list(state["decisions"]),
            touched_files=list(state["touched"]),
            edited_files=list(state["edited_files"]),
            touched_media=list(state["touched_media"]),
            reply_media=list(state["reply_media"]),
            media_mention_ts=dict(state.get("media_mention_ts") or {}),
            created_at=birth_ts,
            transcript_mtime=st.st_mtime,
            pending_questions=[dict(q) for q in (state.get("pending_questions") or [])],
            pending_question_step=int(state.get("pending_question_step", -1)),
            turn_started_at=float(state.get("last_user_input_ts") or 0.0),
        )


_CODEX_UUID_TAIL_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", re.I)
_CODEX_SYNTHETIC_USER_PREFIXES = (
    "<recommended_plugins>",
    "<environment_context>",
    "<user_instructions>",
    "<permissions instructions>",
    "<skills_instructions>",
    "<collaboration_mode>",
    "# AGENTS.md instructions",
)
_CURSOR_IMAGE_HEADER_RE = re.compile(r"^\[Image\]\s*<image_files>.*?</image_files>\s*", re.S | re.I)
_APPLY_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add) File:\s*(.+?)\s*$", re.M)


def _resolve_cursor_project_slug_to_dir(slug: str) -> str:
    """Resolve Cursor project folder slug (e.g. 'Users-dev-repos-sparemonitor') to an existing local directory."""
    raw = str(slug or "").strip().strip("-")
    if not raw or raw == "empty-window" or raw.startswith("."):
        return ""
    parts = [p for p in raw.split("-") if p]
    if not parts:
        return ""

    def _walk(base: Path, idx: int) -> str:
        if idx >= len(parts):
            return str(base) if _cached_is_dir(str(base)) else ""
        # Try longest hyphenated directory name first so repos like 'acme-waitlist' match cleanly
        max_span = min(len(parts), idx + 6)
        for end in range(max_span, idx, -1):
            cand = base / "-".join(parts[idx:end])
            if _cached_is_dir(str(cand)):
                hit = _walk(cand, end)
                if hit:
                    return hit
        return ""

    return _walk(Path("/"), 0)


def _parse_codex_transcript(path: Path) -> ChatSession | None:
    """Parse an OpenAI Codex CLI session rollout JSONL (`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`)."""
    try:
        st = path.stat()
    except OSError:
        return None

    m_uuid = _CODEX_UUID_TAIL_RE.search(path.stem)
    session_id = m_uuid.group(1) if m_uuid else path.stem
    cwd = ""
    user_msgs: list[str] = []
    exchanges: list[ChatExchange] = []
    decisions: list[str] = []
    touched: list[str] = []
    seen_files: set[str] = set()
    edited_files: list[str] = []
    seen_edited: set[str] = set()
    touched_media: list[str] = []
    seen_media: set[str] = set()
    reply_media: list[str] = []
    seen_reply_media: set[str] = set()
    mention_ts_map: dict[str, float] = {}
    last_line_ts = 0.0
    last_user_input_ts = 0.0
    saw_event_user_msgs = False
    fallback_user_items: list[tuple[float, str]] = []

    def _record_edited(fp: str, eff_ts: float) -> None:
        clean_fp = fp if os.path.isabs(fp) else (str(Path(cwd) / fp) if cwd else fp)
        if clean_fp in seen_edited:
            try:
                edited_files.remove(clean_fp)
            except ValueError:
                pass
            edited_files.append(clean_fp)
        else:
            seen_edited.add(clean_fp)
            edited_files.append(clean_fp)
            while len(edited_files) > 32:
                oldest = edited_files.pop(0)
                seen_edited.discard(oldest)
        _record_mention_ts(mention_ts_map, clean_fp, eff_ts)

    def _apply_assistant_text(text: str, eff_ts: float) -> None:
        if not exchanges or not text.strip():
            return
        clean_txt = text.strip()
        _extract_reply_media_embeds(
            clean_txt,
            seen_reply_media,
            reply_media,
            mention_ts=eff_ts,
            mention_ts_map=mention_ts_map,
        )
        exchanges[-1].raw_reply = _preserve_head_and_tail(clean_txt)
        outcome, highlights = _summarize_assistant_reply(clean_txt)
        if outcome:
            exchanges[-1].outcome = outcome
        if highlights:
            exchanges[-1].highlights = highlights
            for h in highlights:
                if h not in decisions:
                    decisions.append(h)

    try:
        for line in _iter_jsonl_head_and_tail(path):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            l_ts = _parse_iso_timestamp(obj.get("timestamp"))
            if l_ts > 0.0:
                last_line_ts = max(last_line_ts, l_ts)
            eff_ts = l_ts or last_line_ts
            typ = obj.get("type")
            pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

            if typ == "session_meta":
                sid = str(pl.get("session_id") or pl.get("id") or "").strip()
                if sid:
                    session_id = sid
                c_cand = str(pl.get("cwd") or "").strip()
                if not cwd and c_cand and _cached_is_dir(c_cand):
                    cwd = c_cand
            elif typ == "turn_context":
                c_cand = str(pl.get("cwd") or "").strip()
                if not cwd and c_cand and _cached_is_dir(c_cand):
                    cwd = c_cand
            elif typ == "event_msg":
                pt = str(pl.get("type") or "")
                if pt == "user_message":
                    saw_event_user_msgs = True
                    raw_u = str(pl.get("message") or "").strip()
                    cleaned_u = _strip_md(raw_u)
                    if not cleaned_u and (pl.get("images") or pl.get("local_images")):
                        cleaned_u = "(Sent image)"
                    if cleaned_u:
                        user_msgs.append(cleaned_u)
                        exchanges.append(ChatExchange(turn=len(user_msgs), ask=_clean_snippet(cleaned_u, 220)))
                        if eff_ts > 0.0:
                            last_user_input_ts = eff_ts
                elif pt == "agent_message":
                    _apply_assistant_text(str(pl.get("message") or ""), eff_ts)
                elif pt == "task_complete":
                    _apply_assistant_text(str(pl.get("last_agent_message") or ""), eff_ts)
            elif typ == "response_item":
                pt = str(pl.get("type") or "")
                role = str(pl.get("role") or "")
                if pt == "message" and role == "user":
                    content = pl.get("content")
                    parts = [
                        str(c.get("text") or "")
                        for c in (content if isinstance(content, list) else [])
                        if isinstance(c, dict) and c.get("type") in ("input_text", "text")
                    ]
                    raw_txt = "\n".join(parts).strip()
                    if raw_txt and not any(raw_txt.startswith(pref) for pref in _CODEX_SYNTHETIC_USER_PREFIXES):
                        fallback_user_items.append((eff_ts, raw_txt))
                elif pt == "message" and role == "assistant":
                    content = pl.get("content")
                    parts = [
                        str(c.get("text") or "")
                        for c in (content if isinstance(content, list) else [])
                        if isinstance(c, dict) and c.get("type") in ("output_text", "text")
                    ]
                    _apply_assistant_text("\n".join(parts), eff_ts)
                elif pt in ("function_call", "custom_tool_call"):
                    t_name = str(pl.get("name") or "").strip()
                    raw_args = pl.get("arguments") or pl.get("input") or ""
                    parsed_inp: Any = {}
                    if isinstance(raw_args, dict):
                        parsed_inp = raw_args
                    elif isinstance(raw_args, str) and raw_args.strip().startswith("{"):
                        try:
                            parsed_inp = json.loads(raw_args)
                        except Exception:
                            parsed_inp = {}
                    if isinstance(parsed_inp, dict):
                        for wfp in _extract_written_file_paths(t_name, parsed_inp):
                            _record_edited(wfp, eff_ts)
                    patch_blob = raw_args if isinstance(raw_args, str) else str(parsed_inp.get("patch") or parsed_inp.get("cmd") or "")
                    if "*** Update File:" in patch_blob or "*** Add File:" in patch_blob:
                        for m_fp in _APPLY_PATCH_FILE_RE.findall(patch_blob):
                            _record_edited(m_fp.strip(), eff_ts)

            _extract_workspace_mentions(line, {}, seen_files, touched, max_files=18)
            _extract_media_mentions(
                line,
                seen_media,
                touched_media,
                max_media=24,
                mention_ts=eff_ts,
                mention_ts_map=mention_ts_map,
            )
    except OSError:
        return None

    if not saw_event_user_msgs and not user_msgs and fallback_user_items:
        for u_ts, raw_txt in fallback_user_items:
            cleaned_u = _strip_md(raw_txt)
            if cleaned_u:
                user_msgs.append(cleaned_u)
                exchanges.append(ChatExchange(turn=len(user_msgs), ask=_clean_snippet(cleaned_u, 220)))
                if u_ts > 0.0:
                    last_user_input_ts = u_ts

    if not user_msgs:
        return None

    birth_ts = float(getattr(st, "st_birthtime", 0.0) or 0.0)
    if birth_ts <= 0.0:
        birth_ts = max(0.0, st.st_mtime - 3600.0)

    return ChatSession(
        session_id=session_id,
        source="codex",
        path=path,
        mtime=st.st_mtime,
        repo_root=cwd,
        user_messages=user_msgs,
        exchanges=exchanges,
        decisions=decisions,
        touched_files=touched,
        edited_files=edited_files,
        touched_media=touched_media,
        reply_media=reply_media,
        media_mention_ts=mention_ts_map,
        created_at=birth_ts,
        transcript_mtime=st.st_mtime,
        turn_started_at=last_user_input_ts,
    )


def _parse_cursor_transcript(path: Path) -> ChatSession | None:
    """Parse a Cursor agent transcript JSONL (`~/.cursor/projects/<slug>/agent-transcripts/<uuid>/<uuid>.jsonl`)."""
    try:
        st = path.stat()
    except OSError:
        return None

    session_id = path.stem
    slug = ""
    parts = path.parts
    for i, seg in enumerate(parts):
        if seg == "agent-transcripts" and i >= 1:
            slug = parts[i - 1]
            break
        if seg == "projects" and (i + 1) < len(parts):
            slug = parts[i + 1]
            break
    cwd = _resolve_cursor_project_slug_to_dir(slug) if slug else ""

    state: dict[str, Any] = {
        "ino": st.st_ino,
        "offset": 0,
        "line_num": 0,
        "cwd": cwd,
        "user_msgs": [],
        "exchanges": [],
        "decisions": [],
        "touched": [],
        "seen_files": set(),
        "edited_files": [],
        "seen_edited": set(),
        "touched_media": [],
        "seen_media": set(),
        "reply_media": [],
        "seen_reply_media": set(),
        "media_mention_ts": {},
        "last_line_ts": st.st_mtime,
        "pending_questions": [],
        "pending_question_step": -1,
        "last_user_input_ts": 0.0,
    }

    try:
        for line in _iter_jsonl_head_and_tail(path):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            # Cursor agent-transcripts omit top-level `type` and put `role: "user"|"assistant"` directly
            if "type" not in obj and obj.get("role") in ("user", "assistant"):
                obj["type"] = obj["role"]
                if obj["role"] == "user" and isinstance(obj.get("message"), dict):
                    mc = obj["message"].get("content")
                    if isinstance(mc, list):
                        for blk in mc:
                            if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                                cleaned_txt = _CURSOR_IMAGE_HEADER_RE.sub("", blk["text"]).strip()
                                blk["text"] = cleaned_txt or "(Sent image)"
                norm_line = json.dumps(obj, ensure_ascii=False)
            else:
                norm_line = line
            _consume_claude_jsonl_line(norm_line, state)
    except OSError:
        return None

    if not state["user_msgs"]:
        return None

    birth_ts = float(getattr(st, "st_birthtime", 0.0) or 0.0)
    if birth_ts <= 0.0:
        birth_ts = max(0.0, st.st_mtime - 3600.0)

    return ChatSession(
        session_id=session_id,
        source="cursor",
        path=path,
        mtime=st.st_mtime,
        repo_root=state["cwd"],
        user_messages=list(state["user_msgs"]),
        exchanges=[replace(ex, highlights=list(ex.highlights)) for ex in state["exchanges"]],
        decisions=list(state["decisions"]),
        touched_files=list(state["touched"]),
        edited_files=list(state["edited_files"]),
        touched_media=list(state["touched_media"]),
        reply_media=list(state["reply_media"]),
        media_mention_ts=dict(state.get("media_mention_ts") or {}),
        created_at=birth_ts,
        transcript_mtime=st.st_mtime,
        pending_questions=[dict(q) for q in (state.get("pending_questions") or [])],
        pending_question_step=int(state.get("pending_question_step", -1)),
        turn_started_at=float(state.get("last_user_input_ts") or 0.0),
    )


def discover_recent_chats(
    *,
    agy_brain_dir: Path | None = None,
    claude_projects_dir: Path | None = None,
    codex_sessions_dir: Path | None = None,
    cursor_projects_dir: Path | None = None,
    agy_db_path: Path | None = None,
    limit: int = 12,
) -> list[ChatSession]:
    has_custom_roots = any(
        r is not None
        for r in (agy_brain_dir, claude_projects_dir, codex_sessions_dir, cursor_projects_dir, agy_db_path)
    )
    is_default_roots = not has_custom_roots
    agy_root = agy_brain_dir if agy_brain_dir is not None else ((Path.home() / ".gemini" / "antigravity" / "brain") if is_default_roots else None)
    claude_root = claude_projects_dir if claude_projects_dir is not None else ((Path.home() / ".claude" / "projects") if is_default_roots else None)
    codex_root = codex_sessions_dir if codex_sessions_dir is not None else ((Path.home() / ".codex" / "sessions") if is_default_roots else None)
    cursor_root = cursor_projects_dir if cursor_projects_dir is not None else ((Path.home() / ".cursor" / "projects") if is_default_roots else None)
    # Hermetic tests pass custom dirs without agy_db_path; only read host DB when using default brain dir or explicit db_path
    use_db_path = agy_db_path if agy_db_path is not None else (_AGY_RUN_DB if is_default_roots else None)
    agy_states = _read_antigravity_run_states(use_db_path) if use_db_path is not None else {}
    now_ts = time.time()
    now_mono = time.monotonic()
    if is_default_roots:
        with _CTX_CACHE_LOCK:
            res_hit = _DISCOVER_RECENT_RESULT_CACHE.get(limit)
            if res_hit is not None and (now_mono - res_hit[0]) < 0.11:
                return list(res_hit[1])

    running_dispatch_started: dict[str, float] = {}
    try:
        from .dispatch import get_running_dispatch_started_map

        running_dispatch_started = get_running_dispatch_started_map()
    except Exception:
        running_dispatch_started = {}
    running_dispatch_sids: set[str] = set(running_dispatch_started.keys())

    def _compute_sort_mt(kind: str, sid: str, raw_mt: float) -> float:
        sort_mt = raw_mt
        if kind == "antigravity":
            st_info = agy_states.get(sid)
            if st_info:
                db_fresh = max(st_info["mod_ts"], st_info["user_ts"])
                is_status_running = bool(st_info.get("status_running"))
                if is_status_running and (now_ts - max(sort_mt, db_fresh)) <= max(900, CHAT_ACTIVE_TTL_SECONDS):
                    sort_mt = max(
                        sort_mt,
                        db_fresh,
                        now_ts if (now_ts - max(sort_mt, db_fresh)) > 900 else 0.0,
                    )
                elif db_fresh > sort_mt and (st_info["running"] or st_info["user_ts"] > raw_mt + 1.0) and (now_ts - db_fresh) <= 900:
                    sort_mt = db_fresh
        if sid in running_dispatch_sids:
            sort_mt = max(sort_mt, now_ts)
        return sort_mt

    candidates: list[tuple[float, int, int, str, str]] = []
    used_hot_index = False

    if is_default_roots:
        try:
            agy_dir_ns = os.stat(agy_root).st_mtime_ns if (agy_root and os.path.isdir(agy_root)) else -1
        except OSError:
            agy_dir_ns = -1
        try:
            claude_dir_ns = os.stat(claude_root).st_mtime_ns if (claude_root and os.path.isdir(claude_root)) else -1
        except OSError:
            claude_dir_ns = -1
        try:
            codex_dir_ns = os.stat(codex_root).st_mtime_ns if (codex_root and os.path.isdir(codex_root)) else -1
        except OSError:
            codex_dir_ns = -1
        try:
            cursor_dir_ns = os.stat(cursor_root).st_mtime_ns if (cursor_root and os.path.isdir(cursor_root)) else -1
        except OSError:
            cursor_dir_ns = -1

        with _CTX_CACHE_LOCK:
            idx = _DISCOVER_CHATS_INDEX_CACHE
            can_use_hot = (
                (now_mono - float(idx["swept_at"])) < 5.0
                and idx["agy_dir_ns"] == agy_dir_ns
                and idx["claude_dir_ns"] == claude_dir_ns
                and idx.get("codex_dir_ns", -1) == codex_dir_ns
                and idx.get("cursor_dir_ns", -1) == cursor_dir_ns
                and bool(idx["cold_entries"])
            )
            if can_use_hot:
                cold_snapshot = list(idx["cold_entries"])
                hot_paths = set(idx["hot_paths"])
                agy_paths_map = dict(idx["agy_paths"])
                claude_sub_ns = dict(idx["claude_sub_ns"])
            else:
                cold_snapshot = []
                hot_paths = set()
                agy_paths_map = {}
                claude_sub_ns = {}

        if can_use_hot:
            # Check if any Claude project subdir mtime changed (catches brand-new .jsonl file instantly)
            subdir_mutated = False
            for sub_p, prev_ns in claude_sub_ns.items():
                try:
                    if os.stat(sub_p).st_mtime_ns != prev_ns:
                        subdir_mutated = True
                        break
                except OSError:
                    subdir_mutated = True
                    break

            if not subdir_mutated:
                used_hot_index = True
                for sid in running_dispatch_sids:
                    if sid in agy_paths_map:
                        hot_paths.add(agy_paths_map[sid])
                for sid, st_info in agy_states.items():
                    if (st_info.get("running") or st_info.get("status_running")) and sid in agy_paths_map:
                        hot_paths.add(agy_paths_map[sid])

                for base_mt, mt_ns, fsz, kind, p_str, sid in cold_snapshot:
                    if p_str in hot_paths:
                        try:
                            st = os.stat(p_str)
                            base_mt = st.st_mtime
                            mt_ns = st.st_mtime_ns
                            fsz = st.st_size
                        except OSError:
                            continue
                    candidates.append((_compute_sort_mt(kind, sid, base_mt), mt_ns, fsz, kind, p_str))

    if not used_hot_index:
        raw_entries: list[tuple[float, int, int, str, str, str]] = []
        new_agy_paths: dict[str, str] = {}
        new_claude_sub_ns: dict[str, int] = {}

        if agy_root and os.path.isdir(agy_root):
            try:
                with os.scandir(agy_root) as it:
                    for entry in it:
                        if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
                            continue
                        t_str = f"{entry.path}/.system_generated/logs/transcript.jsonl"
                        try:
                            st = os.stat(t_str)
                            sid = entry.name
                            new_agy_paths[sid] = t_str
                            raw_entries.append((st.st_mtime, st.st_mtime_ns, st.st_size, "antigravity", t_str, sid))
                            candidates.append((_compute_sort_mt("antigravity", sid, st.st_mtime), st.st_mtime_ns, st.st_size, "antigravity", t_str))
                        except OSError:
                            pass
            except OSError:
                pass

        if claude_root and os.path.isdir(claude_root):
            try:
                with os.scandir(claude_root) as it:
                    for p_entry in it:
                        if p_entry.name.startswith(".") or not p_entry.is_dir(follow_symlinks=False):
                            continue
                        try:
                            new_claude_sub_ns[p_entry.path] = p_entry.stat(follow_symlinks=False).st_mtime_ns
                            with os.scandir(p_entry.path) as sub_it:
                                for f_entry in sub_it:
                                    if f_entry.name.endswith(".jsonl") and not f_entry.name.startswith("."):
                                        try:
                                            st = f_entry.stat(follow_symlinks=False)
                                            sid = Path(f_entry.name).stem
                                            raw_entries.append((st.st_mtime, st.st_mtime_ns, st.st_size, "claude", f_entry.path, sid))
                                            candidates.append((_compute_sort_mt("claude", sid, st.st_mtime), st.st_mtime_ns, st.st_size, "claude", f_entry.path))
                                        except OSError:
                                            pass
                        except OSError:
                            pass
            except OSError:
                pass

        if codex_root and os.path.isdir(codex_root):
            try:
                for root_dir, dirnames, filenames in os.walk(codex_root):
                    dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                    new_claude_sub_ns[root_dir] = os.stat(root_dir).st_mtime_ns
                    for fname in filenames:
                        if not fname.endswith(".jsonl") or fname.startswith("."):
                            continue
                        fpath = os.path.join(root_dir, fname)
                        try:
                            st = os.stat(fpath)
                            stem = Path(fname).stem
                            m_u = _CODEX_UUID_TAIL_RE.search(stem)
                            sid = m_u.group(1) if m_u else stem
                            raw_entries.append((st.st_mtime, st.st_mtime_ns, st.st_size, "codex", fpath, sid))
                            candidates.append((_compute_sort_mt("codex", sid, st.st_mtime), st.st_mtime_ns, st.st_size, "codex", fpath))
                        except OSError:
                            pass
            except OSError:
                pass

        if cursor_root and os.path.isdir(cursor_root):
            try:
                with os.scandir(cursor_root) as it:
                    for p_entry in it:
                        if p_entry.name.startswith(".") or not p_entry.is_dir(follow_symlinks=False):
                            continue
                        at_dir = os.path.join(p_entry.path, "agent-transcripts")
                        if not os.path.isdir(at_dir):
                            continue
                        try:
                            new_claude_sub_ns[at_dir] = os.stat(at_dir).st_mtime_ns
                            for root_dir, dirnames, filenames in os.walk(at_dir):
                                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                                for fname in filenames:
                                    if not fname.endswith(".jsonl") or fname.startswith("."):
                                        continue
                                    fpath = os.path.join(root_dir, fname)
                                    try:
                                        st = os.stat(fpath)
                                        sid = Path(fname).stem
                                        raw_entries.append((st.st_mtime, st.st_mtime_ns, st.st_size, "cursor", fpath, sid))
                                        candidates.append((_compute_sort_mt("cursor", sid, st.st_mtime), st.st_mtime_ns, st.st_size, "cursor", fpath))
                                    except OSError:
                                        pass
                        except OSError:
                            pass
            except OSError:
                pass

        if is_default_roots:
            raw_sorted = sorted(raw_entries, key=lambda t: t[0], reverse=True)
            hot_set = {t[4] for t in raw_sorted[:28]}
            try:
                a_ns = os.stat(agy_root).st_mtime_ns if (agy_root and os.path.isdir(agy_root)) else -1
            except OSError:
                a_ns = -1
            try:
                c_ns = os.stat(claude_root).st_mtime_ns if (claude_root and os.path.isdir(claude_root)) else -1
            except OSError:
                c_ns = -1
            try:
                cx_ns = os.stat(codex_root).st_mtime_ns if (codex_root and os.path.isdir(codex_root)) else -1
            except OSError:
                cx_ns = -1
            try:
                cu_ns = os.stat(cursor_root).st_mtime_ns if (cursor_root and os.path.isdir(cursor_root)) else -1
            except OSError:
                cu_ns = -1
            with _CTX_CACHE_LOCK:
                _DISCOVER_CHATS_INDEX_CACHE.update(
                    {
                        "swept_at": now_mono,
                        "agy_dir_ns": a_ns,
                        "claude_dir_ns": c_ns,
                        "codex_dir_ns": cx_ns,
                        "cursor_dir_ns": cu_ns,
                        "claude_sub_ns": new_claude_sub_ns,
                        "agy_paths": new_agy_paths,
                        "cold_entries": raw_sorted,
                        "hot_paths": hot_set,
                    }
                )

    candidates.sort(key=lambda t: t[0], reverse=True)
    sessions: list[ChatSession] = []
    for _, mtime_ns, fsize, kind, p_str in candidates[: limit * 3]:
        with _CTX_CACHE_LOCK:
            cached = _TRANSCRIPT_CACHE.get(p_str)
        if cached is not None and cached[0] == mtime_ns and cached[1] == fsize:
            parsed = cached[2]
        else:
            p_obj = Path(p_str)
            if kind == "antigravity":
                parsed = _parse_antigravity_transcript(p_obj)
            elif kind == "codex":
                parsed = _parse_codex_transcript(p_obj)
            elif kind == "cursor":
                parsed = _parse_cursor_transcript(p_obj)
            else:
                parsed = _parse_claude_transcript(p_obj)
            with _CTX_CACHE_LOCK:
                if len(_TRANSCRIPT_CACHE) > 512:
                    _TRANSCRIPT_CACHE.clear()
                _TRANSCRIPT_CACHE[p_str] = (mtime_ns, fsize, parsed)
        if parsed is not None:
            base_mt = parsed.transcript_mtime or parsed.mtime
            in_dispatch = parsed.session_id in running_dispatch_sids
            if parsed.source == "antigravity" and agy_states:
                st_info = agy_states.get(parsed.session_id)
                if st_info:
                    db_mod_ts = st_info["mod_ts"]
                    db_user_ts = st_info["user_ts"]
                    db_fresh_ts = max(db_mod_ts, db_user_ts)
                    eff_base = max(base_mt, db_fresh_ts)
                    is_status_running = bool(st_info.get("status_running"))
                    db_step_cnt = int(st_info.get("step_count") or 0)
                    has_unflushed_step = bool(
                        is_status_running
                        and db_step_cnt > 0
                        and parsed.transcript_last_step >= 0
                        and db_step_cnt > (parsed.transcript_last_step + 1)
                    )
                    # Only extend past 15m (up to 1h) when Antigravity actually bumped step_count ahead of transcript.jsonl;
                    # zombie RUNNING rows with no step progress and >15m silence must NOT stay stuck loading for an hour!
                    running_window = max(900, CHAT_ACTIVE_TTL_SECONDS) if has_unflushed_step else 900
                    db_running = bool(st_info["running"] and (now_ts - eff_base) <= running_window)
                    db_step_advanced = bool(db_running and has_unflushed_step)
                    db_newer_user_raw = bool(
                        (db_user_ts > base_mt + 1.0 and (now_ts - db_user_ts) <= 900)
                        or (
                            st_info["last_user_step"] >= 0
                            and parsed.transcript_last_step >= 0
                            and st_info["last_user_step"] > parsed.transcript_last_step
                            and (now_ts - eff_base) <= 900
                        )
                    )
                    # Only treat a newer DB user-input timestamp as pending if the engine is still running
                    # or within a short 8s commit grace window; if Antigravity already flipped back to IDLE,
                    # the turn stopped (usage limit / error / cancelled) and must NOT perma-load!
                    db_recent_grace = (now_ts - eff_base) <= 8.0
                    db_newer_user = bool(db_newer_user_raw and (db_running or db_recent_grace))
                    db_title = str(st_info.get("title") or "").strip()
                    dispatch_ts = float(running_dispatch_started.get(parsed.session_id) or 0.0)
                    if parsed.pending_questions and not db_newer_user and not in_dispatch:
                        # Antigravity keeps CASCADE_RUN_STATUS_RUNNING while an ask_question widget awaits user input.
                        # This thread is waiting ON THE USER, not on the agent!
                        parsed = replace(
                            parsed,
                            mtime=max(base_mt, db_mod_ts),
                            engine_running=False,
                            engine_idle_confirmed=False,
                            stop_reason="",
                            client_reply_pending=False,
                            native_title=db_title or parsed.native_title,
                        )
                    elif db_running or db_newer_user or in_dispatch:
                        # Anchor unflushed external runs on a STABLE first-seen timestamp instead of now_ts,
                        # so s.mtime never churns every 0.5s tick and the Waiting pill counter never resets!
                        ext_run_anchor = 0.0
                        if has_unflushed_step and (now_ts - eff_base) > 900:
                            ext_key = (parsed.session_id, db_step_cnt, round(eff_base, 1))
                            with _CTX_CACHE_LOCK:
                                if len(_AGY_EXTERNAL_RUN_START) > 128:
                                    _AGY_EXTERNAL_RUN_START.clear()
                                ext_run_anchor = _AGY_EXTERNAL_RUN_START.setdefault(ext_key, now_ts)
                        active_mt = max(base_mt, db_fresh_ts, dispatch_ts, ext_run_anchor)
                        wait_start = float(parsed.turn_started_at or 0.0)
                        if db_newer_user or db_step_advanced:
                            if db_user_ts > base_mt:
                                wait_start = db_user_ts
                            elif ext_run_anchor > 0.0:
                                wait_start = ext_run_anchor
                            elif dispatch_ts > 0.0:
                                wait_start = dispatch_ts
                            else:
                                wait_start = max(wait_start, db_fresh_ts)
                        if dispatch_ts > wait_start:
                            wait_start = dispatch_ts
                        if wait_start <= 0.0:
                            wait_start = db_user_ts if (db_user_ts > 0.0 and (now_ts - db_user_ts) <= running_window) else active_mt
                        parsed = replace(
                            parsed,
                            mtime=active_mt,
                            engine_running=True,
                            engine_idle_confirmed=False,
                            stop_reason="",
                            client_reply_pending=bool(db_newer_user or db_step_advanced),
                            native_title=db_title or parsed.native_title,
                            turn_started_at=wait_start,
                        )
                    else:
                        with _CTX_CACHE_LOCK:
                            for k in [k for k in _AGY_EXTERNAL_RUN_START if k[0] == parsed.session_id]:
                                _AGY_EXTERNAL_RUN_START.pop(k, None)
                        idle_confirmed = (not db_recent_grace)
                        stopped_reason = (
                            "Antigravity stopped before replying — you may have hit a usage limit or error. Switch models or send again."
                            if (idle_confirmed and db_newer_user_raw)
                            else ""
                        )
                        # Keep mtime monotonically non-decreasing across RUNNING -> IDLE (allow up to 15s DB flush lag
                        # after transcript.jsonl without letting stale metadata touches rejuvenate old chats)
                        idle_db_mt = db_mod_ts if (db_mod_ts > base_mt and (db_mod_ts - base_mt) <= 15.0) else 0.0
                        parsed = replace(
                            parsed,
                            mtime=max(base_mt, idle_db_mt, db_fresh_ts if db_newer_user_raw else 0.0),
                            engine_running=False,
                            engine_idle_confirmed=idle_confirmed,
                            stop_reason=stopped_reason,
                            client_reply_pending=False,
                            native_title=db_title or parsed.native_title,
                        )
                elif in_dispatch:
                    dispatch_ts = float(running_dispatch_started.get(parsed.session_id) or base_mt)
                    parsed = replace(
                        parsed,
                        mtime=max(base_mt, dispatch_ts),
                        engine_running=True,
                        client_reply_pending=False,
                        turn_started_at=max(float(parsed.turn_started_at or 0.0), dispatch_ts),
                    )
                else:
                    parsed = replace(parsed, mtime=base_mt, engine_running=False, client_reply_pending=False)
            elif in_dispatch:
                dispatch_ts = float(running_dispatch_started.get(parsed.session_id) or base_mt)
                parsed = replace(
                    parsed,
                    mtime=max(base_mt, dispatch_ts),
                    engine_running=True,
                    client_reply_pending=False,
                    turn_started_at=max(float(parsed.turn_started_at or 0.0), dispatch_ts),
                )
            else:
                parsed = replace(parsed, mtime=base_mt, engine_running=False, client_reply_pending=False)
            sessions.append(parsed)
        if len(sessions) >= limit:
            break
    sessions.sort(key=lambda s: float(s.mtime or 0.0), reverse=True)
    if is_default_roots:
        with _CTX_CACHE_LOCK:
            if len(_DISCOVER_RECENT_RESULT_CACHE) > 16:
                _DISCOVER_RECENT_RESULT_CACHE.clear()
            _DISCOVER_RECENT_RESULT_CACHE[limit] = (time.monotonic(), list(sessions))
    return sessions


def _parse_porcelain_branch_and_dirty(porcelain_out: str) -> tuple[str, list[str]]:
    """Parse `git status --porcelain -b` output into `(branch, dirty_lines)` from 1 single git call."""
    branch = ""
    dirty: list[str] = []
    for raw_line in porcelain_out.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("## "):
            hdr = line[3:].strip()
            if hdr.startswith("HEAD (") or hdr.startswith("No commits yet on "):
                branch = hdr.replace("No commits yet on ", "").split()[0].strip()
            else:
                branch = hdr.split("...", 1)[0].split()[0].strip()
        elif len(dirty) < 12:
            dirty.append(line)
    return branch, dirty


def _git_summary(repo_root: Path) -> dict[str, Any]:
    git_dir = repo_root / ".git"
    git_dir_str = str(git_dir)
    if not os.path.exists(git_dir_str):
        return {"branch": "", "commits": [], "dirty": []}

    root_str = str(repo_root)
    now = time.time()
    head_mtime = 0
    idx_mtime = 0
    try:
        head_mtime = os.stat(f"{git_dir_str}/HEAD").st_mtime_ns
    except OSError:
        pass
    try:
        idx_mtime = os.stat(f"{git_dir_str}/index").st_mtime_ns
    except OSError:
        pass

    touch_mt = round(_repo_touch_mtime(repo_root), 2)
    with _CTX_CACHE_LOCK:
        cached = _GIT_SUMMARY_CACHE.get(root_str)
    # Reuse cached git summary up to 300s (5m) when .git/HEAD, .git/index, AND shallow repo touch mtime are unchanged!
    # Invalidates in 0ms the instant any file, commit, or staging index in the repo changes.
    if cached is not None and cached[1] == head_mtime and cached[2] == idx_mtime:
        age_s = now - cached[0]
        if age_s < 3.5 or (cached[3] == touch_mt and age_s < 300.0):
            return cached[4]

    out: dict[str, Any] = {"branch": "", "commits": [], "dirty": []}
    try:
        porcelain = subprocess.check_output(
            ["git", "-C", root_str, "status", "--porcelain", "-b"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        )
        parsed_branch, parsed_dirty = _parse_porcelain_branch_and_dirty(porcelain)
        out["dirty"] = parsed_dirty
        # Reuse cached commit log when HEAD & index haven't changed (1 subprocess instead of 3!)
        if cached is not None and cached[1] == head_mtime and cached[2] == idx_mtime and (now - cached[0]) < 300.0:
            out["branch"] = parsed_branch or cached[4].get("branch", "")
            out["commits"] = list(cached[4].get("commits", []))
        else:
            out["branch"] = parsed_branch
            if not out["branch"] or out["branch"] == "HEAD":
                out["branch"] = subprocess.check_output(
                    ["git", "-C", root_str, "rev-parse", "--abbrev-ref", "HEAD"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=1.5,
                ).strip()
            log = subprocess.check_output(
                ["git", "-C", root_str, "log", "-n", "6", "--pretty=format:%h · %s (%cr)"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            ).strip()
            out["commits"] = [l for l in log.splitlines() if l.strip()]
    except Exception:
        pass
    with _CTX_CACHE_LOCK:
        _GIT_SUMMARY_CACHE[root_str] = (now, head_mtime, idx_mtime, touch_mt, out)
    return out


def _discover_repo_docs(repo_root: Path) -> list[DocSummary]:
    """Return DocSummary items ranked by startup doc importance."""
    return scan_startup_docs(repo_root, max_docs=8)


def _relative_touched(session: ChatSession) -> tuple[list[str], list[str]]:
    """Split touched files into (md_docs, code_files) relative to session.repo_root when possible.

    md_docs ONLY includes .md files explicitly created or edited by write/edit tool calls in this session
    (never incidental mentions from rg/ls/read_file output or internal brain/memory files).
    """
    docs: list[str] = []
    code: list[str] = []
    root = session.repo_root
    edited = list(getattr(session, "edited_files", []) or [])
    for f in edited:
        if not f or _is_internal_md_path(f):
            continue
        rel = f[len(root) :].lstrip("/") if (root and f.startswith(root)) else Path(f).name
        if rel.lower().endswith(".md"):
            if rel not in docs and len(docs) < 8:
                docs.append(rel)
        else:
            if rel not in code and len(code) < 8:
                code.append(rel)
    for f in session.touched_files:
        rel = f[len(root) :].lstrip("/") if (root and f.startswith(root)) else Path(f).name
        if rel.lower().endswith(".md"):
            continue
        if rel not in code and len(code) < 8:
            code.append(rel)
    return docs, code


def _extract_session_test_url(session: ChatSession) -> str:
    """Find the most recent local preview URL mentioned in this session (ignoring Mindboard's own :8844)."""
    for ex in reversed(session.exchanges[-6:]):
        blob = f"{ex.raw_reply or ex.outcome}\n{ex.ask}"
        for m in reversed(list(re.finditer(r"https?://(?:127\.0\.0\.1|localhost)(?::\d+)?[^\s)`'\"<>]*", blob, re.IGNORECASE))):
            url = m.group(0).rstrip(".,;:!?)'\"`")
            if ":8844" in url:
                continue
            return url
    return ""


def discover_chat_markdown_docs(session: ChatSession, *, max_items: int = 6) -> list[dict[str, Any]]:
    """Collect live .md files edited/created in this chat (both repo .md files and Antigravity artifacts), newest first."""
    candidates: list[dict[str, Any]] = []
    seen_resolved: set[str] = set()
    root = str(session.repo_root or "").strip()

    def _first_heading(p: Path) -> tuple[str, int]:
        try:
            raw = p.read_text(encoding="utf-8", errors="ignore")
            size = len(raw)
            for ln in raw.splitlines()[:24]:
                s = ln.strip()
                if s.startswith("#"):
                    heading = re.sub(r"^#+\s*", "", s).strip()
                    if heading:
                        return heading[:110], size
            return p.stem.replace("-", " ").replace("_", " ").strip()[:80], size
        except OSError:
            return p.stem, 0

    # 1. Strictly .md files explicitly created or edited by write/edit tool calls in this session
    # (NEVER raw transcript mentions from rg/ls/read_file or internal brain/memory files!)
    for raw_f in list(getattr(session, "edited_files", []) or []):
        if not raw_f or not str(raw_f).lower().endswith(".md"):
            continue
        if _is_internal_md_path(str(raw_f)):
            continue
        p = Path(raw_f)
        if not p.is_absolute() and root:
            p = Path(root) / p
        try:
            rp = p.resolve()
        except OSError:
            continue
        rkey = str(rp)
        if _is_internal_md_path(rkey) or rkey in seen_resolved or not rp.is_file():
            continue
        try:
            st = rp.stat()
        except OSError:
            continue
        # Only include files inside the session repo root (safe for /api/doc?root=...)
        if root:
            try:
                rel = str(rp.relative_to(Path(root).resolve()))
                doc_root = str(Path(root).resolve())
            except ValueError:
                rel = rp.name
                doc_root = str(rp.parent)
        else:
            rel = rp.name
            doc_root = str(rp.parent)
        seen_resolved.add(rkey)
        title, size = _first_heading(rp)
        candidates.append(
            {
                "path": rel,
                "root": doc_root,
                "name": rp.name,
                "title": title,
                "mtime": float(st.st_mtime),
                "size": size,
                "is_artifact": False,
                "bubble_id": "",
            }
        )

    # 2. User-facing Antigravity .md artifacts produced in this chat
    for art in discover_chat_artifacts(session, max_items=4):
        try:
            rp = art.path.resolve()
        except OSError:
            continue
        rkey = str(rp)
        if rkey in seen_resolved:
            continue
        seen_resolved.add(rkey)
        aid = f"art-{session.session_id[:6]}-{re.sub(r'[^a-z0-9]+', '-', art.path.stem.lower()).strip('-')[:34]}"
        candidates.append(
            {
                "path": art.doc_rel_path,
                "root": art.doc_root_str,
                "name": art.path.name,
                "title": (art.full_title or art.title or art.path.stem)[:110],
                "mtime": float(art.mtime),
                "size": len(art.raw_content or ""),
                "is_artifact": True,
                "bubble_id": aid,
            }
        )

    # Sort newest edited first; prefer repo file on mtime tie
    candidates.sort(key=lambda x: (x["mtime"], 0 if x["is_artifact"] else 1), reverse=True)

    # Deduplicate mirrored artifact + repo copies that share the exact same heading and near-identical length
    deduped: list[dict[str, Any]] = []
    seen_title_keys: list[tuple[str, int]] = []
    for item in candidates:
        tkey = re.sub(r"[^a-z0-9]+", "", (item.get("title") or "").lower())
        sz = int(item.get("size") or 0)
        is_mirror_dup = False
        if tkey and sz > 120:
            for prev_t, prev_sz in seen_title_keys:
                same_heading = prev_t == tkey or (min(len(prev_t), len(tkey)) >= 20 and (prev_t.startswith(tkey) or tkey.startswith(prev_t)))
                if same_heading and prev_sz > 0 and abs(sz - prev_sz) / max(sz, prev_sz) <= 0.15:
                    is_mirror_dup = True
                    break
        if is_mirror_dup:
            continue
        if tkey:
            seen_title_keys.append((tkey, sz))
        deduped.append(dict(item))
        if len(deduped) >= max_items:
            break
    return deduped


def _resolve_session_test_url(session: Any, visuals: list[dict[str, Any]] | None = None) -> str:
    url = _extract_session_test_url(session)
    if url:
        return url
    vis_list = visuals if visuals is not None else discover_chat_visuals(session, max_items=8)
    for vis_item in vis_list:
        if vis_item.get("kind") == "html" and vis_item.get("preview_url"):
            return str(vis_item["preview_url"])
    return ""


def _session_digest_payload(
    session: ChatSession,
    *,
    enable_ai: bool = False,
    trigger_ai_async: bool = True,
    on_ai_ready: Callable[[], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    md_docs, code_files = _relative_touched(session)
    recent_ex = list(reversed(session.exchanges[-6:]))

    last_ex = session.exchanges[-1] if session.exchanges else None
    is_working = _is_session_working(session)
    turn_stopped, stop_reason = _detect_session_stop(session)

    visuals = discover_chat_visuals(session, max_items=8)
    markdown_docs = discover_chat_markdown_docs(session, max_items=6)
    latest_visual_mtime = float(visuals[0]["mtime"]) if visuals else 0.0

    latest_test_url = _resolve_session_test_url(session, visuals)
    latest_ask_raw = (last_ex.ask if last_ex and last_ex.ask else "") or (session.user_messages[-1] if session.user_messages else "")
    latest_wip = (last_ex.wip_note if last_ex else "") or ""
    latest_reply_raw = str((last_ex.raw_reply or last_ex.outcome) if last_ex else "").strip()
    effective_turns = len(session.user_messages)
    pending_dispatched_msg = ""
    try:
        from mindboard.dispatch import get_pending_dispatch_prompt

        pending_dispatched_msg, eff_t = get_pending_dispatch_prompt(
            session.session_id,
            current_turns=effective_turns,
            latest_user_message=latest_ask_raw,
        )
        if pending_dispatched_msg:
            latest_ask_raw = pending_dispatched_msg
            effective_turns = eff_t
            latest_reply_raw = ""
            latest_wip = ""
            is_working = True
    except Exception:
        pass
    is_client_pending = bool(session.client_reply_pending or pending_dispatched_msg)
    if is_client_pending:
        latest_wip = ""
        latest_reply_raw = ""
    working_phase = _resolve_working_phase(
        is_working,
        wip_note=latest_wip,
        latest_reply=latest_reply_raw,
        client_reply_pending=is_client_pending,
    )
    native_clean = session._clean_native_title(46)

    def _pick_clean_title(*cands: str) -> str:
        for cand in cands:
            c = str(cand or "").strip()
            if c and len(c) >= 4 and not looks_like_raw_prompt_title(c, latest_ask_raw):
                return c
        return ""

    fast_title_res: dict[str, Any] | None = None
    ai_sum: dict[str, Any] | None = None
    turn_brief: dict[str, Any] | None = None
    exp_future: dict[str, Any] | None = None
    ai_status = "local"
    if enable_ai:
        turn_pairs = [(ex.ask, ex.outcome) for ex in session.exchanges if ex.outcome]
        # Synthesize 'Next Prompt Picks' & 'What Just Happened' FIRST at top GPU priority — NEVER queue behind chat_summary!
        completed_pairs = [
            (ex.ask, ex.raw_reply or ex.outcome)
            for ex in session.exchanges
            if len((ex.raw_reply or ex.outcome).strip()) >= 20
        ]
        is_hot_session = (time.time() - float(session.mtime or 0.0)) < 240.0
        # Read cached chat_summary first without spawning a GPU worker yet so Next Prompt Picks claims the GPU first!
        ai_sum = get_cached_chat_summary(
            session.session_id,
            turn_pairs or [(ex.ask, ex.outcome) for ex in session.exchanges],
            md_docs + code_files,
            repo_name=session.repo_name,
            repo_root=session.repo_root,
            trigger_async=False,
        )
        base_clean_title = _pick_clean_title(
            (ai_sum or {}).get("headline") or "",
            native_clean if effective_turns <= 1 else "",
            session.title,
        )
        if is_working:
            # Hold Next Prompt Picks until the agent finishes its response in chat,
            # BUT synthesize a crisp AI topic title immediately so Turn-1 / in-flight headers are instantly readable!
            fast_title_res = get_cached_thread_title(
                session.session_id,
                latest_ask_raw,
                pending_questions=session.pending_questions,
                wip_note=latest_wip,
                last_reply=latest_reply_raw,
                touched=md_docs + code_files,
                repo_name=session.repo_name,
                repo_root=session.repo_root,
                source_turns=effective_turns,
                trigger_async=trigger_ai_async,
                on_ready=on_ai_ready,
            )
            if completed_pairs:
                turn_brief = get_cached_turn_brief(
                    session.session_id,
                    completed_pairs[-2:],
                    repo_root=session.repo_root,
                    trigger_async=False,
                )
            prev_future = get_cached_thread_future(
                session.session_id,
                completed_pairs[-2:],
                md_docs + code_files,
                all_asks=[ex.ask for ex in session.exchanges if ex.ask] + ([pending_dispatched_msg] if pending_dispatched_msg else []),
                raw_title=(fast_title_res.get("title") or "") or base_clean_title or session.title,
                decision="",
                live_test_url=latest_test_url,
                source_turns=effective_turns,
                source_mtime=session.mtime,
                repo_name=session.repo_name,
                repo_root=session.repo_root,
                trigger_async=False,
            )
            prev_same_turn_title = (
                str((prev_future or {}).get("plain_title") or "")
                if (
                    prev_future
                    and not prev_future.get("is_stale")
                    and int(prev_future.get("source_turns") or 0) == effective_turns
                    and prev_future.get("ready")
                )
                else ""
            )
            working_title = _pick_clean_title(
                fast_title_res.get("title") if fast_title_res.get("ready") else "",
                prev_same_turn_title,
                native_clean if effective_turns <= 1 else "",
                fast_title_res.get("title") or "",
                base_clean_title,
                session.title,
            ) or session.title
            exp_future = {
                **(prev_future or {}),
                "session_id": session.session_id,
                "plain_title": working_title,
                "title_ready": bool(fast_title_res.get("ready") or prev_same_turn_title or (native_clean and effective_turns <= 1)),
                "prompts": [],
                "ready": False,
                "is_stale": True,
                "agent_responding": True,
                "working_phase": working_phase,
                "client_reply_pending": is_client_pending,
                "wip_note": latest_wip,
            }
        elif turn_stopped or (last_ex and len(latest_reply_raw) < 15):
            # Latest turn has NO reply yet (e.g. ask_question pause on Turn 1, or stopped before replying) —
            # NEVER synthesize fake "It worked!" picks, AND DO synthesize a crisp AI topic title immediately!
            fast_title_res = get_cached_thread_title(
                session.session_id,
                latest_ask_raw,
                pending_questions=session.pending_questions,
                wip_note=latest_wip,
                last_reply=latest_reply_raw,
                touched=md_docs + code_files,
                repo_name=session.repo_name,
                repo_root=session.repo_root,
                source_turns=effective_turns,
                trigger_async=trigger_ai_async,
                on_ready=on_ai_ready,
            )
            pending_title = _pick_clean_title(
                fast_title_res.get("title") if fast_title_res.get("ready") else "",
                native_clean if effective_turns <= 1 else "",
                fast_title_res.get("title") or "",
                base_clean_title,
                session.title,
            ) or session.title
            last_ask_clean = _clean_snippet(last_ex.ask, 180) if last_ex else ""
            retry_prompts = (
                [
                    {
                        "label": "Retry last ask",
                        "prompt": f"The previous turn stopped before replying. Please go ahead and handle my last request: {last_ask_clean}" if last_ask_clean else "The previous turn stopped before replying. Please go ahead and pick up my last request.",
                    },
                    {
                        "label": "Check what blocked",
                        "prompt": "Tell me briefly what blocked the last turn and what you need from me to continue.",
                    },
                ]
                if turn_stopped
                else []
            )
            exp_future = {
                "session_id": session.session_id,
                "plain_title": pending_title,
                "title_ready": bool(fast_title_res.get("ready") or (native_clean and effective_turns <= 1)),
                "plain_where": stop_reason or "Waiting for the agent to reply before building Next Prompt Picks.",
                "is_done": False,
                "prompts": retry_prompts,
                "ready": bool(turn_stopped),
                "is_stale": not bool(turn_stopped),
                "turn_stopped": bool(turn_stopped),
                "source_turns": effective_turns,
                "source_mtime": round(float(session.mtime or 0.0), 2),
                "provider": "recovery" if turn_stopped else "pending",
            }
        else:
            future_pairs = completed_pairs[-2:] if completed_pairs else [
                (ex.ask, ex.raw_reply or ex.outcome) for ex in session.exchanges[-2:]
            ]
            fallback_dec = str(((ai_sum or {}).get("next_up") or [""])[0] or "")
            # Read any already-cached fast AI title for THIS exact turn (e.g. synthesized while the agent was working)
            # so a Turn 2+ thread never flashes Turn 1's old title while fused/future synthesis finishes!
            cached_turn_title_res = get_cached_thread_title(
                session.session_id,
                latest_ask_raw,
                pending_questions=session.pending_questions,
                wip_note=latest_wip,
                last_reply=latest_reply_raw,
                touched=md_docs + code_files,
                repo_name=session.repo_name,
                repo_root=session.repo_root,
                source_turns=effective_turns,
                trigger_async=False,
            )
            turn_raw_title = _pick_clean_title(
                cached_turn_title_res.get("title") if cached_turn_title_res.get("ready") else "",
                (cached_turn_title_res.get("title") or "") if effective_turns > 1 else "",
                base_clean_title,
                session.title,
            ) or session.title
            if completed_pairs:
                # Single-pass streaming synthesis: flushes What Just Changed mid-stream (~2.5s) & Next Prompt Picks (~4.8s)!
                turn_brief, exp_future = synthesize_active_turn_fused(
                    session.session_id,
                    completed_pairs[-2:],
                    md_docs + code_files,
                    all_asks=[ex.ask for ex in session.exchanges if ex.ask],
                    raw_title=turn_raw_title,
                    fallback_decision=fallback_dec,
                    live_test_url=latest_test_url,
                    source_turns=effective_turns,
                    source_mtime=session.mtime,
                    repo_name=session.repo_name,
                    repo_root=session.repo_root,
                    trigger_async=trigger_ai_async,
                    priority_level=2 if is_hot_session else 1,
                    on_ready=on_ai_ready,
                )
            else:
                exp_future = get_cached_thread_future(
                    session.session_id,
                    future_pairs,
                    md_docs + code_files,
                    all_asks=[ex.ask for ex in session.exchanges if ex.ask],
                    raw_title=turn_raw_title,
                    decision=fallback_dec,
                    live_test_url=latest_test_url,
                    source_turns=effective_turns,
                    source_mtime=session.mtime,
                    repo_name=session.repo_name,
                    repo_root=session.repo_root,
                    trigger_async=trigger_ai_async,
                    priority_level=2 if is_hot_session else 1,
                    on_ready=on_ai_ready,
                )
            # If exp_future isn't ready yet or somehow returned a raw-prompt title, ensure a crisp title immediately
            cur_plain = str((exp_future or {}).get("plain_title") or "")
            ef_is_ready = bool((exp_future or {}).get("ready") and not (exp_future or {}).get("is_stale"))
            if not ef_is_ready or looks_like_raw_prompt_title(cur_plain, latest_ask_raw):
                fast_title_res = (
                    cached_turn_title_res
                    if cached_turn_title_res.get("ready")
                    else get_cached_thread_title(
                        session.session_id,
                        latest_ask_raw,
                        pending_questions=session.pending_questions,
                        wip_note=latest_wip,
                        last_reply=latest_reply_raw,
                        touched=md_docs + code_files,
                        repo_name=session.repo_name,
                        repo_root=session.repo_root,
                        source_turns=effective_turns,
                        trigger_async=trigger_ai_async and not ef_is_ready,
                        on_ready=on_ai_ready,
                    )
                )
                tb_ready_now = bool(turn_brief and turn_brief.get("ready", True) and not turn_brief.get("is_stale"))
                fixed_plain = _pick_clean_title(
                    fast_title_res.get("title") if fast_title_res.get("ready") else "",
                    (turn_brief or {}).get("headline") if tb_ready_now else "",
                    (fast_title_res.get("title") or "") if effective_turns > 1 else "",
                    cur_plain if ef_is_ready else "",
                    fast_title_res.get("title") or "",
                    cur_plain,
                    base_clean_title,
                    session.title,
                ) or session.title
                if isinstance(exp_future, dict):
                    exp_future = {
                        **exp_future,
                        "plain_title": fixed_plain,
                        "title_ready": bool(fast_title_res.get("ready") or tb_ready_now),
                    }
            # Background chat_summary runs LAST (prio=0) — hold off spawning it on a hot session until
            # What Just Changed & Next Prompt Picks have already landed so prio=0 NEVER steals the GPU slot!
            tb_ready_for_bg = bool(turn_brief and turn_brief.get("ready", True) and not turn_brief.get("is_stale"))
            if trigger_ai_async and (not is_hot_session or (tb_ready_for_bg and ef_is_ready)):
                ai_sum = get_cached_chat_summary(
                    session.session_id,
                    turn_pairs or [(ex.ask, ex.outcome) for ex in session.exchanges],
                    md_docs + code_files,
                    repo_name=session.repo_name,
                    repo_root=session.repo_root,
                    trigger_async=True,
                    on_ready=on_ai_ready,
                )
        if ai_sum or turn_brief or (fast_title_res and fast_title_res.get("ready")):
            ai_status = "ready"
        elif detect_provider(session.repo_root):
            ai_status = "synthesizing"

    tb_ready = bool(turn_brief and turn_brief.get("ready", True) and not turn_brief.get("is_stale"))
    tb_synth = bool(
        (turn_brief and turn_brief.get("synthesizing"))
        or (enable_ai and completed_pairs and not is_working and not tb_ready and detect_provider(session.repo_root))
    )
    ef_ready_final = bool((exp_future or {}).get("ready") and not (exp_future or {}).get("is_stale"))
    resolved_thread_title = _pick_clean_title(
        (exp_future or {}).get("plain_title") if ef_ready_final else "",
        (fast_title_res or {}).get("title") if (fast_title_res or {}).get("ready") else "",
        (turn_brief or {}).get("headline") if tb_ready else "",
        (exp_future or {}).get("plain_title") or "",
        (fast_title_res or {}).get("title") or "",
        (ai_sum or {}).get("headline") or "",
        native_clean if effective_turns <= 1 else "",
        session.title,
    ) or session.title

    digest = {
        "session_id": session.session_id,
        "thread_title": resolved_thread_title,
        "agent": session.source,
        "repo": session.repo_name,
        "repo_root": session.repo_root,
        "age": session.age_label,
        "mtime": session.mtime,
        "waiting_since": (float(session.turn_started_at or 0.0) or float(session.mtime or 0.0)) if is_working else 0.0,
        "turns": len(session.user_messages),
        "is_working": is_working,
        "working_phase": working_phase,
        "wip_note": latest_wip,
        "turn_stopped": turn_stopped,
        "stop_reason": stop_reason,
        "client_reply_pending": is_client_pending,
        "needs_user_input": bool(session.pending_questions),
        "pending_questions": list(session.pending_questions or []),
        "pending_question_step": int(getattr(session, "pending_question_step", -1)),
        "visuals": visuals,
        "latest_visual_mtime": latest_visual_mtime,
        "ai_status": ai_status,
        "ai_provider": (turn_brief or ai_sum or {}).get("provider", ""),
        "ai_category": (ai_sum or {}).get("category", "chat"),
        "latest_turn": {
            "headline": (turn_brief or {}).get("headline", "") if tb_ready else "",
            "what_happened": (turn_brief or {}).get("what_happened", "") if tb_ready else "",
            "bullets": (turn_brief or {}).get("bullets", []) if tb_ready else [],
            "decision": (turn_brief or {}).get("decision", "") if tb_ready else "",
            "ask": last_ex.ask if last_ex else "",
            "mtime": session.mtime,
            "ready": tb_ready,
            "synthesizing": tb_synth,
            "test_url": latest_test_url,
        },
        "state": (ai_sum or {}).get("state", ""),
        "locked": (ai_sum or {}).get("locked", []),
        "next_up": (ai_sum or {}).get("next_up", []),
        "goal": (ai_sum or {}).get("state") or (_clean_snippet(session.user_messages[0], 200) if session.user_messages else ""),
        "latest_ask": _clean_snippet(session.user_messages[-1], 180) if session.user_messages else "",
        "decisions": (ai_sum or {}).get("locked") or list(reversed(session.decisions[-6:])),
        "touched_docs": md_docs,
        "touched_code": code_files,
        "markdown_docs": markdown_docs,
        "exp_future": exp_future or {},
        "exchanges": [
            {
                "turn": ex.turn,
                "ask": ex.ask,
                "outcome": ex.outcome,
                "highlights": ex.highlights,
            }
            for ex in recent_ex
        ],
    }
    return digest, ai_sum


@dataclass
class ChatArtifact:
    path: Path
    conv_dir: Path
    title: str
    full_title: str
    summary: str
    mtime: float
    category: str
    user_facing: bool
    latest_section_id: str = ""
    latest_section_title: str = ""
    section_count: int = 0
    latest_image_path: str = ""
    latest_image_caption: str = ""
    raw_content: str = ""
    workspace_root: Path | None = None

    @property
    def doc_root_str(self) -> str:
        if self.workspace_root is not None:
            try:
                wr = self.workspace_root.resolve()
                if self.path.resolve().is_relative_to(wr):
                    return str(wr)
            except OSError:
                pass
        return str(self.conv_dir.resolve())

    @property
    def doc_rel_path(self) -> str:
        if self.workspace_root is not None:
            try:
                wr = self.workspace_root.resolve()
                rp = self.path.resolve()
                if rp.is_relative_to(wr):
                    return rp.relative_to(wr).as_posix()
            except OSError:
                pass
        return self.path.name


def _can_mirror_brain_to_finder_workspace(repo_root: Path | None) -> bool:
    """Return True when `repo_root` is a real user project directory eligible for automatic Finder mirroring."""
    if repo_root is None:
        return False
    try:
        rp = repo_root.expanduser().resolve()
    except OSError:
        return False
    if not rp.is_dir() or "/.gemini/" in str(rp):
        return False
    ok, _ = is_safe_workspace_root(rp)
    if not ok:
        return False
    if os.environ.get("SPAREMONITOR_MIRROR_BRAIN") == "1":
        return True
    return (rp / ".git").exists() or (rp / "docs").is_dir() or (rp / "brand").is_dir()


def mirror_brain_file_to_finder(
    src_path: Path,
    repo_root: Path | None,
    *,
    conv_dir: Path | None = None,
    raw_md_content: str | None = None,
) -> Path:
    """Mirror a user-facing Antigravity `~/.gemini/antigravity/brain/<id>/` deliverable into
    `<repo_root>/docs/superpowers/reports/` so it always exists natively in macOS Finder."""
    if not _can_mirror_brain_to_finder_workspace(repo_root) or repo_root is None:
        return src_path
    try:
        rp = repo_root.expanduser().resolve()
        sp = src_path.resolve()
        if sp.is_relative_to(rp) or not sp.is_file():
            return sp
        # If an identical filename already lives inside the workspace (e.g. brand/svg/..., docs/superpowers/reports/...), prefer it directly
        existing = _get_repo_media_basename_index(rp, max_depth=4).get(sp.name) if sp.suffix.lower() != ".md" else None
        if existing is not None and existing.is_file():
            try:
                if existing.stat().st_mtime >= (sp.stat().st_mtime - 2.0):
                    return existing.resolve()
            except OSError:
                return existing.resolve()

        dest_dir = rp / "docs" / "superpowers" / "reports"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / sp.name
        src_st = sp.stat()
        need_write = True
        if dest_path.is_file():
            try:
                dst_st = dest_path.stat()
                if dst_st.st_mtime >= (src_st.st_mtime - 0.5) and dst_st.st_size > 0:
                    need_write = False
            except OSError:
                need_write = True

        if raw_md_content is not None and sp.suffix.lower() == ".md":
            cdir = (conv_dir or sp.parent).resolve()
            cdir_str = str(cdir)
            rewritten = raw_md_content

            # Mirror any local conv_dir images referenced inside this Markdown report alongside it
            def _rewrite_brain_img(m: re.Match[str]) -> str:
                alt_txt, raw_url = m.group(1), m.group(2).strip()
                clean_u = unquote(raw_url[7:] if raw_url.lower().startswith("file://") else raw_url).split("?", 1)[0]
                try:
                    cand_img = Path(clean_u)
                    if not cand_img.is_absolute():
                        cand_img = (cdir / clean_u).resolve()
                    else:
                        cand_img = cand_img.resolve()
                    if cand_img.is_file() and cand_img.is_relative_to(cdir) and not cand_img.name.startswith("."):
                        img_dst = dest_dir / cand_img.name
                        if not img_dst.is_file() or img_dst.stat().st_mtime < (cand_img.stat().st_mtime - 0.5):
                            shutil.copy2(cand_img, img_dst)
                        return f"![{alt_txt}](./{cand_img.name})"
                except OSError:
                    pass
                if cdir_str in raw_url:
                    base_n = os.path.basename(clean_u)
                    if base_n:
                        return f"![{alt_txt}](./{base_n})"
                return m.group(0)

            rewritten = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", _rewrite_brain_img, rewritten)
            if need_write:
                tmp_md = dest_path.with_suffix(".md.finder.tmp")
                tmp_md.write_text(rewritten, encoding="utf-8")
                os.replace(tmp_md, dest_path)
                try:
                    os.utime(dest_path, (src_st.st_atime, src_st.st_mtime))
                except OSError:
                    pass
            return dest_path.resolve()

        if need_write:
            tmp_bin = dest_path.with_name(f".{dest_path.name}.finder.tmp")
            shutil.copy2(sp, tmp_bin)
            os.replace(tmp_bin, dest_path)
        return dest_path.resolve()
    except OSError:
        return src_path


IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg"}
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".m4v"}
HTML_EXTS = {".html", ".htm"}
VISUAL_EXTS = IMAGE_EXTS | VIDEO_EXTS
ALL_VISUAL_EXTS = VISUAL_EXTS | HTML_EXTS
_HTML_TITLE_TAG_RE = re.compile(r"<title[^>]*>([^<]{2,80})</title>", re.IGNORECASE)


def _human_image_label(filename: str) -> str:
    stem = Path(filename).stem
    stem = re.sub(r"[_-]+", " ", stem).strip()
    stem = re.sub(r"\s+", " ", stem)
    return stem.title()[:48] or filename


def _html_visual_meta(html_path: str, filename: str) -> tuple[str, str, bool]:
    """Return (label, summary, user_facing) for an interactive HTML widget/artifact."""
    user_facing = False
    summary = ""
    meta_path = f"{html_path}.metadata.json"
    try:
        mobj = json.loads(Path(meta_path).read_text(encoding="utf-8", errors="replace"))
        user_facing = bool(mobj.get("userFacing"))
        summary = str(mobj.get("summary") or "").strip()
    except Exception:
        pass
    label = ""
    try:
        head_txt = Path(html_path).read_text(encoding="utf-8", errors="replace")[:2048]
        tm = _HTML_TITLE_TAG_RE.search(head_txt)
        if tm:
            cand = re.sub(r"\s+", " ", tm.group(1)).strip()
            if 3 <= len(cand) <= 48 and cand.lower() not in ("document", "index", "preview", "widget"):
                label = cand
    except OSError:
        pass
    if not label:
        label = _human_image_label(filename)
    return label, summary, user_facing


def _port_is_open(host: str, port: int, timeout: float = 0.015) -> bool:
    now = time.time()
    key = (host, port)
    hit = _PORT_PROBE_CACHE.get(key)
    # Open ports refresh every 2.5s; closed loopback ports cache for 10.0s (loopback connect completes in <0.3ms!)
    if hit is not None and (now - hit[0]) < (2.5 if hit[1] else 10.0):
        return hit[1]
    ok = False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            ok = True
    except OSError:
        ok = False
    _PORT_PROBE_CACHE[key] = (now, ok)
    return ok


def discover_live_previews(
    sessions: list[ChatSession],
    *,
    ignore_ports: tuple[int, ...] = (8844,),
    max_items: int = 4,
) -> list[dict[str, Any]]:
    """Auto-detect localhost / 127.0.0.1 preview URLs mentioned in active chats.

    Eliminates clicking links in chat: tracks the newest localhost URL per port,
    checks port reachability (and recency), and infers mobile vs desktop frame.
    """
    now_ts = time.time()
    by_port: dict[int, dict[str, Any]] = {}
    for sess in sessions:
        if (now_ts - sess.mtime) > 12 * 3600:
            continue
        # Scan newest exchanges first; put raw_reply last so reversed() prefers the agent's latest URL over older ask URLs
        for ex in reversed(sess.exchanges[-8:]):
            blob = f"{ex.ask}\n{ex.outcome}\n{ex.raw_reply}"
            matches = list(LOCAL_URL_RE.finditer(blob))
            if not matches:
                continue
            for m in reversed(matches):
                raw_url = m.group(0).rstrip(".,;:!?)'\"`")
                try:
                    parsed = urlparse(raw_url)
                    port = parsed.port or 0
                    host = parsed.hostname or "127.0.0.1"
                except Exception:
                    continue
                if not port or port in ignore_ports:
                    continue
                chat_bid = f"chat-{sess.session_id[:10]}"
                if port in by_port:
                    existing = by_port[port]
                    if chat_bid not in existing.setdefault("chat_bubble_ids", []):
                        existing["chat_bubble_ids"].append(chat_bid)
                    if sess.session_id not in existing.setdefault("session_ids", []):
                        existing["session_ids"].append(sess.session_id)
                    if float(existing["mtime"]) >= sess.mtime:
                        continue
                is_open = _port_is_open(host, port)
                is_recent = (now_ts - sess.mtime) <= 1800  # mentioned within last 30m
                if not is_open and not is_recent:
                    continue
                lower_blob = blob.lower()
                prefer_mobile = bool(
                    "/app?" in raw_url.lower()
                    or "mobile" in lower_blob
                    or "facetime" in lower_blob
                    or "iphone" in lower_blob
                )
                label = f"{sess.repo_name} · :{port}"
                if parsed.path and parsed.path != "/":
                    short_path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
                    label = f":{port}{short_path[:26]}"
                prev_bids = list((by_port.get(port) or {}).get("chat_bubble_ids") or [])
                prev_sids = list((by_port.get(port) or {}).get("session_ids") or [])
                if chat_bid not in prev_bids:
                    prev_bids.append(chat_bid)
                if sess.session_id not in prev_sids:
                    prev_sids.append(sess.session_id)
                by_port[port] = {
                    "url": raw_url,
                    "host": host,
                    "port": port,
                    "label": label,
                    "repo_root": sess.repo_root,
                    "repo_name": sess.repo_name,
                    "session_id": sess.session_id,
                    "session_ids": prev_sids,
                    "chat_bubble_id": chat_bid,
                    "chat_bubble_ids": prev_bids,
                    "mtime": sess.mtime,
                    "reachable": is_open,
                    "prefer_mobile": prefer_mobile,
                }
                break

    items = sorted(by_port.values(), key=lambda x: (1 if x["reachable"] else 0, float(x["mtime"])), reverse=True)
    return items[:max_items]


def _get_repo_media_basename_index(search_root: Path | None, max_depth: int = 4) -> dict[str, Path]:
    """Build & cache a shallow media basename -> newest Path index (15s TTL) so prose media lookups are O(1) instead of 116 tree walks."""
    if not search_root or not search_root.is_dir():
        return {}
    key = (str(search_root), max_depth)
    now_m = time.monotonic()
    with _CTX_CACHE_LOCK:
        hit = _REPO_MEDIA_INDEX_CACHE.get(key)
        if hit is not None and (now_m - hit[0]) < 15.0:
            return hit[1]

    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next", "browser_sandbox"}
    stack: list[tuple[str, int]] = [(str(search_root), 0)]
    best_by_name: dict[str, tuple[float, Path]] = {}
    while stack:
        cur_dir, depth = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    nm = entry.name
                    if nm.startswith("."):
                        continue
                    ext = os.path.splitext(nm)[1].lower()
                    if ext in ALL_VISUAL_EXTS and entry.is_file(follow_symlinks=False):
                        try:
                            mt = entry.stat(follow_symlinks=False).st_mtime
                        except OSError:
                            mt = 0.0
                        prev = best_by_name.get(nm)
                        if prev is None or mt > prev[0]:
                            best_by_name[nm] = (mt, Path(entry.path))
                    elif depth < max_depth and entry.is_dir(follow_symlinks=False):
                        if nm.lower() not in skip_dirs:
                            stack.append((entry.path, depth + 1))
        except OSError:
            continue

    index = {k: v[1] for k, v in best_by_name.items()}
    with _CTX_CACHE_LOCK:
        if len(_REPO_MEDIA_INDEX_CACHE) > 64:
            _REPO_MEDIA_INDEX_CACHE.clear()
        _REPO_MEDIA_INDEX_CACHE[key] = (now_m, index)
    return index


_AGY_BRAIN_ROOT_REAL = (Path.home() / ".gemini" / "antigravity" / "brain").resolve()


def _is_hidden_unservable_media_path(resolved_path: str, root_str: str, *, from_user: bool = False) -> bool:
    """Return True when a media path lives in a hidden/dot-directory that /api/media refuses with 403.

    Matches server._is_sensitive_served_file: dot-segments relative to the owning root (or under
    ~/.gemini/antigravity/brain, e.g. `.tempmediaStorage`, `.system_generated`, `.cache`) are never
    served by `/api/media` — except explicit user uploads under `<conv_id>/.user_uploaded/<file>`.
    """
    low = resolved_path.lower()
    if "/.tempmediastorage/" in low or low.endswith("/.tempmediastorage"):
        return True
    try:
        rp = Path(resolved_path).resolve()
    except OSError:
        return True
    if rp.name.startswith("."):
        return True
    # 1. Check against real ~/.gemini/antigravity/brain root (catches cross-conversation hidden dirs too)
    try:
        brain_rel = rp.relative_to(_AGY_BRAIN_ROOT_REAL)
        parts = brain_rel.parts
        if parts:
            if (
                from_user
                and len(parts) >= 3
                and not parts[0].startswith(".")
                and parts[1] == ".user_uploaded"
                and not any(seg.startswith(".") for seg in parts[2:])
            ):
                return False
            if any(seg.startswith(".") for seg in parts):
                return True
    except ValueError:
        pass
    # 2. Check relative to the owning root_str (repo root or conversation folder)
    if root_str:
        try:
            rr = Path(root_str).resolve()
            rel = rp.relative_to(rr)
            parts = rel.parts
            if parts:
                if (
                    from_user
                    and len(parts) >= 2
                    and parts[0] == ".user_uploaded"
                    and not any(seg.startswith(".") for seg in parts[1:])
                ):
                    return False
                if any(seg.startswith(".") for seg in parts):
                    return True
        except (ValueError, OSError):
            pass
    return False


def discover_chat_visuals(session: ChatSession, *, max_items: int = 8) -> list[dict[str, Any]]:
    """Discover generated photos, interactive HTML widgets, contact sheets, and uploaded images in this chat.

    Prioritizes:
    1. Deliverable images, videos, and user-facing interactive HTML widgets in the Antigravity conversation folder
       (skipping scratch/browser_sandbox/system_generated noise),
    2. Visuals explicitly presented in assistant replies (`<agent-embed>`, `![...](path)`, `<img>`, linked images/videos),
    3. Images explicitly uploaded/pasted by the user in `USER_INPUT` (`user_media`), and
    4. Image files created or modified during this chat session across the repo or workspace.
    """
    conv_dir_probe = session.path.parent.parent.parent if session.source == "antigravity" else None
    try:
        conv_dir_ns = os.stat(conv_dir_probe).st_mtime_ns if (conv_dir_probe is not None and os.path.isdir(conv_dir_probe)) else -1
    except OSError:
        conv_dir_ns = -1
    vis_sig = (
        max_items,
        round(float(getattr(session, "transcript_mtime", 0.0) or session.mtime or 0.0), 3),
        conv_dir_ns,
        tuple(getattr(session, "reply_media", []) or ()),
        tuple(getattr(session, "touched_media", []) or ()),
        tuple(getattr(session, "user_media", []) or ()),
        len(session.touched_files),
        len(getattr(session, "media_mention_ts", None) or {}),
        round(float(getattr(session, "turn_started_at", 0.0) or 0.0), 1),
    )
    cache_id = f"{session.source}:{getattr(session, 'session_id', '') or session.path}:{max_items}"
    now_mono = time.monotonic()
    with _CTX_CACHE_LOCK:
        vis_hit = _CHAT_VISUALS_CACHE.get(cache_id)
        if vis_hit is not None and vis_hit[1] == vis_sig and (now_mono - vis_hit[0]) < 4.0:
            return [dict(it) for it in vis_hit[2]]

    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    seen_copy_keys: dict[tuple[str, int], int] = {}
    now_ts = time.time()
    session_start = float(getattr(session, "created_at", 0.0) or 0.0)
    if session_start <= 0.0:
        session_start = max(0.0, float(session.mtime or 0.0) - 3600.0)
    mention_ts_map: dict[str, float] = dict(getattr(session, "media_mention_ts", None) or {})
    latest_turn_ts = float(getattr(session, "turn_started_at", 0.0) or 0.0)
    session_mtime_val = float(getattr(session, "transcript_mtime", 0.0) or session.mtime or 0.0)
    session_running = bool(getattr(session, "engine_running", False))
    conv_dir_real_probe = os.path.realpath(str(conv_dir_probe)) if (conv_dir_probe is not None and os.path.isdir(conv_dir_probe)) else ""
    repo_root = Path(session.repo_root).expanduser().resolve() if session.repo_root else None
    repo_root_str = str(repo_root) if repo_root else ""
    edited_real: set[str] = set()
    for raw_ed in list(getattr(session, "edited_files", []) or []):
        if not raw_ed:
            continue
        p_ed = os.path.expanduser(str(raw_ed))
        if not os.path.isabs(p_ed) and repo_root is not None:
            p_ed = str(repo_root / p_ed.lstrip("./"))
        try:
            edited_real.add(os.path.realpath(p_ed))
        except OSError:
            pass

    def _lookup_mention_ts(raw_ref: str, resolved_path: str, name: str) -> float:
        best = 0.0
        for key in (raw_ref, resolved_path, name):
            if key:
                v = float(mention_ts_map.get(key) or 0.0)
                if v > best:
                    best = v
        return best

    def _compute_sort_ts(resolved_path: str, st: os.stat_result, raw_ref: str, *, from_user: bool) -> float:
        if from_user:
            return float(st.st_mtime)
        if conv_dir_real_probe and (resolved_path == conv_dir_real_probe or resolved_path.startswith(conv_dir_real_probe + "/")):
            return float(st.st_mtime)
        m_ts = _lookup_mention_ts(raw_ref, resolved_path, os.path.basename(resolved_path))
        if m_ts > 0.0:
            if latest_turn_ts > 0.0 and m_ts < (latest_turn_ts - 120.0):
                return min(float(st.st_mtime), m_ts + 120.0)
            if not session_running and session_mtime_val > 0.0:
                if float(st.st_mtime) > (session_mtime_val + 15.0):
                    # File was modified AFTER this chat ended (e.g. by another parallel chat);
                    # never let that later mtime leapfrog this chat's own deliverables!
                    return min(m_ts, session_mtime_val) if m_ts > 0.0 else session_mtime_val
        elif not session_running and session_mtime_val > 0.0 and float(st.st_mtime) > (session_mtime_val + 15.0):
            return session_mtime_val
        return float(st.st_mtime)

    def _preview_url_for(resolved_path: str, root_str: str) -> str:
        try:
            rp = Path(resolved_path).resolve()
            rr = Path(root_str).resolve()
            if rp.is_relative_to(rr):
                rel_s = rp.relative_to(rr).as_posix()
                return f"/preview-file/{rr.name}/{rel_s}"
        except Exception:
            pass
        return ""

    def _add_entry(
        p_str: str,
        name: str,
        st: os.stat_result,
        root_str: str,
        *,
        raw_ref: str = "",
        require_created_during_session: bool = False,
        allow_html: bool = False,
        explicit_embed: bool = False,
        from_user: bool = False,
        label_override: str = "",
        summary_override: str = "",
    ) -> None:
        ext = os.path.splitext(name)[1].lower()
        allowed_exts = ALL_VISUAL_EXTS if allow_html else VISUAL_EXTS
        if ext not in allowed_exts:
            return
        is_html = ext in HTML_EXTS
        is_video = ext in VIDEO_EXTS
        if is_html:
            min_bytes = 120
        elif explicit_embed or from_user:
            min_bytes = 200
        else:
            min_bytes = 1_000 if ext == ".svg" else (12_000 if is_video else 6_000)
        if st.st_size < min_bytes or (now_ts - st.st_mtime) > 48 * 3600:
            return
        if require_created_during_session and st.st_mtime < (session_start - 30.0):
            return
        resolved = os.path.realpath(p_str)
        if _is_hidden_unservable_media_path(resolved, root_str, from_user=from_user):
            return
        if resolved in seen:
            return
        seen.add(resolved)
        sort_ts = _compute_sort_ts(resolved, st, raw_ref or p_str, from_user=from_user)
        copy_key = (name.lower(), int(st.st_size))
        in_real_repo = bool(
            repo_root_str and (resolved == repo_root_str or resolved.startswith(repo_root_str + "/"))
        )
        in_workspace = bool(
            in_real_repo
            or (conv_dir_real_probe and (resolved == conv_dir_real_probe or resolved.startswith(conv_dir_real_probe + "/")))
        )
        if copy_key in seen_copy_keys:
            prev_idx = seen_copy_keys[copy_key]
            prev_entry = items[prev_idx]
            prev_sort = float(prev_entry.get("_sort_ts") or prev_entry.get("mtime") or 0.0)
            prev_in_ws = bool(prev_entry.get("_in_ws"))
            prev_in_real_repo = bool(prev_entry.get("_in_real_repo"))
            # Collapse byte-identical copies — ALWAYS prefer the real project Finder folder over ~/.gemini/antigravity/brain or ~/Downloads!
            if (
                (in_real_repo and not prev_in_real_repo)
                or sort_ts > prev_sort + 5.0
                or (abs(sort_ts - prev_sort) <= 5.0 and in_workspace and not prev_in_ws)
            ):
                prev_entry["path"] = resolved
                prev_entry["root"] = root_str
                prev_entry["mtime"] = max(float(prev_entry.get("mtime") or 0.0), float(st.st_mtime))
                prev_entry["_sort_ts"] = max(prev_sort, sort_ts)
                prev_entry["_rank_ts"] = max(float(prev_entry.get("_rank_ts") or prev_sort), sort_ts)
                prev_entry["_in_ws"] = in_workspace
                prev_entry["_in_real_repo"] = in_real_repo
            else:
                prev_entry["_sort_ts"] = max(prev_sort, sort_ts)
                prev_entry["_rank_ts"] = max(float(prev_entry.get("_rank_ts") or prev_sort), sort_ts)
            return
        label = label_override
        summary = summary_override
        if is_html and not label:
            html_lbl, html_sum, _ = _html_visual_meta(resolved, name)
            label = html_lbl
            summary = summary or html_sum
        if not label:
            label = _human_image_label(name)
        low_res = resolved.lower()
        low_nm = name.lower()
        is_scratch_sheet = (not is_html and not is_video and not from_user) and (
            "/scratch/" in low_res
            or "contact_sheet" in low_nm
            or "final_sheet" in low_nm
            or "_sheet." in low_nm
        )
        entry: dict[str, Any] = {
            "path": resolved,
            "root": root_str,
            "name": name,
            "kind": "html" if is_html else ("video" if is_video else "image"),
            "label": label,
            "mtime": st.st_mtime,
            "_sort_ts": sort_ts,
            "_rank_ts": sort_ts,
            "_in_ws": in_workspace,
            "_in_real_repo": in_real_repo,
            "_is_scratch_sheet": is_scratch_sheet,
        }
        if is_html:
            entry["is_embed"] = bool(explicit_embed)
            p_url = _preview_url_for(resolved, root_str)
            if p_url:
                entry["preview_url"] = p_url
            if summary:
                entry["summary"] = _clean_snippet(summary, 200)
        if from_user:
            entry["from_user"] = True
        seen_copy_keys[copy_key] = len(items)
        items.append(entry)

    conv_dir: Path | None = None
    if session.source == "antigravity":
        conv_dir = session.path.parent.parent.parent
        conv_dir_str = str(conv_dir)
        if os.path.isdir(conv_dir_str):
            conv_real = os.path.realpath(conv_dir_str)
            skip_subdirs = {"scratch", "browser_sandbox", "node_modules", "__pycache__"}
            try:
                with os.scandir(conv_dir_str) as it:
                    for entry in it:
                        if entry.name.startswith("."):
                            continue
                        if entry.is_file(follow_symlinks=False):
                            ext_e = os.path.splitext(entry.name)[1].lower()
                            try:
                                st_e = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if ext_e in HTML_EXTS:
                                html_lbl, html_sum, is_uf = _html_visual_meta(entry.path, entry.name)
                                if is_uf:
                                    _add_entry(
                                        entry.path,
                                        entry.name,
                                        st_e,
                                        conv_real,
                                        allow_html=True,
                                        explicit_embed=True,
                                        label_override=html_lbl,
                                        summary_override=html_sum,
                                    )
                            else:
                                target_vis_path = entry.path
                                target_vis_root = conv_real
                                low_en = entry.name.lower()
                                is_scratch_name = "contact_sheet" in low_en or "final_sheet" in low_en
                                if (
                                    not is_scratch_name
                                    and ext_e in VISUAL_EXTS
                                    and st_e.st_size >= (1_000 if ext_e == ".svg" else 6_000)
                                    and (now_ts - st_e.st_mtime) <= 48 * 3600
                                    and _can_mirror_brain_to_finder_workspace(repo_root)
                                ):
                                    mirrored_vis = mirror_brain_file_to_finder(Path(entry.path), repo_root, conv_dir=conv_dir)
                                    if repo_root is not None and mirrored_vis.is_relative_to(repo_root):
                                        target_vis_path = str(mirrored_vis)
                                        target_vis_root = repo_root_str
                                _add_entry(target_vis_path, entry.name, st_e, target_vis_root)
                        elif entry.is_dir(follow_symlinks=False) and entry.name.lower() not in skip_subdirs:
                            try:
                                with os.scandir(entry.path) as sub_it:
                                    for sub_entry in sub_it:
                                        if not sub_entry.name.startswith(".") and sub_entry.is_file(follow_symlinks=False):
                                            try:
                                                _add_entry(
                                                    sub_entry.path,
                                                    sub_entry.name,
                                                    sub_entry.stat(follow_symlinks=False),
                                                    conv_real,
                                                )
                                            except OSError:
                                                continue
                            except OSError:
                                continue
            except OSError:
                pass

    def _resolve_root(p_real: str) -> str:
        if repo_root_str and (p_real == repo_root_str or p_real.startswith(repo_root_str + "/")):
            return repo_root_str
        if conv_dir is not None:
            conv_real_s = os.path.realpath(str(conv_dir))
            if p_real == conv_real_s or p_real.startswith(conv_real_s + "/"):
                return conv_real_s
        return os.path.dirname(p_real)

    def _find_by_basename(search_root: Path | None, filename: str, max_depth: int = 4) -> Path | None:
        return _get_repo_media_basename_index(search_root, max_depth=max_depth).get(filename)

    downloads_dir = Path.home() / "Downloads"

    # Explicitly embedded HTML widgets (<agent-embed>), Markdown images, <img> tags & linked/named media in assistant replies
    # Process explicit absolute/relative paths BEFORE bare filenames so bare names never pull an unrelated ~/Downloads file.
    raw_reply_media = list(getattr(session, "reply_media", []) or [])
    ordered_reply_media = [
        r for r in raw_reply_media if ("/" in r or "\\" in r)
    ] + [
        r for r in raw_reply_media if ("/" not in r and "\\" not in r)
    ]
    seen_reply_basenames: set[str] = set()
    for raw_embed in ordered_reply_media:
        cand = Path(os.path.expanduser(raw_embed))
        from_downloads_fallback = False
        if not cand.is_absolute():
            if repo_root and (repo_root / cand).is_file():
                cand = repo_root / cand
            elif conv_dir is not None and (conv_dir / cand).is_file():
                cand = conv_dir / cand
            elif "/" not in raw_embed and "\\" not in raw_embed:
                if raw_embed.lower() in seen_reply_basenames:
                    continue
                found = _find_by_basename(repo_root, raw_embed) or _find_by_basename(conv_dir, raw_embed, max_depth=2)
                if not found and (downloads_dir / raw_embed).is_file():
                    found = downloads_dir / raw_embed
                    from_downloads_fallback = True
                if not found:
                    continue
                cand = found
            else:
                continue
        try:
            st_e = os.stat(str(cand))
        except OSError:
            continue
        p_real = os.path.realpath(str(cand))
        seen_reply_basenames.add(os.path.basename(p_real).lower())
        _add_entry(
            p_real,
            os.path.basename(p_real),
            st_e,
            _resolve_root(p_real),
            raw_ref=raw_embed,
            require_created_during_session=from_downloads_fallback,
            allow_html=True,
            explicit_embed=True,
        )

    # Images/videos explicitly uploaded or pasted by the user in this chat (e.g., .user_uploaded/media_*.png)
    raw_user_media = list(getattr(session, "user_media", []) or [])
    user_upload_idx = 0
    for raw_u in raw_user_media:
        cand = Path(os.path.expanduser(raw_u))
        if not cand.is_absolute():
            if conv_dir is not None and (conv_dir / cand).is_file():
                cand = conv_dir / cand
            else:
                continue
        try:
            st_u = os.stat(str(cand))
        except OSError:
            continue
        p_real = os.path.realpath(str(cand))
        user_upload_idx += 1
        u_lbl = "Your Upload" if len(raw_user_media) == 1 else f"Your Upload #{user_upload_idx}"
        _add_entry(
            p_real,
            os.path.basename(p_real),
            st_u,
            _resolve_root(p_real),
            raw_ref=raw_u,
            require_created_during_session=False,
            allow_html=False,
            from_user=True,
            label_override=u_lbl,
        )

    # Repo / workspace images, videos & standalone HTML sites touched during this chat — keep ONLY files created or updated during this session
    mindboard_shell_html = os.path.realpath(str(Path(__file__).resolve().parent.parent / "web" / "index.html"))
    media_candidates: list[str] = list(getattr(session, "touched_media", []) or [])
    for raw_f in session.touched_files:
        if os.path.splitext(raw_f)[1].lower() in ALL_VISUAL_EXTS:
            media_candidates.append(raw_f)
    for raw_f in media_candidates:
        ext = os.path.splitext(raw_f)[1].lower()
        if ext not in ALL_VISUAL_EXTS:
            continue
        low_f = raw_f.lower()
        base_f = os.path.basename(low_f)
        if base_f.startswith(("backup-", "backup_", "tmp-", "tmp_", "_")):
            continue
        if any(skip in low_f for skip in _MEDIA_SKIP_SEGMENTS) or "/scratch/" in low_f:
            continue
        p_exp = os.path.expanduser(raw_f)
        if not os.path.isabs(p_exp):
            if "/" not in raw_f and "\\" not in raw_f and ext in VIDEO_EXTS:
                found_vid = _find_by_basename(repo_root, raw_f) or _find_by_basename(conv_dir, raw_f, max_depth=2)
                if not found_vid and (downloads_dir / raw_f).is_file():
                    found_vid = downloads_dir / raw_f
                if not found_vid:
                    continue
                p_exp = str(found_vid)
            elif repo_root is not None:
                p_exp = str(repo_root / p_exp.lstrip("./"))
        try:
            st_f = os.stat(p_exp)
        except OSError:
            continue
        p_real = os.path.realpath(p_exp)
        # Skip incidental read-only repo files (never edited by this chat and not in reply_media)
        # that were later modified by a different parallel chat after this session finished.
        if (
            not session_running
            and session_mtime_val > 0.0
            and st_f.st_mtime > (session_mtime_val + 15.0)
            and p_real not in edited_real
        ):
            continue
        is_repo_html = ext in HTML_EXTS
        if is_repo_html:
            if p_real == mindboard_shell_html:
                continue
            norm_low = "/" + p_real.lower().strip("/") + "/"
            if any(
                seg in norm_low
                for seg in (
                    "/tests/",
                    "/test/",
                    "/templates/",
                    "/partials/",
                    "/emails/",
                    "/node_modules/",
                    "/dist/",
                    "/build/",
                    "/.next/",
                    "/website refrences/",
                    "/references/",
                    "/refrences/",
                    "/.worktrees/",
                )
            ):
                continue
            try:
                with open(p_real, "rb") as fh_probe:
                    head_probe = fh_probe.read(1024).decode("utf-8", errors="ignore").lower()
            except OSError:
                continue
            if "<!doctype html" not in head_probe and "<html" not in head_probe:
                continue
        _add_entry(
            p_real,
            os.path.basename(p_real),
            st_f,
            _resolve_root(p_real),
            raw_ref=raw_f,
            require_created_during_session=True,
            allow_html=is_repo_html,
            explicit_embed=False,
        )

    # When a deliverable video is rendered and a scratch/contact sheet is generated right after it in the same burst (<=90s),
    # keep the playable video in slot #1 ahead of its companion verification contact sheet!
    video_sort_times = [float(it["_sort_ts"]) for it in items if it.get("kind") == "video"]
    if video_sort_times:
        for it in items:
            if not it.get("_is_scratch_sheet"):
                continue
            s_ts = float(it["_sort_ts"])
            matching_vids = [vt for vt in video_sort_times if (s_ts - 90.0) <= vt <= (s_ts + 5.0)]
            if matching_vids:
                it["_rank_ts"] = min(float(it["_rank_ts"]), min(matching_vids) - 0.1)

    items.sort(key=lambda x: (float(x.get("_rank_ts") or x["mtime"]), float(x["mtime"])), reverse=True)
    result = [
        {k: v for k, v in it.items() if not k.startswith("_")}
        for it in items[:max_items]
    ]
    with _CTX_CACHE_LOCK:
        if len(_CHAT_VISUALS_CACHE) > 128:
            _CHAT_VISUALS_CACHE.clear()
        _CHAT_VISUALS_CACHE[cache_id] = (time.monotonic(), vis_sig, [dict(it) for it in result])
    return result


GENERIC_DOC_PREFIX_RE = re.compile(
    r"^(?:"
    r"implementation\s+notes?|"
    r"technical\s+notes?|"
    r"design\s+(?:notes?|spec|doc|review)|"
    r"engineering\s+(?:notes?|spec|plan)|"
    r"architecture\s+(?:notes?|spec|doc)|"
    r"feature\s+spec|"
    r"product\s+spec|"
    r"spec(?:ification)?|"
    r"notes?|"
    r"summary|"
    r"report|"
    r"overview|"
    r"audit|"
    r"plan|"
    r"proposal|"
    r"memo|"
    r"rfc|"
    r"guide|"
    r"update|"
    r"analysis"
    r")\s*[:\-—–]\s*",
    re.IGNORECASE,
)


def _strip_generic_doc_prefix(raw_title: str) -> str:
    """Drop mystery meta-prefixes ('Implementation Note:', 'Design Spec:') so bubbles say WHAT they're about."""
    cleaned = GENERIC_DOC_PREFIX_RE.sub("", (raw_title or "").strip()).strip()
    return cleaned or (raw_title or "").strip()


def discover_chat_artifacts(session: ChatSession, *, max_items: int = 2) -> list[ChatArtifact]:
    """Discover user-facing .md deliverable artifacts produced inside an Antigravity chat (mtime_ns cached)."""
    if session.source != "antigravity":
        return []
    conv_dir = session.path.parent.parent.parent
    conv_dir_str = str(conv_dir)
    if not os.path.isdir(conv_dir_str):
        return []

    found: list[ChatArtifact] = []
    now_ts = time.time()
    try:
        with os.scandir(conv_dir_str) as it:
            entries = [e for e in it if e.name.endswith(".md") and not e.name.startswith(".")]
    except OSError:
        return []

    for e in entries:
        try:
            st = e.stat(follow_symlinks=False)
            if (now_ts - st.st_mtime) > 48 * 3600:
                continue
        except OSError:
            continue

        md_path_str = e.path
        meta_path_str = f"{md_path_str}.metadata.json"
        try:
            meta_st = os.stat(meta_path_str)
            meta_mtime_ns = meta_st.st_mtime_ns
        except OSError:
            continue  # Earn its place: must have metadata with userFacing=true!

        with _CTX_CACHE_LOCK:
            cached_art = _ARTIFACT_FILE_CACHE.get(md_path_str)
        if (
            cached_art is not None
            and cached_art[0] == st.st_mtime_ns
            and cached_art[1] == meta_mtime_ns
            and cached_art[2] == session.repo_root
        ):
            if cached_art[3] is not None:
                found.append(cached_art[3])
            continue

        p = Path(md_path_str)
        user_facing = False
        meta_summary = ""
        try:
            mobj = json.loads(Path(meta_path_str).read_text(encoding="utf-8", errors="replace"))
            user_facing = bool(mobj.get("userFacing"))
            meta_summary = str(mobj.get("summary") or "").strip()
        except Exception:
            pass

        if not user_facing:
            with _CTX_CACHE_LOCK:
                _ARTIFACT_FILE_CACHE[md_path_str] = (st.st_mtime_ns, meta_mtime_ns, session.repo_root, None)
            continue

        try:
            raw = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if len(raw.strip()) < 120:
            with _CTX_CACHE_LOCK:
                _ARTIFACT_FILE_CACHE[md_path_str] = (st.st_mtime_ns, meta_mtime_ns, session.repo_root, None)
            continue

        h1 = ""
        h2s: list[tuple[str, str]] = []
        images: list[tuple[str, str]] = []
        for line in raw.splitlines():
            s = line.strip()
            if s.startswith("# ") and not h1:
                h1 = _strip_md(s[2:].strip())
            elif s.startswith("## "):
                raw_h2 = s[3:].strip()
                hid = "sec-" + re.sub(r"[^a-z0-9]+", "-", raw_h2.lower()).strip("-")
                h2s.append((hid, _strip_md(raw_h2)))
            else:
                im = re.match(r"^!\[([^\]]*)\]\(([^)]+)\)$", s)
                if im:
                    images.append((im.group(2).strip(), im.group(1).strip()))
        latest_sec_id, latest_sec_title = h2s[-1] if len(h2s) >= 2 else ("", "")
        latest_img_path, latest_img_cap = images[-1] if images else ("", "")
        raw_title = h1 or p.stem.replace("-", " ").replace("_", " ").title()
        # Full readable title for sidebar popout (never truncated mid-word!)
        full_title = re.sub(r"\s*\([^)]{10,}\)\s*$", "", raw_title).strip() or raw_title
        # Strip mystery prefixes like "Implementation Note:" AND redundant "<Book Name> — " prefixes on chapters!
        meaningful_title = _strip_generic_doc_prefix(full_title)
        book_split = re.match(r"^[^—–-]{2,36}\s+[—–-]\s+((?:Cornerstone|Chapter|Part|Essay|Book\s+Map)\b.+)$", meaningful_title, re.I)
        if book_split:
            meaningful_title = book_split.group(1).strip()
        cm_art = re.match(r"^(?:Cornerstone|Chapter|Part|Essay)\s+([IVXLC\d]+)\s*[:—–-]\s*(.+)$", meaningful_title, re.I)
        if cm_art:
            num_a, rest_a = cm_art.group(1), re.split(r"\s*[&|—–]\s*", cm_art.group(2).strip(), maxsplit=1)[0].strip()
            meaningful_title = f"{num_a} · {rest_a}"
        short_words: list[str] = []
        for w in meaningful_title.split():
            if len(" ".join([*short_words, w])) > 30 and short_words:
                break
            short_words.append(w)
        title = " ".join(short_words).strip(" ·—:-&") or _clean_snippet(meaningful_title, 30)

        hay = f"{p.name} {full_title} {meta_summary}".lower()
        sess_kind = detect_workspace_kind(Path(session.repo_root)) if session.repo_root else "startup"
        if any(_kw_in_text(k, hay) for k in ("book_map", "book-map", "book map", "table of contents", "manuscript map")):
            cat = "thesis"
        elif any(_kw_in_text(k, hay) for k in ("cornerstone", "chapter", "prologue", "epilogue", "manuscript", "philosophy")):
            cat = "chapter"
        elif sess_kind == "book":
            cat = "chapter"
        elif any(_kw_in_text(k, hay) for k in ("marketing", "clip", "growth", "copy", "pricing", "funnel", "ads")):
            cat = "growth"
        elif any(_kw_in_text(k, hay) for k in ("roadmap", "handoff", "deploy", "checklist", "gate", "sprint")):
            cat = "now"
        elif any(_kw_in_text(k, hay) for k in ("spec", "architecture", "platform", "schema", "api")):
            cat = "platform"
        elif any(_kw_in_text(k, hay) for k in ("security", "compliance", "policy", "guardrail")):
            cat = "guardrail"
        else:
            cat = "product"

        sess_repo_path = Path(session.repo_root).expanduser().resolve() if session.repo_root else None
        effective_md_path = p
        effective_ws_root: Path | None = None
        if _can_mirror_brain_to_finder_workspace(sess_repo_path) and sess_repo_path is not None:
            mirrored_md = mirror_brain_file_to_finder(
                p,
                sess_repo_path,
                conv_dir=conv_dir,
                raw_md_content=raw,
            )
            if mirrored_md.is_relative_to(sess_repo_path):
                effective_md_path = mirrored_md
                effective_ws_root = sess_repo_path
                if latest_img_path and str(conv_dir) in latest_img_path:
                    cand_rel_img = effective_md_path.parent / os.path.basename(unquote(latest_img_path))
                    if cand_rel_img.is_file():
                        latest_img_path = cand_rel_img.relative_to(sess_repo_path).as_posix()

        art_obj = ChatArtifact(
            path=effective_md_path,
            conv_dir=conv_dir,
            title=title,
            full_title=full_title,
            summary=_clean_snippet(meta_summary, 240) if meta_summary else f"Live report generated in chat ({p.name}).",
            mtime=st.st_mtime,
            category=cat,
            user_facing=user_facing,
            latest_section_id=latest_sec_id,
            latest_section_title=latest_sec_title,
            section_count=len(h2s),
            latest_image_path=latest_img_path,
            latest_image_caption=latest_img_cap,
            raw_content=raw,
            workspace_root=effective_ws_root,
        )
        with _CTX_CACHE_LOCK:
            _ARTIFACT_FILE_CACHE[md_path_str] = (st.st_mtime_ns, meta_mtime_ns, session.repo_root, art_obj)
        found.append(art_obj)

    found.sort(key=lambda a: a.mtime, reverse=True)
    return found[:max_items]


def get_chat_activity(
    *,
    agy_brain_dir: Path | None = None,
    claude_projects_dir: Path | None = None,
    active_window_seconds: int = 90,
    sessions: list[ChatSession] | None = None,
) -> dict[str, Any]:
    if sessions is None:
        sessions = discover_recent_chats(
            agy_brain_dir=agy_brain_dir,
            claude_projects_dir=claude_projects_dir,
            limit=3,
        )
    if not sessions:
        return {
            "active": False,
            "seconds_since_activity": None,
            "session_id": "",
            "source": "",
            "repo_root": "",
            "repo_name": "",
            "title": "",
        }
    top = sessions[0]
    delta = max(0.0, time.time() - top.mtime)
    return {
        "active": delta <= active_window_seconds,
        "seconds_since_activity": round(delta, 1),
        "session_id": top.session_id,
        "source": top.source,
        "repo_root": top.repo_root,
        "repo_name": top.repo_name,
        "title": top.title,
        "mtime": top.mtime,
    }


def build_live_context_board(
    *,
    agy_brain_dir: Path | None = None,
    claude_projects_dir: Path | None = None,
    enable_ai: bool = False,
    on_ai_ready: Callable[[], None] | None = None,
    sessions: list[ChatSession] | None = None,
) -> dict[str, Any]:
    """Synthesize a real-time Mindboard graph from the active chat, surrounding chats, and repo."""
    now_str = datetime.now().astimezone().isoformat(timespec="seconds")
    now_ts = time.time()
    raw_sessions = (
        sessions[:10]
        if sessions is not None
        else discover_recent_chats(
            agy_brain_dir=agy_brain_dir,
            claude_projects_dir=claude_projects_dir,
            limit=10,
        )
    )
    sessions = [s for s in raw_sessions if (now_ts - s.mtime) <= CHAT_ACTIVE_TTL_SECONDS]

    bubbles: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    watched_docs: list[str] = []
    repo_root_str = ""

    if not sessions:
        return {
            "id": "live",
            "title": "Live Context · Auto",
            "subtitle": "Waiting for an active Antigravity or Claude Code chat",
            "workspace_root": "",
            "watched_docs": [],
            "updated_at": now_str,
            "bubbles": [
                {
                    "id": "waiting-chat",
                    "title": "Waiting for Chat",
                    "subtitle": "Start talking in Antigravity or Claude Code",
                    "category": "chat",
                    "status": "live",
                    "size": "xl",
                    "summary": "SpareMonitor watches your local AI chats and automatically maps the active conversation, surrounding sessions, and repo docs here.",
                    "bullets": [],
                    "metrics": [],
                    "doc_path": "",
                    "created_at": now_str,
                    "updated_at": now_str,
                    "fresh": True,
                }
            ],
            "links": [],
        }

    active = sessions[0]
    repo_root_str = active.repo_root
    repo_path = Path(repo_root_str) if repo_root_str else None
    repo_label = active.repo_name
    active_digest, active_ai = _session_digest_payload(active, enable_ai=enable_ai, on_ai_ready=on_ai_ready)

    # 1. Center bubble: Active Conversation (AI-synthesized headline + why-it-matters)
    active_cid = f"chat-{active.session_id[:10]}"
    active_digest_title = str(active_digest.get("thread_title") or "").strip()
    active_full_title = active_digest_title or (active_ai or {}).get("headline") or active.full_title or f"Active Chat · {repo_label}"
    active_title = (
        _clean_snippet(active_digest_title, 44, title_mode=True)
        if active_digest_title
        else ((active_ai or {}).get("headline") or f"Active Chat · {repo_label}")
    )
    active_sub = (active_ai or {}).get("why_it_matters") or f"{active.source} · {len(active.user_messages)} turns · {active.age_label}"
    active_visuals = active_digest.get("visuals") or []
    active_vis_mtime = float(active_digest.get("latest_visual_mtime") or 0.0)
    active_mtime = max(active.mtime, active_vis_mtime)
    active_reply_target = {
        "session_id": active.session_id,
        "agent": active.source,
        "chat_title": active_title,
        "raw_title": active.native_title or active._first_clean_prompt()[:64] or active.title,
        "repo_root": active.repo_root,
        "bubble_id": active_cid,
    }
    bubbles.append(
        {
            "id": "active-chat",
            "title": active_title,
            "full_title": active_full_title,
            "subtitle": active_sub,
            "category": "chat",
            "status": "live",
            "size": "xl",
            "mtime": active_mtime,
            "has_visuals": bool(active_visuals),
            "latest_visual_mtime": active_vis_mtime,
            "reply_target": active_reply_target,
            "summary": active_digest["state"] or active_digest["goal"],
            "quote": active_digest["latest_ask"],
            "bullets": active_digest["locked"] or active_digest["decisions"],
            "chat_digest": active_digest,
            "metrics": [
                {"label": "Agent", "value": active.source},
                {"label": "Repo", "value": repo_label},
                {"label": "Turns", "value": str(len(active.user_messages))},
                {"label": "Activity", "value": active.age_label},
            ],
            "doc_path": "",
            "created_at": now_str,
            "updated_at": datetime.fromtimestamp(active.mtime).astimezone().isoformat(timespec="seconds"),
            "fresh": (time.time() - active.mtime) < 120,
        }
    )

    # 2. If AI extracted concrete locked decisions / next moves, pop clean sorted insight bubbles
    if active_ai and (active_ai.get("locked") or active_ai.get("next_up")):
        ai_cat = active_ai.get("category") or "product"
        for idx, dec in enumerate((active_ai.get("locked") or [])[:2]):
            did = f"ai-locked-{idx + 1}"
            bubbles.append(
                {
                    "id": did,
                    "title": _clean_snippet(dec, 28),
                    "subtitle": f"Locked in chat · {active.age_label}",
                    "category": ai_cat if ai_cat != "chat" else "product",
                    "status": "locked",
                    "size": "md" if idx == 0 else "sm",
                    "mtime": active_mtime,
                    "reply_target": active_reply_target,
                    "summary": dec,
                    "bullets": active_ai.get("locked") or [],
                    "chat_digest": active_digest,
                    "metrics": [{"label": "AI Sorted", "value": ai_cat}],
                    "doc_path": "",
                    "created_at": now_str,
                    "updated_at": datetime.fromtimestamp(active.mtime).astimezone().isoformat(timespec="seconds"),
                    "fresh": (time.time() - active.mtime) < 300,
                }
            )
            links.append({"source": "active-chat", "target": did, "label": "locked"})
        for idx, nxt in enumerate((active_ai.get("next_up") or [])[:1]):
            nid = f"ai-next-{idx + 1}"
            bubbles.append(
                {
                    "id": nid,
                    "title": _clean_snippet(nxt, 28),
                    "subtitle": "Next move · open in chat",
                    "category": "now",
                    "status": "next",
                    "size": "md",
                    "mtime": active_mtime,
                    "reply_target": active_reply_target,
                    "summary": nxt,
                    "bullets": active_ai.get("next_up") or [],
                    "chat_digest": active_digest,
                    "metrics": [{"label": "Priority", "value": "Next up"}],
                    "doc_path": "",
                    "created_at": now_str,
                    "updated_at": datetime.fromtimestamp(active.mtime).astimezone().isoformat(timespec="seconds"),
                    "fresh": True,
                }
            )
            links.append({"source": "active-chat", "target": nid, "label": "next up"})
    else:
        # Lightweight fallback until async AI synthesis finishes (~1s)
        for idx, ex in enumerate(reversed(active.exchanges[-2:])):
            sid = f"turn-{ex.turn}"
            outcome_preview = _clean_snippet(ex.outcome, 34) if ex.outcome else f"Turn #{ex.turn}"
            bubbles.append(
                {
                    "id": sid,
                    "title": _clean_snippet(ex.ask, 26),
                    "subtitle": outcome_preview,
                    "category": "chat",
                    "status": "live",
                    "size": "sm",
                    "mtime": active_mtime,
                    "reply_target": active_reply_target,
                    "summary": ex.outcome or ex.ask,
                    "quote": ex.ask,
                    "bullets": ex.highlights,
                    "chat_digest": active_digest,
                    "metrics": [{"label": "Turn", "value": f"#{ex.turn}"}],
                    "doc_path": "",
                    "created_at": now_str,
                    "updated_at": datetime.fromtimestamp(active.mtime).astimezone().isoformat(timespec="seconds"),
                    "fresh": idx == 0 and (time.time() - active.mtime) < 180,
                }
            )
            links.append({"source": "active-chat", "target": sid, "label": "latest" if idx == 0 else f"turn {ex.turn}"})

    # 3. Repo Brain Cluster (Git + Key Docs + AI Constellation Synthesis explaining WHY they connect!)
    if repo_path and repo_path.is_dir():
        git = _git_summary(repo_path)
        docs = _discover_repo_docs(repo_path)
        watched_docs = [d.rel_path for d in docs]
        touched_set = set(active_digest["touched_docs"]) | set(active_digest["touched_code"])

        # Build connected items list for AI constellation synthesis
        repo_items: list[dict[str, str]] = [
            {
                "id": "active-chat",
                "category": "chat",
                "title": active_title,
                "hint": active_digest["state"] or active_digest["goal"],
            }
        ]
        for d in docs[:5]:
            did = f"doc-{re.sub(r'[^a-z0-9]+', '-', d.rel_path.lower()).strip('-')}"
            repo_items.append(
                {
                    "id": did,
                    "category": d.category,
                    "title": d.title,
                    "hint": f"{d.rel_path} ({d.age_label}) — {d.why_line}. {d.summary[:120]}",
                }
            )

        repo_ai: dict[str, Any] | None = None
        repo_ai_status = "local"
        if enable_ai:
            repo_ai = get_cached_constellation_summary(
                f"repo:{repo_label}",
                repo_label,
                git["branch"] or "local",
                git["commits"][:5],
                git["dirty"][:8],
                repo_items,
                repo_root=repo_root_str,
                trigger_async=True,
                on_ready=on_ai_ready,
            )
            if repo_ai:
                repo_ai_status = "ready"
            elif detect_provider(repo_root_str):
                repo_ai_status = "synthesizing"

        repo_edge_reasons = (repo_ai or {}).get("edge_reasons") or {}
        chat_er = repo_edge_reasons.get("active-chat") or {}
        chat_edge_lbl = chat_er.get("edge") or (
            f"{len(touched_set)} files touched" if touched_set else f"active in {repo_label}"
        )
        chat_edge_why = chat_er.get("why") or (
            f"Active {active.source} chat editing {', '.join(list(touched_set)[:3])}"
            if touched_set
            else f"Live {active.source} session working in {repo_label}"
        )

        repo_connections: list[dict[str, str]] = [
            {
                "id": "active-chat",
                "title": active_title,
                "category": "chat",
                "edge": chat_edge_lbl,
                "why": chat_edge_why,
            }
        ]

        doc_bubbles_to_add: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for d in docs[:5]:
            did = f"doc-{re.sub(r'[^a-z0-9]+', '-', d.rel_path.lower()).strip('-')}"
            er = repo_edge_reasons.get(did) or {}
            was_touched = d.rel_path in touched_set or Path(d.rel_path).name in touched_set
            edge_lbl = er.get("edge") or (
                f"edited in chat · {d.pillar_label}" if was_touched else d.why_line[:24].lower()
            )
            edge_why = er.get("why") or (
                f"Updated in this session ({d.age_label}) — {d.why_line}"
                if was_touched
                else f"{d.why_line} ({d.age_label})"
            )
            repo_connections.append(
                {
                    "id": did,
                    "title": d.title,
                    "category": d.category,
                    "edge": edge_lbl,
                    "why": edge_why,
                }
            )
            doc_bubbles_to_add.append(
                (
                    {
                        "id": did,
                        "title": d.title,
                        "subtitle": f"{d.why_line} · {d.age_label}",
                        "category": d.category,
                        "status": d.freshness_status,
                        "size": "md" if was_touched else "sm",
                        "summary": d.summary,
                        "bullets": d.bullets[:4],
                        "metrics": [
                            {"label": "Updated", "value": d.age_label},
                            {"label": "Repo", "value": repo_label},
                        ],
                        "doc_path": d.rel_path,
                        "created_at": now_str,
                        "updated_at": datetime.fromtimestamp(d.mtime).astimezone().isoformat(timespec="seconds") if d.mtime else now_str,
                        "fresh": (time.time() - d.mtime) < 600 if d.mtime else False,
                    },
                    {"source": "repo-pulse", "target": did, "label": edge_lbl, "why": edge_why},
                )
            )

        repo_together = (repo_ai or {}).get("together") or (
            f"Active work on {repo_label} ({git['branch'] or 'local'}) connects your live {active.source} chat "
            f"with {len(docs[:5])} core docs and {len(git['dirty'])} modified files."
        )
        bubbles.append(
            {
                "id": "repo-pulse",
                "title": f"Repo · {repo_label}",
                "subtitle": (repo_ai or {}).get("headline") or f"{git['branch'] or 'local'} · {len(git['dirty'])} modified",
                "category": "repo",
                "status": "live",
                "size": "lg",
                "summary": repo_together,
                "bullets": git["commits"][:5] or ["Clean git history"],
                "repo_state": {
                    "branch": git["branch"] or "local",
                    "root": repo_root_str,
                    "ai_status": repo_ai_status,
                    "provider": (repo_ai or {}).get("provider", ""),
                    "headline": (repo_ai or {}).get("headline", ""),
                    "together": repo_together,
                    "connections": repo_connections,
                    "commits": git["commits"][:6],
                    "dirty": git["dirty"][:12],
                    "docs": [d.rel_path for d in docs[:6]],
                },
                "metrics": [
                    {"label": "Branch", "value": git["branch"] or "n/a"},
                    {"label": "Dirty Files", "value": str(len(git["dirty"]))},
                    {"label": "Key MDs", "value": str(len(docs))},
                ],
                "doc_path": "",
                "created_at": now_str,
                "updated_at": now_str,
                "fresh": False,
            }
        )
        links.append({"source": "active-chat", "target": "repo-pulse", "label": chat_edge_lbl, "why": chat_edge_why})

        for dbub, dlink in doc_bubbles_to_add:
            bubbles.append(dbub)
            links.append(dlink)

    # 4. Surrounding Chats Cluster (same repo first, then other recent chats)
    siblings = [s for s in sessions[1:] if s.repo_root == repo_root_str]
    others = [s for s in sessions[1:] if s.repo_root != repo_root_str]
    surrounding = (siblings[:4] + others[:2])[:5]

    if surrounding:
        bubbles.append(
            {
                "id": "surrounding-hub",
                "title": "Surrounding Chats",
                "subtitle": f"{len(surrounding)} recent threads",
                "category": "chat",
                "status": "live",
                "size": "lg",
                "summary": "Parallel Antigravity and Claude Code threads from this repo and nearby work — click any thread to inspect what shipped.",
                "bullets": [f"[{s.repo_name} · {s.age_label}] {s.title}" for s in surrounding],
                "chat_threads": [
                    {
                        "id": f"chat-{s.session_id[:10]}",
                        "title": s.title,
                        "agent": s.source,
                        "repo": s.repo_name,
                        "age": s.age_label,
                        "turns": len(s.user_messages),
                        "last_outcome": (s.exchanges[-1].outcome if s.exchanges else "") or _clean_snippet(s.user_messages[-1], 120),
                    }
                    for s in surrounding
                ],
                "metrics": [
                    {"label": "Same Repo", "value": str(len(siblings))},
                    {"label": "Total Nearby", "value": str(len(surrounding))},
                ],
                "doc_path": "",
                "created_at": now_str,
                "updated_at": now_str,
                "fresh": False,
            }
        )
        links.append({"source": "active-chat", "target": "surrounding-hub", "label": "nearby chats"})

        for s_idx, s in enumerate(surrounding):
            cid = f"chat-{s.session_id[:10]}"
            same_repo = bool(repo_root_str and s.repo_root == repo_root_str)
            s_digest, s_ai = _session_digest_payload(
                s,
                enable_ai=enable_ai and s_idx < 3,
                on_ai_ready=on_ai_ready,
            )
            s_cat = (s_ai or {}).get("category") or "chat"
            s_digest_title = str(s_digest.get("thread_title") or "").strip()
            s_full_title = s_digest_title or (s_ai or {}).get("headline") or s.full_title or s.title
            s_title = (
                _clean_snippet(s_digest_title, 44, title_mode=True)
                if s_digest_title
                else ((s_ai or {}).get("headline") or _clean_snippet(s.title, 26))
            )
            s_visuals = s_digest.get("visuals") or []
            s_vis_mtime = float(s_digest.get("latest_visual_mtime") or 0.0)
            s_mtime = max(s.mtime, s_vis_mtime)
            s_reply_target = {
                "session_id": s.session_id,
                "agent": s.source,
                "chat_title": s_title,
                "raw_title": s.native_title or s._first_clean_prompt()[:64] or s.title,
                "repo_root": s.repo_root,
                "bubble_id": cid,
            }
            bubbles.append(
                {
                    "id": cid,
                    "title": s_title,
                    "full_title": s_full_title,
                    "subtitle": (s_ai or {}).get("why_it_matters") or f"{s.repo_name} · {len(s.user_messages)} turns · {s.age_label}",
                    "category": "chat",
                    "status": "live" if same_repo else "next",
                    "size": "md" if same_repo else "sm",
                    "mtime": s_mtime,
                    "has_visuals": bool(s_visuals),
                    "latest_visual_mtime": s_vis_mtime,
                    "reply_target": s_reply_target,
                    "summary": s_digest["state"] or s_digest["goal"],
                    "quote": s_digest["latest_ask"],
                    "bullets": s_digest["locked"] or s_digest["decisions"],
                    "chat_digest": s_digest,
                    "metrics": [
                        {"label": "Agent", "value": s.source},
                        {"label": "Repo", "value": s.repo_name},
                        {"label": "Turns", "value": str(len(s.user_messages))},
                    ],
                    "doc_path": "",
                    "created_at": now_str,
                    "updated_at": datetime.fromtimestamp(s.mtime).astimezone().isoformat(timespec="seconds"),
                    "fresh": (time.time() - s.mtime) < 300,
                }
            )
            links.append(
                {
                    "source": "surrounding-hub",
                    "target": cid,
                    "label": f"{s_cat} · {s.age_label}" if same_repo else f"{s.repo_name} · {s.age_label}",
                    "why": s_digest["state"] or s_digest["goal"],
                }
            )

    return {
        "id": "live",
        "title": f"Live · {repo_label}",
        "subtitle": f"Auto-synced with active {active.source} chat & surrounding sessions",
        "workspace_root": repo_root_str,
        "watched_docs": watched_docs,
        "readonly": True,
        "updated_at": now_str,
        "bubbles": bubbles,
        "links": links,
    }


_RECENT_REPOS_SKIP_CHILDREN = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".next",
        "dist",
        "build",
        ".cache",
        "target",
        ".pytest_cache",
    }
)
_RECENT_REPOS_MARKERS = frozenset(
    {
        ".git",
        "README.md",
        "readme.md",
        "AGENTS.md",
        "CLAUDE.md",
        "DESIGN_PHILOSOPHY.md",
        "package.json",
        "pyproject.toml",
        "Cargo.toml",
        "go.mod",
        "Makefile",
        "requirements.txt",
    }
)
_RECENT_REPOS_WATCH_SUBDIRS = (
    "docs",
    "src",
    "app",
    "web",
    "lib",
    "packages",
    "backend",
    "frontend",
    "server",
    "client",
    "components",
    "pages",
    "api",
)
_RECENT_REPOS_CACHE: dict[tuple[tuple[str, ...], float, int], tuple[float, list[tuple[str, float]]]] = {}
_RECENT_REPOS_CACHE_TTL = 5.0


_REPO_TOUCH_CACHE: dict[str, tuple[float, int, int, int, float]] = {}
_MULTI_REPO_WARM_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mb-repo-warm")


def _repo_touch_mtime(root_p: Path) -> float:
    """Return a fast, shallow filesystem touch timestamp for a repo/workspace (1.2s mtime-gated micro-cache)."""
    root_str = str(root_p)
    try:
        root_st = os.stat(root_str)
    except OSError:
        return 0.0
    head_ns = 0
    idx_ns = 0
    try:
        head_ns = os.stat(f"{root_str}/.git/HEAD").st_mtime_ns
    except OSError:
        pass
    try:
        idx_ns = os.stat(f"{root_str}/.git/index").st_mtime_ns
    except OSError:
        pass
    now_m = time.monotonic()
    with _CTX_CACHE_LOCK:
        hit = _REPO_TOUCH_CACHE.get(root_str)
    if (
        hit is not None
        and (now_m - hit[0]) < 1.2
        and hit[1] == root_st.st_mtime_ns
        and hit[2] == head_ns
        and hit[3] == idx_ns
    ):
        return hit[4]

    best = root_st.st_mtime
    for git_rel in (".git/index", ".git/logs/HEAD", ".git/HEAD"):
        gp = root_p / git_rel
        try:
            best = max(best, gp.stat().st_mtime)
        except OSError:
            pass
    try:
        with os.scandir(root_p) as it:
            for child in it:
                cname = child.name
                if cname in _RECENT_REPOS_SKIP_CHILDREN:
                    continue
                try:
                    best = max(best, child.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    pass
    except OSError:
        pass
    for sub in _RECENT_REPOS_WATCH_SUBDIRS:
        sp = root_p / sub
        try:
            if sp.is_dir():
                best = max(best, sp.stat().st_mtime)
        except OSError:
            pass
    with _CTX_CACHE_LOCK:
        if len(_REPO_TOUCH_CACHE) > 64:
            _REPO_TOUCH_CACHE.clear()
        _REPO_TOUCH_CACHE[root_str] = (now_m, root_st.st_mtime_ns, head_ns, idx_ns, best)
    return best


def discover_recent_repos(
    *,
    search_dirs: list[Path] | None = None,
    max_age_seconds: float = 14 * 86400,
    limit: int = 8,
    use_cache: bool = True,
) -> list[tuple[str, float]]:
    """Discover recently touched project repos/workspaces under ~/repos (and extra search_dirs).

    Returns [(resolved_path, touch_mtime), ...] sorted newest-first.
    Only includes directories with real project markers (.git, README/AGENTS/CLAUDE/.md,
    package.json, pyproject.toml, etc.) so archive/zip dump folders are ignored.
    """
    if search_dirs is None:
        raw_dirs = [Path.home() / "repos", Path.home() / "Documents" / "repos"]
    else:
        raw_dirs = list(search_dirs)

    valid_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for d in raw_dirs:
        try:
            p = Path(d).expanduser().resolve()
            if p.is_dir() and p not in seen_dirs:
                seen_dirs.add(p)
                valid_dirs.append(p)
        except OSError:
            continue

    cache_key = (tuple(str(d) for d in valid_dirs), float(max_age_seconds), int(limit))
    now_ts = time.time()
    if use_cache:
        cached = _RECENT_REPOS_CACHE.get(cache_key)
        if cached and (now_ts - cached[0]) < _RECENT_REPOS_CACHE_TTL:
            return list(cached[1])

    results: list[tuple[str, float]] = []
    seen_repos: set[str] = set()
    for base in valid_dirs:
        try:
            with os.scandir(base) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name.startswith("."):
                continue
            low = name.lower()
            if low == "wt" or low.endswith("-worktrees") or "-wt-" in low:
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                p = Path(entry.path).resolve()
            except OSError:
                continue
            p_str = str(p)
            if p_str in seen_repos:
                continue

            has_marker = False
            try:
                with os.scandir(p) as cit:
                    for child in cit:
                        cname = child.name
                        if cname in _RECENT_REPOS_MARKERS or cname.endswith(".md"):
                            has_marker = True
                            break
            except OSError:
                continue
            if not has_marker:
                continue

            mt = _repo_touch_mtime(p)
            if max_age_seconds > 0 and (now_ts - mt) > max_age_seconds:
                continue
            seen_repos.add(p_str)
            results.append((p_str, mt))

    results.sort(key=lambda item: item[1], reverse=True)
    out = results[: max(0, int(limit))]
    if use_cache:
        _RECENT_REPOS_CACHE[cache_key] = (now_ts, list(out))
    return out


def build_universe_board(
    workspace_roots: list[str],
    *,
    agy_brain_dir: Path | None = None,
    claude_projects_dir: Path | None = None,
    enable_ai: bool = False,
    on_ai_ready: Callable[[], None] | None = None,
    sessions: list[ChatSession] | None = None,
) -> dict[str, Any]:
    """Build ONE unified spatial whiteboard combining all active repos + live chat.

    Eliminates dropdown hunting: every active project (e.g. web-app + SpareMonitor)
    sits side by side as a labeled constellation with causal edges, live .md
    read/edit, and AI constellation synthesis.
    """
    now_str = datetime.now().astimezone().isoformat(timespec="seconds")
    if sessions is not None:
        sessions = list(sessions[:8])
    else:
        sessions = discover_recent_chats(
            agy_brain_dir=agy_brain_dir,
            claude_projects_dir=claude_projects_dir,
            limit=8,
        )

    # Determine active chats FIRST so every active chat's real workspace gets its own constellation!
    # Strict 1-hour expiry: any chat untouched for >1h is dead and must never appear as an active thread.
    now_ts = time.time()
    active_chats: list[ChatSession] = [
        s for s in sessions if (now_ts - s.mtime) <= CHAT_ACTIVE_TTL_SECONDS
    ][:5]

    # Deduplicate valid workspace directories (ALL active chats' workspaces + configured board workspaces)
    configured_root_set: set[Path] = set()
    for raw_r in workspace_roots:
        if raw_r:
            p = Path(raw_r).expanduser().resolve()
            if p.is_dir():
                configured_root_set.add(p)

    unique_roots: list[Path] = []
    seen_roots: set[Path] = set()
    candidates = [s.repo_root for s in active_chats if s.repo_root] + list(workspace_roots)
    for raw_r in candidates:
        if not raw_r:
            continue
        p = Path(raw_r).expanduser().resolve()
        if p.is_dir() and p not in seen_roots:
            seen_roots.add(p)
            unique_roots.append(p)

    def _repo_activity_score(root_p: Path) -> tuple[int, float, int, str]:
        r_str = str(root_p)
        best_chat_mtime = 0.0
        for s in active_chats:
            if s.repo_root and (s.repo_root == r_str or r_str.startswith(s.repo_root) or s.repo_root.startswith(r_str)):
                best_chat_mtime = max(best_chat_mtime, float(s.mtime or 0.0))
        touch_mtime = _repo_touch_mtime(root_p)
        has_active_chat = 1 if best_chat_mtime > 0.0 else 0
        best_mtime = max(best_chat_mtime, touch_mtime)
        # Active chats always rank hottest; among idle repos, rank by most recently touched on disk!
        return (has_active_chat, best_mtime, 0, root_p.name.lower())

    # Keep the top 4 MOST ACTIVE workspaces, then order ascending left -> right so the hottest lands rightmost!
    unique_roots.sort(key=_repo_activity_score, reverse=True)
    unique_roots = unique_roots[:4]
    unique_roots.reverse()

    bubbles: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    watched_docs: list[str] = []
    allowed_roots: list[str] = [str(p) for p in unique_roots]
    cluster_meta: list[dict[str, Any]] = []

    # Pre-warm multi-repo docs & git summaries in parallel when >=2 repos need cold/expired IO!
    if len(unique_roots) >= 2:
        def _warm_one_repo(rp: Path) -> None:
            try:
                get_workspace_meta_cached(rp)
                scan_startup_docs(rp, max_docs=8)
                _git_summary(rp)
            except Exception:
                pass

        with _CTX_CACHE_LOCK:
            need_parallel = any(str(rp) not in _GIT_SUMMARY_CACHE for rp in unique_roots)
        if need_parallel:
            list(_MULTI_REPO_WARM_POOL.map(_warm_one_repo, unique_roots))

    # Map every known workspace Path -> (cluster_id, hub_id, brand, repo_kind) BEFORE placing chats!
    repo_lookup: dict[Path, tuple[str, str, str, str]] = {}
    for r_idx, root in enumerate(unique_roots):
        brand, repo_kind = get_workspace_meta_cached(root)
        slug = re.sub(r"[^a-z0-9]+", "-", re.sub(r"['’]", "", brand.lower())).strip("-") or f"repo-{r_idx}"
        repo_lookup[root] = (f"proj-{slug}", f"repo-{slug}", brand, repo_kind)

    touched_abs: set[str] = set()
    has_unassigned_chats = False
    chat_records: list[tuple[str, ChatSession, dict[str, Any], dict[str, Any] | None, str, str, str]] = []
    for c_idx, sess in enumerate(active_chats):
        cid = f"chat-{sess.session_id[:10]}"
        c_digest, c_ai = _session_digest_payload(sess, enable_ai=enable_ai, on_ai_ready=on_ai_ready)
        turn_hl = (c_digest.get("latest_turn") or {}).get("headline") or ""
        digest_thread_title = str(c_digest.get("thread_title") or "").strip()
        # Keep board chat titles 100% aligned with Active Threads (build_overnight_briefing) so left rail & right pane never drift
        c_full_title = digest_thread_title or (c_ai or {}).get("headline") or sess.full_title or turn_hl
        c_title = (
            _clean_snippet(digest_thread_title, 44, title_mode=True)
            if digest_thread_title
            else (
                (c_ai or {}).get("headline")
                or sess.title
                or (_clean_snippet(turn_hl, 40, title_mode=True) if turn_hl else "")
            )
        )
        agent_tag = _agent_short_tag(sess.source)
        c_sub = (c_ai or {}).get("why_it_matters") or f"{agent_tag} · {sess.repo_name} · {sess.age_label}"
        is_hot = (now_ts - sess.mtime) < 600
        touched_abs.update(getattr(sess, "edited_files", []) or [])

        # Anchor chat ONLY to the real workspace it belongs to — NEVER silently attach orphan chats to an unrelated project!
        sess_root = Path(sess.repo_root).expanduser().resolve() if sess.repo_root else None
        if sess_root and sess_root in repo_lookup:
            target_cluster, target_hub, _, target_kind = repo_lookup[sess_root]
        else:
            target_cluster, target_hub, target_kind = "general-chats", "", "general"
            has_unassigned_chats = True

        chat_records.append((cid, sess, c_digest, c_ai, c_title, target_cluster, target_hub))
        c_visuals = c_digest.get("visuals") or []
        for vis_item in c_visuals:
            v_root = str(vis_item.get("root") or "").strip()
            if v_root and v_root not in allowed_roots and os.path.isdir(v_root):
                allowed_roots.append(v_root)
        c_vis_mtime = float(c_digest.get("latest_visual_mtime") or 0.0)
        chat_age_sec = max(0.0, now_ts - max(sess.mtime, c_vis_mtime))
        chat_orbit = "inner" if (is_hot or chat_age_sec < 2700 or bool(c_visuals)) else ("mid" if chat_age_sec < 7200 else "outer")
        reply_target = {
            "session_id": sess.session_id,
            "agent": sess.source,
            "chat_title": c_title,
            "raw_title": sess.native_title or sess._first_clean_prompt()[:64] or sess.title,
            "repo_root": sess.repo_root,
            "bubble_id": cid,
        }
        bubbles.append(
            {
                "id": cid,
                "title": c_title,
                "full_title": c_full_title,
                "subtitle": f"{c_sub} · {sess.age_label}" if c_ai else c_sub,
                "category": "chat",
                "repo_kind": target_kind,
                "status": "live" if is_hot else "next",
                "size": "md",
                "cluster": target_cluster,
                "orbit": chat_orbit,
                "mtime": max(sess.mtime, c_vis_mtime),
                "has_visuals": bool(c_visuals),
                "latest_visual_mtime": c_vis_mtime,
                "reply_target": reply_target,
                "summary": c_digest["state"] or c_digest["goal"],
                "quote": c_digest["latest_ask"],
                "bullets": c_digest["locked"] or c_digest["decisions"],
                "chat_digest": c_digest,
                "metrics": [
                    {"label": "Agent", "value": sess.source},
                    {"label": "Workspace" if target_kind == "book" else "Repo", "value": sess.repo_name},
                    {"label": "Turns", "value": str(len(sess.user_messages))},
                    {"label": "Active", "value": sess.age_label},
                ],
                "doc_path": "",
                "created_at": now_str,
                "updated_at": datetime.fromtimestamp(sess.mtime).astimezone().isoformat(timespec="seconds"),
                "fresh": is_hot,
            }
        )

        # Auto-pop user-facing deliverable .md artifacts produced by this chat (huddled tight beside their chat!)
        chat_art_ids: list[str] = []
        for art in discover_chat_artifacts(sess, max_items=2):
            aid = f"art-{sess.session_id[:6]}-{re.sub(r'[^a-z0-9]+', '-', art.path.stem.lower()).strip('-')[:34]}"
            chat_art_ids.append(aid)
            art_dir_str = art.doc_root_str
            art_rel_str = art.doc_rel_path
            if art_dir_str not in allowed_roots:
                allowed_roots.append(art_dir_str)
            age_secs = max(0, int(now_ts - art.mtime))
            art_age = f"{age_secs}s ago" if age_secs < 60 else (f"{age_secs // 60}m ago" if age_secs < 3600 else f"{age_secs // 3600}h ago")
            art_fresh = age_secs < 1800
            watched_docs.append(f"{art_dir_str}::{art_rel_str}")
            hbrief = (
                get_cached_human_brief(
                    aid,
                    art.full_title,
                    art.raw_content,
                    repo_root=sess.repo_root,
                    trigger_async=True,
                    on_ready=on_ai_ready,
                )
                if enable_ai
                else None
            )
            human_label = (hbrief or {}).get("bubble_label") or ""
            human_what = (hbrief or {}).get("what_landed") or ""
            human_decision = (hbrief or {}).get("decision") or ""
            brief_status = "ready" if hbrief else ("synthesizing" if (enable_ai and detect_provider(sess.repo_root)) else "local")

            bubbles.append(
                {
                    "id": aid,
                    "title": human_label or art.title,
                    "full_title": art.full_title,
                    "subtitle": f"Pop-in · {art_age}",
                    "category": art.category,
                    "repo_kind": target_kind,
                    "status": "live",
                    "size": "lg" if art_fresh else "md",
                    "cluster": target_cluster,
                    "orbit": "inner" if art_fresh else "mid",
                    "reply_target": reply_target,
                    "summary": human_what or art.summary,
                    "pop_in": {
                        "from_id": cid,
                        "from_title": c_title,
                        "age": art_age,
                        "mtime": art.mtime,
                        "what_landed": human_what,
                        "decision": human_decision,
                        "brief_status": brief_status,
                        "why": human_what or art.summary,
                        "latest_image_path": art.latest_image_path,
                        "latest_image_caption": art.latest_image_caption,
                        "latest_section_id": art.latest_section_id,
                        "latest_section_title": art.latest_section_title,
                        "section_count": art.section_count,
                    },
                    "bullets": [art.summary],
                    "metrics": [
                        {"label": "Updated", "value": art_age},
                        {"label": "Source", "value": "Chat deliverable"},
                    ],
                    "doc_path": art_rel_str,
                    "doc_root": art_dir_str,
                    "is_artifact": True,
                    "mtime": art.mtime,
                    "created_at": datetime.fromtimestamp(art.mtime).astimezone().isoformat(timespec="seconds"),
                    "updated_at": datetime.fromtimestamp(art.mtime).astimezone().isoformat(timespec="seconds"),
                    "fresh": art_fresh,
                }
            )
            links.append(
                {
                    "source": cid,
                    "target": aid,
                    "label": "drafted in chat" if target_kind == "book" else ("report landed" if art_fresh else "chat deliverable"),
                    "affinity": "tight",
                    "why": art.summary,
                }
            )
            if target_hub:
                links.append(
                    {
                        "source": target_hub,
                        "target": aid,
                        "label": "live manuscript note" if target_kind == "book" else ("fresh visual report" if art_fresh else "live artifact"),
                        "affinity": "hub",
                        "why": art.summary,
                    }
                )
        # Sibling artifacts from the same chat huddle right next to each other!
        if len(chat_art_ids) >= 2:
            links.append(
                {
                    "source": chat_art_ids[0],
                    "target": chat_art_ids[1],
                    "label": "same thread",
                    "affinity": "tight",
                    "why": f"Both produced in {c_title}.",
                }
            )

    # 2. Build a distinct constellation for each active project (clean product/book name, zero raw repo plumbing!)
    n_repos = max(1, len(unique_roots))
    repo_hub_ids: list[tuple[str, str, Path, str]] = []

    four_island_slots = [(-660, -340), (-660, 360), (620, -340), (620, 360)]
    for r_idx, root in enumerate(unique_roots):
        cluster_id, hub_id, brand, repo_kind = repo_lookup[root]
        is_book = repo_kind == "book"
        slug = hub_id.removeprefix("repo-")
        repo_hub_ids.append((hub_id, brand, root, repo_kind))

        # Generous non-overlapping island centers so separate projects never collide
        if n_repos == 1:
            cx, cy = 0, 10
        elif n_repos == 2:
            cx, cy = (-560 if r_idx == 0 else 560), 10
        elif n_repos == 3:
            cx, cy = (-680 + r_idx * 680), 20
        else:
            cx, cy = four_island_slots[r_idx % len(four_island_slots)]

        cluster_meta.append(
            {
                "id": cluster_id,
                "label": f"{brand.upper()} · BOOK" if is_book else brand.upper(),
                "x": cx,
                "y": cy,
                "cat": "book" if is_book else "repo",
                "kind": repo_kind,
                "active_rank": r_idx,
            }
        )

        git = _git_summary(root)
        has_git = (root / ".git").exists()
        docs = scan_startup_docs(root, max_docs=14 if is_book else (6 if n_repos >= 2 else 10))
        repo_chats = [rec for rec in chat_records if rec[6] == hub_id]
        is_active_repo = bool(repo_chats)

        # Build connected items for AI constellation synthesis (all parallel chats + docs)
        const_items: list[dict[str, str]] = []
        for cid, sess, c_digest, _, c_title, _, _ in repo_chats:
            const_items.append(
                {
                    "id": cid,
                    "category": "chat",
                    "title": c_title,
                    "hint": f"({sess.age_label}) {c_digest['state'] or c_digest['goal']}",
                }
            )
        for d in docs:
            did = f"{slug}-{d.bubble_id}"
            const_items.append(
                {
                    "id": did,
                    "category": d.category,
                    "title": d.title,
                    "hint": f"{d.why_line}. {d.summary[:120]}",
                }
            )

        repo_ai: dict[str, Any] | None = None
        repo_ai_status = "local"
        any_repo_chat_working = any(bool((rec[2] or {}).get("is_working")) for rec in repo_chats)
        if enable_ai:
            repo_ai = get_cached_constellation_summary(
                f"uni:{slug}",
                brand,
                git["branch"] or ("manuscript" if is_book else "local"),
                git["commits"][:5],
                git["dirty"][:8],
                const_items,
                repo_root=str(root),
                repo_kind=repo_kind,
                trigger_async=not any_repo_chat_working,
                on_ready=on_ai_ready,
            )
            if repo_ai:
                repo_ai_status = "ready"
            elif detect_provider(str(root)):
                repo_ai_status = "synthesizing"

        edge_reasons = (repo_ai or {}).get("edge_reasons") or {}
        repo_connections: list[dict[str, str]] = []

        # Track doc lookup for this project so chats link directly to the DOCS they relate to!
        proj_docs_indexed: list[tuple[str, DocSummary]] = [
            (f"{slug}-{d.bubble_id}", d) for d in docs
        ]

        for cid, sess, c_digest, _, c_title, _, _ in repo_chats:
            cer = edge_reasons.get(cid) or {}
            c_edge = cer.get("edge") or (f"writing thread · {sess.age_label}" if is_book else f"active · {sess.age_label}")
            c_why = cer.get("why") or (
                f"Active writing & philosophy thread shaping {brand} ({sess.age_label})."
                if is_book
                else f"Active thread moving {brand} forward ({sess.age_label})."
            )
            repo_connections.append(
                {
                    "id": cid,
                    "title": c_title,
                    "category": "chat",
                    "edge": c_edge,
                    "why": c_why,
                }
            )
            links.append({"source": hub_id, "target": cid, "label": c_edge, "affinity": "hub", "why": c_why})

            # Connect this chat directly to the specific docs it actually edited or relates to semantically!
            sess_files = set(getattr(sess, "edited_files", []) or [])
            chat_hay = f"{c_title} {c_digest.get('state','')} {c_digest.get('goal','')}".lower()
            chat_tokens = {w for w in re.findall(r"[a-z]{4,}", chat_hay) if w not in {"this", "that", "with", "from", "have", "what", "your", "into", "about", "just"}}
            doc_links_added = 0
            for did, d in proj_docs_indexed:
                if doc_links_added >= 2:
                    break
                if str(d.abs_path) in sess_files or Path(d.rel_path).name in set(c_digest.get("touched_docs") or []):
                    links.append(
                        {
                            "source": cid,
                            "target": did,
                            "label": "drafted in chat" if is_book else "edited in this chat",
                            "affinity": "tight",
                            "why": f"{c_title} directly updated {d.title}.",
                        }
                    )
                    doc_links_added += 1
                    continue
                doc_hay = f"{d.title} {d.why_line} {d.summary[:120]}".lower()
                overlap = [w for w in chat_tokens if w in doc_hay]
                if len(overlap) >= 2:
                    topic_word = overlap[0]
                    links.append(
                        {
                            "source": cid,
                            "target": did,
                            "label": f"shapes {topic_word}",
                            "affinity": "topic",
                            "why": f"{c_title} directly relates to {d.title} ({', '.join(overlap[:3])}).",
                        }
                    )
                    doc_links_added += 1

        doc_nodes: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for idx, d in enumerate(docs):
            did = f"{slug}-{d.bubble_id}"
            watched_docs.append(f"{root}::{d.rel_path}")
            was_touched = str(d.abs_path) in touched_abs
            er = edge_reasons.get(did) or {}
            edge_lbl = er.get("edge") or ("edited in chat" if was_touched else d.why_line[:26].lower())
            edge_why = er.get("why") or f"{d.why_line} ({d.age_label})"
            repo_connections.append(
                {
                    "id": did,
                    "title": d.title,
                    "category": d.category,
                    "edge": edge_lbl,
                    "why": edge_why,
                }
            )
            b_dict = d.to_bubble()
            b_dict["id"] = did
            b_dict["cluster"] = cluster_id
            b_dict["doc_root"] = str(root)
            b_dict["project"] = brand
            b_dict["repo_kind"] = repo_kind
            b_dict["size"] = "lg" if (is_book and d.category == "thesis") else ("md" if idx < 3 or is_book else "sm")
            doc_age_sec = max(0.0, now_ts - d.mtime)
            b_dict["orbit"] = "inner" if doc_age_sec < 2700 else ("mid" if idx < 2 else "outer")
            doc_nodes.append(
                (b_dict, {"source": hub_id, "target": did, "label": edge_lbl, "affinity": "hub", "why": edge_why})
            )

        # Also add direct doc-to-doc cross-reference links inside each project!
        by_rel_proj = {d.rel_path: f"{slug}-{d.bubble_id}" for d in docs}
        by_name_proj = {Path(d.rel_path).name.lower(): f"{slug}-{d.bubble_id}" for d in docs}
        seen_proj_edges: set[tuple[str, str]] = set()
        for d in docs:
            src_id = f"{slug}-{d.bubble_id}"
            for ref in d.references:
                tgt_id = by_rel_proj.get(ref) or by_name_proj.get(Path(ref).name.lower())
                if tgt_id and tgt_id != src_id and (src_id, tgt_id) not in seen_proj_edges:
                    seen_proj_edges.add((src_id, tgt_id))
                    seen_proj_edges.add((tgt_id, src_id))
                    tgt_doc = next((x for x in docs if f"{slug}-{x.bubble_id}" == tgt_id), None)
                    lbl = (edge_reasons.get(tgt_id) or {}).get("edge") or (tgt_doc.why_line[:24].lower() if tgt_doc else "feeds into")
                    why = d.ref_reasons.get(ref) or (f"{d.title} connects directly to {tgt_doc.title}" if tgt_doc else "")
                    links.append({"source": src_id, "target": tgt_id, "label": lbl, "affinity": "topic", "why": why})

        total_words = sum(d.word_count for d in docs)

        def _book_spine_order(d: DocSummary) -> tuple[int, int, str]:
            low_rel = d.rel_path.lower()
            if d.category == "thesis" or any(k in low_rel for k in ("book_map", "book-map", "toc", "outline", "preface", "prologue")):
                return (0, 0, low_rel)
            num_m = re.match(r"^(?:.*/)?(\d+)[-_ ]", low_rel)
            if num_m:
                return (1, int(num_m.group(1)), low_rel)
            roman_map = {"0": 0, "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10}
            rm = re.search(r"\b(?:cornerstone|chapter|part|essay)\s+(0|[ivx]+|\d+)\b", (d.full_title or d.title).lower())
            if rm:
                tok = rm.group(1)
                val = int(tok) if tok.isdigit() else roman_map.get(tok, 99)
                return (1, val, low_rel)
            return (2, 0, low_rel)

        ordered_spine = sorted(docs, key=_book_spine_order) if is_book else docs
        chapter_docs = [
            {
                "id": f"{slug}-{d.bubble_id}",
                "title": d.full_title or d.title,
                "short_title": d.title,
                "category": d.category,
                "words": d.word_count,
                "sections": d.section_count,
                "age": d.age_label,
                "rel_path": d.rel_path,
            }
            for d in ordered_spine
        ]

        together = (repo_ai or {}).get("together") or (
            f"{brand} is a living book workspace — cornerstones, map, and original notes growing cleanly on their own island."
            if is_book
            else (f"{brand} is active right now." if (is_active_repo or repo_chats) else f"{brand} workspace.")
        )
        hub_subtitle = (repo_ai or {}).get("headline") or ("book · active" if (is_book and (is_active_repo or repo_chats)) else ("book" if is_book else ("active" if (is_active_repo or repo_chats) else "")))
        hub_bullets = (
            [f"{d.title} — {d.word_count:,} words ({d.age_label})" for d in docs[:6]] or ["Empty manuscript folder"]
            if is_book
            else (git["commits"][:5] or ["Clean git history"])
        )
        hub_metrics = (
            [
                {"label": "Chapters", "value": str(sum(1 for d in docs if d.category == "chapter"))},
                {"label": "Words", "value": f"{total_words:,}"},
                {"label": "Chats", "value": str(len(repo_chats))},
            ]
            if is_book
            else [
                {"label": "Docs", "value": str(len(docs))},
                {"label": "Active Chats", "value": str(len(repo_chats))},
            ]
        )
        bubbles.append(
            {
                "id": hub_id,
                "title": f"{brand}",
                "subtitle": hub_subtitle,
                "category": "book" if is_book else "repo",
                "repo_kind": repo_kind,
                "status": "live",
                "size": "xl",
                "cluster": cluster_id,
                "project": brand,
                "summary": together,
                "bullets": hub_bullets,
                "repo_state": {
                    "kind": repo_kind,
                    "has_git": has_git,
                    "branch": git["branch"] or ("manuscript" if is_book else "local"),
                    "root": str(root),
                    "brand": brand,
                    "ai_status": repo_ai_status,
                    "provider": (repo_ai or {}).get("provider", ""),
                    "headline": (repo_ai or {}).get("headline", ""),
                    "together": together,
                    "connections": repo_connections,
                    "commits": git["commits"][:6],
                    "dirty": git["dirty"][:12],
                    "docs": [d.rel_path for d in docs],
                    "chapters": chapter_docs,
                    "total_words": total_words,
                },
                "metrics": hub_metrics,
                "doc_path": "",
                "created_at": now_str,
                "updated_at": now_str,
                "fresh": is_active_repo,
            }
        )
        for dbub, dlink in doc_nodes:
            bubbles.append(dbub)
            links.append(dlink)

    # 2b. Pinned Web Browser reference tabs (from SpareMonitor's Real Browser `⌘D` / `sparemonitor browser pin`)
    try:
        global _WEB_PIN_STORE_SINGLETON
        from mindboard.browser_bridge import WebPinStore

        pin_path = get_state_file(".mindboard-pins.json", Path(__file__).resolve().parent.parent)
        if _WEB_PIN_STORE_SINGLETON is None or getattr(_WEB_PIN_STORE_SINGLETON, "path", None) != pin_path:
            _WEB_PIN_STORE_SINGLETON = WebPinStore(pin_path)
        pin_store = _WEB_PIN_STORE_SINGLETON
        existing_ids = {b["id"] for b in bubbles}
        for pin in pin_store.list_pins():
            pid = str(pin.get("id") or "")
            if not pid or pid in existing_ids:
                continue
            p_ws_raw = str(pin.get("workspace_root") or "").strip()
            p_ws = Path(p_ws_raw).expanduser().resolve() if p_ws_raw else None
            if p_ws and p_ws in repo_lookup:
                p_cluster, p_hub, p_brand, p_kind = repo_lookup[p_ws]
            elif repo_hub_ids:
                p_hub, p_brand, _, p_kind = repo_hub_ids[-1]
                p_cluster = f"proj-{p_hub.removeprefix('repo-')}"
            else:
                p_cluster, p_hub, p_brand, p_kind = "general-chats", "", "Web", "general"

            p_age_s = max(0, int(now_ts - float(pin.get("mtime") or now_ts)))
            p_age = "just now" if p_age_s < 60 else (f"{p_age_s // 60}m ago" if p_age_s < 3600 else f"{p_age_s // 3600}h ago")
            dom = str(pin.get("domain") or "web")
            existing_ids.add(pid)
            bubbles.append(
                {
                    "id": pid,
                    "title": str(pin.get("title") or dom)[:38],
                    "full_title": str(pin.get("title") or dom),
                    "subtitle": f"Web · {dom}",
                    "category": "product",
                    "repo_kind": p_kind,
                    "status": "live",
                    "size": "sm",
                    "cluster": p_cluster,
                    "project": p_brand,
                    "orbit": "mid",
                    "mtime": float(pin.get("mtime") or now_ts),
                    "summary": str(pin.get("summary") or ""),
                    "quote": str(pin.get("quote") or ""),
                    "bullets": [str(pin.get("url") or "")],
                    "external_url": str(pin.get("url") or ""),
                    "web_pin": True,
                    "metrics": [
                        {"label": "Domain", "value": dom},
                        {"label": "Pinned", "value": p_age},
                    ],
                    "doc_path": "",
                    "created_at": str(pin.get("created_at") or now_str),
                    "updated_at": str(pin.get("updated_at") or now_str),
                    "fresh": p_age_s < 900,
                }
            )
            parent_anchor = str(pin.get("parent_id") or "")
            anchor_id = parent_anchor if (parent_anchor and parent_anchor in existing_ids) else p_hub
            if anchor_id:
                links.append(
                    {
                        "source": anchor_id,
                        "target": pid,
                        "label": f"web · {dom[:18]}",
                        "affinity": "topic",
                        "why": str(pin.get("summary") or f"Pinned from Real Browser ({dom}).")[:140],
                    }
                )
    except Exception:
        pass

    if has_unassigned_chats:
        cluster_meta.append(
            {
                "id": "general-chats",
                "label": "GENERAL CHATS",
                "x": 0,
                "y": 460,
                "cat": "chat",
                "kind": "general",
                "active_rank": -1,
            }
        )

    # 3. Cross-project links:
    # (a) Truthful multi-workspace chat links: if a chat actively worked across a secondary workspace on the canvas
    #     (e.g. opened in a notes workspace while coding on SpareMonitor), connect the chat directly to that workspace hub!
    hub_by_id = {b["id"]: b for b in bubbles if b.get("repo_state")}
    seen_cross: set[tuple[str, str]] = set()
    for cid, sess, _, _, c_title, _, target_hub in chat_records:
        for rel_raw in sess.related_repo_roots:
            try:
                rel_p = Path(rel_raw).expanduser().resolve()
            except OSError:
                continue
            if rel_p not in repo_lookup:
                continue
            _, other_hub_id, other_brand, _ = repo_lookup[rel_p]
            if not other_hub_id or other_hub_id == target_hub:
                continue
            pair = (cid, other_hub_id)
            if pair in seen_cross:
                continue
            seen_cross.add(pair)
            lbl = f"context · {other_brand}"
            why = f"{c_title} works directly with {other_brand} across workspaces."
            links.append(
                {
                    "source": cid,
                    "target": other_hub_id,
                    "label": lbl,
                    "affinity": "cross",
                    "why": why,
                }
            )
            other_hub = hub_by_id.get(other_hub_id)
            if other_hub and isinstance(other_hub.get("repo_state"), dict):
                conns = other_hub["repo_state"].setdefault("connections", [])
                if not any(c.get("id") == cid for c in conns):
                    conns.append(
                        {
                            "id": cid,
                            "title": c_title,
                            "category": "chat",
                            "edge": f"cross-workspace · {sess.age_label}",
                            "why": why,
                        }
                    )

    # (b) Cross-project bridge ONLY when SpareMonitor itself is on the canvas AND powering a configured startup repo.
    # NEVER fabricate bridges between unrelated projects!
    mindboard_hub = next(
        (h for h in repo_hub_ids if any(tok in h[1].lower() for tok in ("mindboard", "sparemonitor"))),
        None,
    )
    if mindboard_hub is not None:
        mb_id, mb_brand, mb_root, _ = mindboard_hub
        startup_targets = [
            h for h in repo_hub_ids
            if h[0] != mb_id and h[3] == "startup" and h[2] in configured_root_set
        ]
        if startup_targets:
            tgt_id, tgt_brand, _, _ = startup_targets[0]
            links.append(
                {
                    "source": mb_id,
                    "target": tgt_id,
                    "label": f"live MDs for {tgt_brand}",
                    "affinity": "bridge",
                    "why": f"{mb_brand} powers the live spatial whiteboard over {tgt_brand}'s startup Markdown docs.",
                }
            )

    live_previews = discover_live_previews(active_chats, max_items=4)
    title_brands = " + ".join(b for _, b, _, _ in repo_hub_ids) or "Workspace"
    return {
        "id": "universe",
        "title": f"All Active · {title_brands}",
        "subtitle": "Every active project, book, MD, and live chat on one whiteboard",
        "workspace_root": allowed_roots[0] if allowed_roots else "",
        "allowed_roots": allowed_roots,
        "watched_docs": watched_docs,
        "live_previews": live_previews,
        "clusters": cluster_meta,
        "auto_docs": True,
        "readonly": True,
        "updated_at": now_str,
        "bubbles": bubbles,
        "links": links,
    }


def _brief_item_id(prefix: str, project: str, text: str) -> str:
    norm = re.sub(r"\s+", " ", f"{(project or '').strip().lower()}|{(text or '').strip().lower()[:72]}")
    return f"{prefix}-{hashlib.sha1(norm.encode('utf-8', errors='ignore')).hexdigest()[:10]}"


def _extract_focus_tokens(text: str) -> set[str]:
    stop = {
        "the", "and", "for", "with", "that", "this", "from", "your", "into", "what",
        "need", "needs", "check", "work", "working", "chat", "active", "thread", "project",
        "mindboard", "today", "open", "next", "make", "update", "review", "file", "files",
    }
    raw = re.findall(r"[a-z0-9]{3,}", (text or "").lower())
    return {tok for tok in raw if tok not in stop}


_DANGLING_CUE_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "before", "by", "for", "from",
    "further", "in", "into", "is", "it", "now", "of", "on", "or", "so", "that",
    "the", "their", "then", "to", "until", "was", "were", "when", "which", "while", "with",
}
_DONE_STATUS_RE = re.compile(
    r"(?:^the\s+agent\s+(?:implemented|built|fixed|updated|shipped|added|created|verified)\b|"
    r"\b(?:shipped|verified live|is live|are now live|now live|completed|ready for use|"
    r"added to|user added|no action|all done|finished|implemented and verified)\b)",
    re.IGNORECASE,
)


def _trim_prompt_cue(text: str, max_words: int = 8, max_chars: int = 50) -> str:
    """Distill a verbose agent sentence into a crisp, 1-line prompt-ready cue with zero dangling words."""
    clean = re.sub(r"\s+", " ", (text or "")).strip().strip("\"'`")
    if not clean:
        return ""
    # Strip verbose lead-ins so the cue starts directly with the actionable verb/topic
    clean = re.sub(
        r"^(?:the\s+(?:user|founder|agent)\s+(?:needs?\s+to|should|is|has|will|can|now)\s+|"
        r"user\s+(?:to|added|has|can|should)\s+|you\s+(?:need\s+to|should|can)\s+|"
        r"next\s*(?:step|up)?\s*[:\-—]\s*|decide\s+(?:whether\s+to\s+)?|"
        r"confirm\s+if\s+|waiting\s+(?:on\s+you\s+)?to\s+|"
        r"feature\s+(?:is\s+)?|"
        r"the\s+[a-z0-9_-]+\s+(?:now\s+)?(?:displays?|shows?|provides?|offers?)\s+)",
        "",
        clean,
        flags=re.IGNORECASE,
    ).strip()
    # Keep first crisp sentence or clause before verbose trailing commentary
    first_sent = re.split(r"(?<=[.!?])\s+|\s+[—–]\s+|\s+before\s+proceeding\b", clean, maxsplit=1)[0].strip().rstrip(".,;:")
    if first_sent:
        clean = first_sent
    words = clean.split()
    if len(words) > max_words:
        words = words[:max_words]
    while len(words) > 2 and words[-1].lower().rstrip(",;:-") in _DANGLING_CUE_WORDS:
        words.pop()
    clean = " ".join(words).rstrip(",;:-")
    while len(clean) > max_chars and " " in clean:
        clean = clean.rsplit(" ", 1)[0].rstrip(",;:-")
        parts = clean.split()
        while len(parts) > 2 and parts[-1].lower().rstrip(",;:-") in _DANGLING_CUE_WORDS:
            parts.pop()
        clean = " ".join(parts).rstrip(",;:-")
    if not clean:
        return ""
    return clean[0].upper() + clean[1:]


def compute_thread_temperature(
    turns: int,
    age_seconds: int,
    *,
    is_working: bool = False,
    expired: bool = False,
    cadence: dict[str, Any] | None = None,
) -> str:
    """Classify a chat thread's heat from message count + recency: hot | warm | cooling | cold.

    Base Fibonacci idle cadence (1–2 msgs): Warm (< 3m) -> Cooling (3m–8m) -> Cold (8m+).
    Multi-turn threads carry thermal mass so ongoing conversations don't prematurely freeze:
      - 3 msgs: 2× base cadence before Cooling / Cold
      - 4 msgs: 3× base cadence before Cooling / Cold
      - 5+ msgs (long thread): holds Hot & Warm proportionally longer and NEVER turns Cold
        while still active (at most Cooling until it genuinely expires after CHAT_ACTIVE_TTL_SECONDS).
    """
    t = max(0, int(turns or 0))
    age = max(0, int(age_seconds or 0))
    if expired:
        return "cold"
    if is_working:
        return "hot" if t >= 3 else "warm"
    cad = cadence if isinstance(cadence, dict) else {}
    try:
        hot_max_min = max(1, min(60, int(round(float(cad.get("hot_max_min", 2))))))
    except (TypeError, ValueError):
        hot_max_min = 2
    try:
        cooling_min = max(hot_max_min, min(120, int(round(float(cad.get("cooling_min", 3))))))
    except (TypeError, ValueError):
        cooling_min = max(hot_max_min, 3)
    try:
        cold_min = max(cooling_min + 1, min(240, int(round(float(cad.get("cold_min", 8))))))
    except (TypeError, ValueError):
        cold_min = max(cooling_min + 1, 8)
    if t >= 5:
        extra = min(6, t - 5)
        hot_sec = int(round(hot_max_min * 60 * (2.0 + 0.5 * extra)))
        warm_sec = int(round(max(hot_sec + cooling_min * 60, cold_min * 60 * (1.5 + 0.25 * extra))))
        if age < hot_sec:
            return "hot"
        if age < warm_sec:
            return "warm"
        return "cooling"
    mass = 1 if t <= 2 else (t - 1)  # 1-2 msgs -> 1x, 3 msgs -> 2x, 4 msgs -> 3x
    if age < cooling_min * 60 * mass:
        return "warm"
    if age >= cold_min * 60 * mass:
        return "cold"
    return "cooling"


def _compact_thread_cue(
    bubble: dict[str, Any],
    chat_digest: dict[str, Any],
    latest_turn: dict[str, Any],
    decision: str,
) -> tuple[str, str]:
    """Return (cue_kind, cue_text) so a founder knows immediately how to prompt this chat.

    cue_kind is one of: 'live' | 'next' | 'ready'.
    """
    pending_qs = chat_digest.get("pending_questions") or []
    if pending_qs and isinstance(pending_qs[0], dict):
        q_txt = str(pending_qs[0].get("question") or "").strip()
        if q_txt:
            return ("question", _trim_prompt_cue(q_txt, max_words=9, max_chars=58) or "Waiting on your choice")
    is_working = bool(chat_digest.get("is_working"))
    if is_working:
        raw_live = str(latest_turn.get("headline") or bubble.get("subtitle") or "Running your latest prompt").strip()
        return ("live", _trim_prompt_cue(raw_live, max_words=7, max_chars=48) or "Working on your prompt")

    next_candidates = [decision]
    for nxt in (chat_digest.get("next_up") or [])[:2]:
        if isinstance(nxt, str) and nxt.strip():
            next_candidates.append(nxt.strip())
    for cand in next_candidates:
        if not cand or _DONE_STATUS_RE.search(cand):
            continue
        cue = _trim_prompt_cue(cand, max_words=8, max_chars=50)
        if cue and not re.search(r"\b(?:no errors)\b", cue, re.I):
            return ("next", cue)

    locked = chat_digest.get("locked") or []
    ready_candidates = [
        str(locked[0]).strip() if locked else "",
        str(bubble.get("subtitle") or "").strip(),
        str(latest_turn.get("headline") or "").strip(),
        decision,
        str(latest_turn.get("what_happened") or "").strip(),
    ]
    for cand in ready_candidates:
        if not cand or re.match(r"^(?:AGY|Claude)\s*·", cand):
            continue
        cue = _trim_prompt_cue(cand, max_words=7, max_chars=48)
        if cue:
            return ("ready", cue)
    return ("ready", "Ready for next prompt")


def build_overnight_briefing(
    workspace_roots: list[str],
    universe_board: dict[str, Any] | None = None,
    *,
    calendar_payload: dict[str, Any] | None = None,
    checked_decisions: dict[str, dict[str, Any]] | None = None,
    active_bubble_id: str = "",
    enable_ai: bool = True,
    on_ai_ready: Callable[[], None] | None = None,
    trigger_ai_async: bool = True,
    temp_cadence: dict[str, Any] | None = None,
    sessions: list[ChatSession] | None = None,
) -> dict[str, Any]:
    """Synthesize a live 'Where You Left Off' & Daily Progress Tracker briefing.

    Combines active chats, open decisions waiting on the founder, founder calendar to-dos,
    shipped/done wins today, a live 'are you doing what needed to be done?' focus alignment check,
    fresh visual deliverables, HANDOFF.md notes, and uncommitted git work across repos.
    """
    ub = universe_board if universe_board is not None else build_universe_board(workspace_roots, enable_ai=enable_ai)
    bubbles = ub.get("bubbles") or []
    now_ts = time.time()
    now_dt = datetime.now().astimezone()
    today_iso = now_dt.date().isoformat()
    checked_map = checked_decisions if isinstance(checked_decisions, dict) else {}

    chats = sorted(
        [b for b in bubbles if b.get("category") == "chat"],
        key=lambda x: float(x.get("mtime") or 0.0),
        reverse=True,
    )
    artifacts = sorted(
        [b for b in bubbles if b.get("is_artifact")],
        key=lambda x: float(x.get("mtime") or 0.0),
        reverse=True,
    )
    repos = [b for b in bubbles if b.get("repo_state")]

    open_decisions: list[dict[str, Any]] = []
    seen_dec: set[str] = set()

    def _add_decision(text: str, bubble: dict[str, Any], source_label: str) -> None:
        clean = (text or "").strip()
        if not clean or len(clean) < 10:
            return
        sig = clean.lower()[:42]
        if sig in seen_dec:
            return
        seen_dec.add(sig)
        proj = (bubble.get("cluster") or "").replace("proj-", "")
        did = _brief_item_id("dec", proj, clean)
        is_done = bool(checked_map.get(did, {}).get("done"))
        open_decisions.append(
            {
                "id": did,
                "text": clean,
                "done": is_done,
                "checked_at": str(checked_map.get(did, {}).get("at") or ""),
                "bubble_id": bubble.get("id") or "",
                "title": bubble.get("full_title") or bubble.get("title") or "",
                "project": proj,
                "source": source_label,
                "mtime": float(bubble.get("mtime") or 0.0),
                "has_visuals": bool(bubble.get("has_visuals") or (bubble.get("pop_in") or {}).get("latest_image_path")),
            }
        )

    for art in artifacts[:4]:
        pop = art.get("pop_in") or {}
        if pop.get("decision"):
            _add_decision(str(pop["decision"]), art, "Visual report")

    cluster_labels = {
        str(cl.get("id") or ""): str(cl.get("label") or cl.get("title") or "").strip()
        for cl in (ub.get("clusters") or [])
        if isinstance(cl, dict) and cl.get("id")
    }

    canvas_chat_by_sid: dict[str, dict[str, Any]] = {}
    all_sessions = list(sessions) if sessions is not None else discover_recent_chats(limit=12)
    sess_by_id: dict[str, ChatSession] = {s.session_id: s for s in all_sessions}
    for b in chats:
        cd_b = b.get("chat_digest") or {}
        sid_b = str(cd_b.get("session_id") or "")
        if sid_b:
            # Refresh exp_future from live disk/mem cache so stale live_cache["universe"] RAM never serves old prompts!
            s_obj = sess_by_id.get(sid_b)
            is_w_b = False
            if s_obj:
                is_w_b = _is_session_working(s_obj, now_ts=now_ts)
                ts_b, sr_b = _detect_session_stop(s_obj, now_ts=now_ts)
                last_ex_b = s_obj.exchanges[-1] if s_obj.exchanges else None
                latest_ask_b = (last_ex_b.ask if last_ex_b and last_ex_b.ask else "") or (s_obj.user_messages[-1] if s_obj.user_messages else "")
                latest_wip_b = (last_ex_b.wip_note if last_ex_b else "") or ""
                latest_reply_b = str((last_ex_b.raw_reply or last_ex_b.outcome) if last_ex_b else "").strip()
                eff_turns_b = len(s_obj.user_messages)
                pending_msg_b = ""
                try:
                    from mindboard.dispatch import get_pending_dispatch_prompt

                    pending_msg_b, eff_t_b = get_pending_dispatch_prompt(
                        s_obj.session_id,
                        current_turns=eff_turns_b,
                        latest_user_message=latest_ask_b,
                    )
                    if pending_msg_b:
                        latest_ask_b = pending_msg_b
                        eff_turns_b = eff_t_b
                        latest_reply_b = ""
                        latest_wip_b = ""
                        is_w_b = True
                except Exception:
                    pass
                is_client_pending_b = bool(s_obj.client_reply_pending or pending_msg_b)
                if is_client_pending_b:
                    latest_wip_b = ""
                    latest_reply_b = ""
                working_phase_b = _resolve_working_phase(
                    is_w_b,
                    wip_note=latest_wip_b,
                    latest_reply=latest_reply_b,
                    client_reply_pending=is_client_pending_b,
                )
                cd_b["is_working"] = is_w_b
                cd_b["waiting_since"] = (float(s_obj.turn_started_at or 0.0) or float(s_obj.mtime or 0.0)) if is_w_b else 0.0
                cd_b["working_phase"] = working_phase_b
                cd_b["wip_note"] = latest_wip_b
                cd_b["turn_stopped"] = ts_b
                cd_b["stop_reason"] = sr_b
                cd_b["client_reply_pending"] = is_client_pending_b
                cd_b["needs_user_input"] = bool(s_obj.pending_questions)
                cd_b["pending_questions"] = list(s_obj.pending_questions or [])
                cd_b["pending_question_step"] = int(getattr(s_obj, "pending_question_step", -1))
                if not is_w_b and isinstance(cd_b.get("exp_future"), dict):
                    cd_b["exp_future"]["agent_responding"] = False
                    cd_b["exp_future"]["working_phase"] = ""
                if len(s_obj.user_messages) > int(cd_b.get("turns") or 0):
                    cd_b["turns"] = len(s_obj.user_messages)
                if latest_ask_b and (pending_msg_b or len(s_obj.user_messages) >= int(cd_b.get("turns") or 0)):
                    cd_b["latest_ask"] = _clean_snippet(latest_ask_b, 180)
                if float(s_obj.mtime or 0.0) > float(cd_b.get("mtime") or 0.0):
                    cd_b["mtime"] = s_obj.mtime
                    b["mtime"] = max(float(b.get("mtime") or 0.0), float(s_obj.mtime or 0.0))
            if s_obj and enable_ai:
                md_d, code_f = _relative_touched(s_obj)
                comp_p = [
                    (ex.ask, ex.raw_reply or ex.outcome)
                    for ex in s_obj.exchanges
                    if len((ex.raw_reply or ex.outcome).strip()) >= 20
                ]
                fut_p = comp_p[-2:] if comp_p else [(ex.ask, ex.raw_reply or ex.outcome) for ex in s_obj.exchanges[-2:]]
                lt_b = cd_b.get("latest_turn") or {}
                raw_d = str(lt_b.get("decision") or (cd_b.get("next_up") or [""])[0] or "")
                turl_b = str(lt_b.get("test_url") or _extract_session_test_url(s_obj) or "")
                native_clean_b = s_obj._clean_native_title(46)

                def _pick_b_title(*cands: str) -> str:
                    for cand in cands:
                        c = str(cand or "").strip()
                        if c and len(c) >= 4 and not looks_like_raw_prompt_title(c, latest_ask_b):
                            return c
                    return ""

                def _sync_bubble_title(new_title: str) -> None:
                    clean_t = str(new_title or "").strip()
                    if not clean_t:
                        return
                    cd_b["thread_title"] = clean_t
                    b["full_title"] = clean_t
                    b["title"] = _clean_snippet(clean_t, 44, title_mode=True)
                    if isinstance(b.get("reply_target"), dict):
                        b["reply_target"]["chat_title"] = b["title"]

                all_asks_b = [ex.ask for ex in s_obj.exchanges if ex.ask] + ([pending_msg_b] if pending_msg_b else [])
                pending_or_stopped_b = bool(ts_b or (last_ex_b is not None and len(latest_reply_b) < 15))
                if is_w_b:
                    fast_t_b = get_cached_thread_title(
                        s_obj.session_id,
                        latest_ask_b,
                        pending_questions=s_obj.pending_questions,
                        wip_note=latest_wip_b,
                        last_reply=latest_reply_b,
                        touched=md_d + code_f,
                        repo_name=s_obj.repo_name,
                        repo_root=s_obj.repo_root,
                        source_turns=eff_turns_b,
                        trigger_async=trigger_ai_async,
                        on_ready=on_ai_ready,
                    )
                    prev_f = get_cached_thread_future(
                        s_obj.session_id,
                        comp_p[-2:],
                        md_d + code_f,
                        all_asks=all_asks_b,
                        raw_title=(fast_t_b.get("title") or "") or b.get("title") or s_obj.title,
                        decision="",
                        live_test_url=turl_b,
                        source_turns=eff_turns_b,
                        source_mtime=s_obj.mtime,
                        repo_name=s_obj.repo_name,
                        repo_root=s_obj.repo_root,
                        trigger_async=False,
                    )
                    prev_same_turn_b = (
                        str((prev_f or {}).get("plain_title") or "")
                        if (
                            prev_f
                            and not prev_f.get("is_stale")
                            and int(prev_f.get("source_turns") or 0) == eff_turns_b
                            and prev_f.get("ready")
                        )
                        else ""
                    )
                    working_title_b = _pick_b_title(
                        fast_t_b.get("title") if fast_t_b.get("ready") else "",
                        prev_same_turn_b,
                        native_clean_b if eff_turns_b <= 1 else "",
                        fast_t_b.get("title") or "",
                        str(cd_b.get("thread_title") or "") if eff_turns_b <= 1 else "",
                        s_obj.title,
                    ) or s_obj.title
                    cd_b["exp_future"] = {
                        **(prev_f or {}),
                        "session_id": s_obj.session_id,
                        "plain_title": working_title_b,
                        "title_ready": bool(fast_t_b.get("ready") or prev_same_turn_b or (native_clean_b and eff_turns_b <= 1)),
                        "prompts": [],
                        "ready": False,
                        "is_stale": True,
                        "agent_responding": True,
                        "working_phase": working_phase_b,
                        "client_reply_pending": is_client_pending_b,
                        "wip_note": latest_wip_b,
                    }
                    _sync_bubble_title(working_title_b)
                elif pending_or_stopped_b:
                    fast_t_b = get_cached_thread_title(
                        s_obj.session_id,
                        latest_ask_b,
                        pending_questions=s_obj.pending_questions,
                        wip_note=latest_wip_b,
                        last_reply=latest_reply_b,
                        touched=md_d + code_f,
                        repo_name=s_obj.repo_name,
                        repo_root=s_obj.repo_root,
                        source_turns=eff_turns_b,
                        trigger_async=trigger_ai_async,
                        on_ready=on_ai_ready,
                    )
                    pending_title_b = _pick_b_title(
                        fast_t_b.get("title") if fast_t_b.get("ready") else "",
                        native_clean_b if eff_turns_b <= 1 else "",
                        fast_t_b.get("title") or "",
                        s_obj.title,
                    ) or s_obj.title
                    prev_ef_b = cd_b.get("exp_future") if isinstance(cd_b.get("exp_future"), dict) else {}
                    cd_b["exp_future"] = {
                        **prev_ef_b,
                        "session_id": s_obj.session_id,
                        "plain_title": pending_title_b,
                        "title_ready": bool(fast_t_b.get("ready") or (native_clean_b and eff_turns_b <= 1)),
                        "plain_where": sr_b or str(prev_ef_b.get("plain_where") or "") or "Waiting for the agent to reply before building Next Prompt Picks.",
                        "is_done": False,
                        "prompts": prev_ef_b.get("prompts") or [] if ts_b else [],
                        "ready": bool(ts_b),
                        "is_stale": not bool(ts_b),
                        "turn_stopped": bool(ts_b),
                        "agent_responding": False,
                        "source_turns": eff_turns_b,
                        "source_mtime": round(float(s_obj.mtime or 0.0), 2),
                    }
                    _sync_bubble_title(pending_title_b)
                else:
                    cached_t_b = get_cached_thread_title(
                        s_obj.session_id,
                        latest_ask_b,
                        pending_questions=s_obj.pending_questions,
                        wip_note=latest_wip_b,
                        last_reply=latest_reply_b,
                        touched=md_d + code_f,
                        repo_name=s_obj.repo_name,
                        repo_root=s_obj.repo_root,
                        source_turns=eff_turns_b,
                        trigger_async=False,
                    )
                    fresh_raw_b = _pick_b_title(
                        cached_t_b.get("title") if cached_t_b.get("ready") else "",
                        (cached_t_b.get("title") or "") if eff_turns_b > 1 else "",
                        str(cd_b.get("thread_title") or "") if eff_turns_b <= 1 else "",
                        b.get("title") or "",
                        s_obj.title,
                    ) or s_obj.title
                    tb_b: dict[str, Any] | None = None
                    if comp_p:
                        tb_b, ef_b = synthesize_active_turn_fused(
                            s_obj.session_id,
                            comp_p[-2:],
                            md_d + code_f,
                            all_asks=all_asks_b,
                            raw_title=fresh_raw_b,
                            fallback_decision=raw_d,
                            live_test_url=turl_b,
                            source_turns=eff_turns_b,
                            source_mtime=s_obj.mtime,
                            repo_name=s_obj.repo_name,
                            repo_root=s_obj.repo_root,
                            trigger_async=trigger_ai_async,
                            priority_level=2 if (now_ts - float(s_obj.mtime or 0.0)) < 900 else 1,
                            on_ready=on_ai_ready,
                        )
                        if tb_b and tb_b.get("ready", True) and not tb_b.get("is_stale"):
                            lt_b = {
                                **(lt_b if isinstance(lt_b, dict) else {}),
                                "headline": tb_b.get("headline", ""),
                                "what_happened": tb_b.get("what_happened", ""),
                                "bullets": tb_b.get("bullets", []),
                                "decision": tb_b.get("decision", ""),
                                "ask": latest_ask_b or (lt_b.get("ask", "") if isinstance(lt_b, dict) else ""),
                                "mtime": s_obj.mtime,
                                "ready": True,
                                "synthesizing": False,
                                "test_url": turl_b,
                            }
                            cd_b["latest_turn"] = lt_b
                    else:
                        ef_b = get_cached_thread_future(
                            s_obj.session_id,
                            fut_p,
                            md_d + code_f,
                            all_asks=all_asks_b,
                            raw_title=fresh_raw_b,
                            decision=raw_d,
                            live_test_url=turl_b,
                            source_turns=eff_turns_b,
                            source_mtime=s_obj.mtime,
                            repo_name=s_obj.repo_name,
                            repo_root=s_obj.repo_root,
                            trigger_async=trigger_ai_async,
                            on_ready=on_ai_ready,
                        )
                    ef_b_ready = bool(ef_b.get("ready") and not ef_b.get("is_stale"))
                    if not ef_b_ready or looks_like_raw_prompt_title(str(ef_b.get("plain_title") or ""), latest_ask_b):
                        fast_t_b = (
                            cached_t_b
                            if cached_t_b.get("ready")
                            else get_cached_thread_title(
                                s_obj.session_id,
                                latest_ask_b,
                                pending_questions=s_obj.pending_questions,
                                wip_note=latest_wip_b,
                                last_reply=latest_reply_b,
                                touched=md_d + code_f,
                                repo_name=s_obj.repo_name,
                                repo_root=s_obj.repo_root,
                                source_turns=eff_turns_b,
                                trigger_async=trigger_ai_async and not ef_b_ready,
                                on_ready=on_ai_ready,
                            )
                        )
                        tb_b_ready = bool(lt_b.get("ready") and lt_b.get("headline"))
                        resolved_b = _pick_b_title(
                            fast_t_b.get("title") if fast_t_b.get("ready") else "",
                            str(lt_b.get("headline") or "") if tb_b_ready else "",
                            (fast_t_b.get("title") or "") if eff_turns_b > 1 else "",
                            str(ef_b.get("plain_title") or ""),
                            fresh_raw_b,
                            s_obj.title,
                        ) or s_obj.title
                        ef_b = {
                            **ef_b,
                            "plain_title": resolved_b,
                            "title_ready": bool(fast_t_b.get("ready") or tb_b_ready),
                        }
                    else:
                        resolved_b = str(ef_b.get("plain_title") or "").strip() or fresh_raw_b
                    cd_b["exp_future"] = ef_b
                    _sync_bubble_title(resolved_b)
            elif s_obj and eff_turns_b > 1 and not latest_reply_b:
                # Non-AI fallback when a new prompt landed without a reply yet
                fresh_local = s_obj.full_title or s_obj.title
                if fresh_local:
                    cd_b["thread_title"] = fresh_local
                    b["full_title"] = fresh_local
                    b["title"] = _clean_snippet(fresh_local, 44, title_mode=True)
            canvas_chat_by_sid[sid_b] = b

    # Discover up to 12 recent chats across workspaces so older threads stay grouped & clickable
    # in the Left Rail without bloating the canvas beyond its 5 active orbs!
    merged_chats: list[dict[str, Any]] = list(chats)
    seen_sids: set[str] = set(canvas_chat_by_sid.keys())
    for sess in all_sessions:
        if sess.session_id in seen_sids:
            continue
        seen_sids.add(sess.session_id)
        sess_is_active = (now_ts - float(sess.mtime or 0.0)) <= CHAT_ACTIVE_TTL_SECONDS
        # Keep active off-canvas chats' titles fresh too (non-active expired threads stay strictly cache-only)
        s_digest, s_ai = _session_digest_payload(
            sess,
            enable_ai=enable_ai,
            trigger_ai_async=bool(trigger_ai_async and sess_is_active),
            on_ai_ready=on_ai_ready if sess_is_active else None,
        )
        s_brand = _brand_for_workspace(Path(sess.repo_root)) if sess.repo_root else (sess.repo_name or "Workspace")
        s_slug = re.sub(r"[^a-z0-9]+", "-", re.sub(r"['’]", "", s_brand.lower())).strip("-") or "workspace"
        s_cid = f"chat-{sess.session_id[:10]}"
        s_digest_title = str(s_digest.get("thread_title") or "").strip()
        s_title = s_digest_title or (s_ai or {}).get("headline") or sess.title
        s_full = s_digest_title or (s_ai or {}).get("headline") or sess.full_title
        agent_tag = _agent_short_tag(sess.source)
        merged_chats.append(
            {
                "id": s_cid,
                "title": s_title,
                "full_title": s_full,
                "subtitle": f"{agent_tag} · {sess.repo_name} · {sess.age_label}",
                "category": "chat",
                "status": "ready",
                "size": "md",
                "cluster": f"proj-{s_slug}",
                "_brand_label": s_brand,
                "_off_canvas": True,
                "mtime": sess.mtime,
                "has_visuals": bool(s_digest.get("visuals")),
                "reply_target": {
                    "session_id": sess.session_id,
                    "agent": sess.source,
                    "chat_title": s_title,
                    "raw_title": sess.native_title or sess._first_clean_prompt()[:64] or sess.title,
                    "repo_root": sess.repo_root,
                    "bubble_id": s_cid,
                },
                "summary": s_digest.get("state") or s_digest.get("goal") or "",
                "quote": s_digest.get("latest_ask") or "",
                "bullets": s_digest.get("locked") or s_digest.get("decisions") or [],
                "chat_digest": s_digest,
                "metrics": [
                    {"label": "Agent", "value": sess.source},
                    {"label": "Repo", "value": sess.repo_name},
                    {"label": "Turns", "value": str(len(sess.user_messages))},
                    {"label": "Active", "value": sess.age_label},
                ],
                "doc_path": "",
            }
        )
    merged_chats.sort(key=lambda x: float(x.get("mtime") or 0.0), reverse=True)

    unfinished_threads: list[dict[str, Any]] = []
    expired_threads: list[dict[str, Any]] = []
    for c in merged_chats[:12]:
        cd = c.get("chat_digest") or {}
        lt = cd.get("latest_turn") or {}
        ef = cd.get("exp_future") or {}
        dec = str(lt.get("decision") or "").strip()
        if not dec and cd.get("next_up"):
            dec = str((cd.get("next_up") or [""])[0]).strip()

        raw_mtime = float(c.get("mtime") or 0.0)
        age_secs = max(0, int(now_ts - raw_mtime)) if raw_mtime > 0 else 0
        is_expired = raw_mtime > 0 and (age_secs > CHAT_ACTIVE_TTL_SECONDS)
        pending_qs = cd.get("pending_questions") or []
        needs_user_input = (not is_expired) and bool(cd.get("needs_user_input") or pending_qs)
        is_working = (not is_expired) and (not needs_user_input) and (not bool(cd.get("turn_stopped"))) and (bool(cd.get("is_working")) or bool(ef.get("agent_responding"))) and (age_secs <= 900)
        turn_stopped = (not is_expired) and (not needs_user_input) and (not is_working) and bool(cd.get("turn_stopped"))
        stop_reason = str(cd.get("stop_reason") or "").strip() if turn_stopped else ""

        if dec and not c.get("_off_canvas") and not is_expired:
            _add_decision(dec, c, f"{cd.get('agent', 'chat')} chat")

        age_lbl = (
            f"{age_secs}s ago"
            if age_secs < 60
            else (f"{age_secs // 60}m ago" if age_secs < 3600 else (f"{age_secs // 3600}h ago" if age_secs < 86400 else f"{age_secs // 86400}d ago"))
        )
        visuals = cd.get("visuals") or []
        cid = str(c.get("cluster") or "")
        proj_slug = cid.replace("proj-", "")
        repo_lbl = cluster_labels.get(cid) or str(c.get("_brand_label") or "") or proj_slug or "Workspace"
        raw_glance = str(
            lt.get("what_happened")
            or cd.get("state")
            or c.get("subtitle")
            or dec
            or c.get("summary")
            or ""
        ).strip()
        raw_glance = re.sub(r"\s+", " ", raw_glance)
        cue_kind, cue_text = _compact_thread_cue(c, cd, lt, dec)
        turn_count = int(cd.get("turns") or len(cd.get("exchanges") or []) or 1)
        temp_key = compute_thread_temperature(
            turn_count,
            age_secs,
            is_working=is_working,
            expired=is_expired,
            cadence=temp_cadence,
        )
        is_done_flag = bool(ef.get("is_done")) and (not needs_user_input)
        turn_state = (
            "expired"
            if is_expired
            else ("waiting_agent" if is_working else ("done" if is_done_flag else "ready_for_user"))
        )
        sid_cur = str(cd.get("session_id") or "")
        s_live = sess_by_id.get(sid_cur) if sid_cur else None
        live_client_pending = bool(
            cd.get("client_reply_pending")
            or ef.get("client_reply_pending")
            or (s_live and s_live.client_reply_pending)
        )
        live_wip = (
            ""
            if live_client_pending
            else str(
                ef.get("wip_note")
                or cd.get("wip_note")
                or (s_live.exchanges[-1].wip_note if (s_live and s_live.exchanges) else "")
                or ""
            ).strip()
        )
        live_reply_txt = (
            ""
            if live_client_pending
            else str(
                (s_live.exchanges[-1].raw_reply or s_live.exchanges[-1].outcome)
                if (s_live and s_live.exchanges)
                else ""
            ).strip()
        )
        live_working_phase = (
            str(cd.get("working_phase") or ef.get("working_phase") or "").strip()
            if (is_working and (cd.get("working_phase") or ef.get("working_phase")))
            else _resolve_working_phase(
                is_working,
                wip_note=live_wip,
                latest_reply=live_reply_txt,
                client_reply_pending=live_client_pending,
            )
        )
        cd["working_phase"] = live_working_phase
        cd["wip_note"] = live_wip[:180]
        latest_ask_txt = str(cd.get("latest_ask") or lt.get("ask") or "").strip()[:180]
        clean_entry_plain = str(ef.get("plain_title") or cd.get("thread_title") or "").strip()
        thread_entry = {
            "bubble_id": c.get("id") or "",
            "session_id": sid_cur,
            "repo_root": (c.get("reply_target") or {}).get("repo_root") or "",
            "title": c.get("full_title") or c.get("title") or "Active thread",
            "short_title": c.get("title") or "",
            "plain_title": clean_entry_plain,
            "plain_where": str(ef.get("plain_where") or ""),
            "is_done": is_done_flag,
            "turn_state": turn_state,
            "wip_note": live_wip[:180],
            "latest_ask": latest_ask_txt,
            "prompts": ef.get("prompts") or [],
            "prompts_ready": bool(ef.get("ready")),
            "on_canvas": (not bool(c.get("_off_canvas"))) and (not is_expired),
            "expired": is_expired,
            "age_seconds": age_secs,
            "turns": turn_count,
            "temperature": temp_key,
            "virtual_bubble": c,
            "agent": cd.get("agent") or "chat",
            "project": proj_slug,
            "repo_label": repo_lbl,
            "age": age_lbl,
            "mtime": raw_mtime,
            "waiting_since": (
                float(cd.get("waiting_since") or 0.0)
                or (float(s_live.turn_started_at or 0.0) if s_live else 0.0)
                or raw_mtime
            ) if is_working else 0.0,
            "is_working": is_working,
            "working_phase": live_working_phase,
            "needs_user_input": needs_user_input,
            "pending_questions": list(pending_qs) if needs_user_input else [],
            "pending_question_step": int(cd.get("pending_question_step", -1)) if needs_user_input else -1,
            "turn_stopped": turn_stopped,
            "stop_reason": stop_reason,
            "summary": raw_glance[:200],
            "glance": cue_text,
            "cue_kind": cue_kind,
            "decision": dec,
            "visual_count": len(visuals),
            "top_visual": visuals[0] if visuals else None,
        }
        if is_expired:
            if age_secs <= (CHAT_ACTIVE_TTL_SECONDS + PAST_THREAD_RETENTION_SECONDS):
                expired_threads.append(thread_entry)
        else:
            unfinished_threads.append(thread_entry)

    # Sort open decisions: unchecked first, then checked-off today
    open_decisions.sort(key=lambda d: (bool(d.get("done")), -float(d.get("mtime") or 0.0)))

    # Merge human-owned Calendar To-Dos / Deadlines / Launches due soon or completed
    my_todos: list[dict[str, Any]] = []
    horizon_iso = (now_dt.date() + timedelta(days=14)).isoformat()
    raw_cal_items = (calendar_payload or {}).get("items") or []
    for it in raw_cal_items:
        if not isinstance(it, dict):
            continue
        kind = str(it.get("kind") or "todo").lower()
        if kind not in ("todo", "deadline", "launch", "milestone"):
            continue
        owner = str(it.get("owner") or "me").lower()
        if owner == "agent" and not it.get("human_only"):
            continue
        done_flag = bool(it.get("done"))
        start_d = str(it.get("start_date") or "")
        end_d = str(it.get("end_date") or start_d)
        # Keep items that are overdue, active today, upcoming within 14d, or already checked off
        is_relevant = done_flag or (not start_d) or (start_d <= horizon_iso)
        if not is_relevant:
            continue
        overdue = (not done_flag) and bool(end_d) and end_d < today_iso
        due_today = (not done_flag) and bool(start_d) and start_d <= today_iso <= (end_d or start_d)
        my_todos.append(
            {
                "id": str(it.get("id") or ""),
                "title": str(it.get("title") or "").strip(),
                "project": str(it.get("project") or "").strip(),
                "kind": kind,
                "owner": owner,
                "owner_label": str(it.get("owner_label") or ("Only you" if owner == "me" else "Shared")),
                "start_date": start_d,
                "end_date": end_d,
                "done": done_flag,
                "overdue": overdue,
                "due_today": due_today,
                "bubble_id": str(it.get("bubble_id") or ""),
                "doc_path": str(it.get("doc_path") or ""),
            }
        )
    my_todos.sort(
        key=lambda t: (
            bool(t["done"]),
            0 if t["overdue"] else (1 if t["due_today"] else 2),
            t["start_date"] or "9999-12-31",
            t["title"].lower(),
        )
    )
    my_todos = my_todos[:10]

    # Build Today's Shipped / Completed Wins feed (checked decisions + completed todos + today's chat wins)
    shipped_today: list[dict[str, Any]] = []
    seen_ship: set[str] = set()

    def _add_shipped(text: str, project: str, source: str, bubble_id: str = "", mtime: float = 0.0, kind: str = "shipped") -> None:
        clean = (text or "").strip()
        if not clean or len(clean) < 6:
            return
        sig = clean.lower()[:46]
        if sig in seen_ship:
            return
        seen_ship.add(sig)
        shipped_today.append(
            {
                "text": clean[:200],
                "project": project,
                "source": source,
                "bubble_id": bubble_id,
                "mtime": mtime,
                "kind": kind,
            }
        )

    for d in open_decisions:
        if d.get("done"):
            _add_shipped(d["text"], d.get("project") or "", "Resolved today", d.get("bubble_id") or "", float(d.get("mtime") or 0.0), "decision")
    # Also include decisions checked off today even if they aged off the top active list
    for cid, meta in checked_map.items():
        if isinstance(meta, dict) and meta.get("done") and meta.get("text"):
            _add_shipped(str(meta["text"]), str(meta.get("project") or ""), "Resolved today", str(meta.get("bubble_id") or ""), now_ts, "decision")
    for td in my_todos:
        if td.get("done"):
            _add_shipped(td["title"], td.get("project") or "", "To-do done", td.get("bubble_id") or "", now_ts, "todo")

    day_window_ts = now_ts - 24 * 3600
    for c in merged_chats[:8]:
        cmtime = float(c.get("mtime") or 0.0)
        if cmtime < day_window_ts:
            continue
        cd = c.get("chat_digest") or {}
        lt = cd.get("latest_turn") or {}
        proj = (c.get("cluster") or "").replace("proj-", "")
        bid = str(c.get("id") or "")
        for locked_item in (cd.get("locked") or [])[:2]:
            _add_shipped(str(locked_item), proj, c.get("title") or "Chat win", bid, cmtime, "shipped")
        what = str(lt.get("what_happened") or "").strip()
        if what and len(what) >= 16:
            _add_shipped(what, proj, c.get("title") or "Session update", bid, cmtime, "shipped")

    repo_pulses: list[dict[str, Any]] = []
    handoff_notes: list[dict[str, str]] = []
    for rb in repos:
        rs = rb.get("repo_state") or {}
        dirty = rs.get("dirty") or []
        root_str = str(rs.get("root") or "")
        repo_pulses.append(
            {
                "bubble_id": rb.get("id") or "",
                "brand": rs.get("brand") or rb.get("title") or "",
                "branch": rs.get("branch") or "main",
                "dirty_count": len(dirty),
                "dirty_sample": dirty[:5],
            }
        )
        if root_str:
            hp = Path(root_str) / "docs" / "HANDOFF.md"
            if hp.is_file():
                try:
                    raw_h = hp.read_text(encoding="utf-8", errors="replace")
                    lines = [l.strip() for l in raw_h.splitlines() if l.strip() and not l.strip().startswith("#")]
                    if lines:
                        handoff_notes.append(
                            {
                                "brand": rs.get("brand") or rb.get("title") or "",
                                "snippet": _clean_snippet(" ".join(lines[:3]), 200),
                            }
                        )
                except OSError:
                    pass

    # Build concise AI executive recap of where the founder left off (never churn while agents are actively streaming!)
    # Include both live (<60m) and overnight/recent (1h-24h) threads so the morning review works right after waking up!
    ai_recap: dict[str, Any] | None = None
    active_open_decisions = [d for d in open_decisions if not d.get("done")]
    recap_threads = (unfinished_threads + expired_threads)[:6]
    any_working_thread = any(bool(t.get("is_working")) for t in unfinished_threads)
    if enable_ai and recap_threads:
        fp_parts = [f"{t['bubble_id']}:{int(t.get('turns') or 0)}:{t['title']}" for t in recap_threads[:4]]
        fp_parts.extend(f"d:{d['text'][:40]}" for d in active_open_decisions[:4])
        ctx_lines = ["RECENT & OVERNIGHT THREADS:"]
        for t in recap_threads[:4]:
            ctx_lines.append(f"- [{t['project']}] {t['title']} ({t['age']}): {t['summary']}")
            if t["decision"]:
                ctx_lines.append(f"  OPEN DECISION: {t['decision']}")
        if handoff_notes:
            ctx_lines.append("HANDOFF NOTES:")
            for hn in handoff_notes:
                ctx_lines.append(f"- {hn['brand']}: {hn['snippet']}")
        first_root = str(ub.get("workspace_root") or (workspace_roots[0] if workspace_roots else ""))
        ai_recap = get_cached_overnight_brief(
            "|".join(fp_parts),
            "\n".join(ctx_lines),
            repo_root=first_root,
            on_ready=on_ai_ready,
            trigger_async=trigger_ai_async and not any_working_thread,
        )

    top_thread = recap_threads[0] if recap_threads else None
    fallback_where = (
        f"You were last working on \"{top_thread['title']}\" ({top_thread['age']}). {top_thread['summary']}"
        if top_thread
        else "All workspaces are quiet and synced — click any bubble to jump in."
    )
    open_todos = [t for t in my_todos if not t.get("done")]
    fallback_first = (
        active_open_decisions[0]["text"]
        if active_open_decisions
        else (
            open_todos[0]["title"]
            if open_todos
            else (f"Jump back into \"{top_thread['title']}\" to continue." if top_thread else "Start a new chat or open a doc.")
        )
    )

    # Compute live Progress Meter & 'Are you doing what actually needed to be done?' Focus Check
    # Keep up to 6 unchecked decisions PLUS every decision resolved today so checked items
    # NEVER get sliced out of Done & Shipped Today or the progress meter!
    open_decisions_cap = active_open_decisions[:6]
    done_decisions_list = [d for d in open_decisions if d.get("done")]
    seen_done_ids = {d["id"] for d in done_decisions_list}
    for cid, meta in checked_map.items():
        if isinstance(meta, dict) and meta.get("done") and cid not in seen_done_ids and meta.get("text"):
            seen_done_ids.add(cid)
            done_decisions_list.append(
                {
                    "id": cid,
                    "text": str(meta["text"]),
                    "done": True,
                    "checked_at": str(meta.get("at") or ""),
                    "bubble_id": str(meta.get("bubble_id") or ""),
                    "title": "",
                    "project": str(meta.get("project") or ""),
                    "source": "Resolved today",
                    "mtime": now_ts,
                    "has_visuals": False,
                }
            )
    decisions_cap = open_decisions_cap + done_decisions_list
    done_decisions_n = len(done_decisions_list)
    done_todos_n = sum(1 for t in my_todos if t.get("done"))
    total_actions = len(decisions_cap) + len(my_todos)
    done_actions = done_decisions_n + done_todos_n
    open_actions = max(0, total_actions - done_actions)
    pct = round((done_actions / total_actions) * 100) if total_actions > 0 else (100 if shipped_today else 0)

    # Determine current active focus bubble (prefer selected bubble in UI, else freshest active thread)
    active_bubble = next((b for b in bubbles if active_bubble_id and b.get("id") == active_bubble_id), None)
    active_title = ""
    active_project = ""
    active_bid = ""
    active_text_blob = ""
    if active_bubble:
        active_bid = str(active_bubble.get("id") or "")
        active_title = str(active_bubble.get("full_title") or active_bubble.get("title") or "")
        active_project = (str(active_bubble.get("cluster") or "")).replace("proj-", "")
        active_text_blob = f"{active_title} {active_bubble.get('summary') or ''} {active_project}"
    elif top_thread and (now_ts - float(top_thread.get("mtime") or 0.0)) < 3 * 3600:
        active_bid = str(top_thread.get("bubble_id") or "")
        active_title = str(top_thread.get("title") or "")
        active_project = str(top_thread.get("project") or "")
        active_text_blob = f"{active_title} {top_thread.get('summary') or ''} {active_project}"

    remaining_priorities: list[dict[str, Any]] = []
    for td in open_todos:
        remaining_priorities.append(
            {
                "id": td["id"],
                "text": td["title"],
                "project": td["project"],
                "bubble_id": td["bubble_id"],
                "kind": "todo",
                "urgent": bool(td["overdue"] or td["due_today"]),
            }
        )
    for d in open_decisions_cap:
        remaining_priorities.append(
            {
                "id": d["id"],
                "text": d["text"],
                "project": d["project"],
                "bubble_id": d["bubble_id"],
                "kind": "decision",
                "urgent": False,
            }
        )

    top_needed = remaining_priorities[0] if remaining_priorities else None
    matched_priority = ""
    focus_status = "idle"
    focus_headline = "Pick a priority below to lock in your next move."

    if not remaining_priorities:
        focus_status = "clear"
        focus_headline = (
            f"All tracked priorities are done ({len(shipped_today)} wins logged today)."
            if shipped_today
            else "No open priorities blocking you right now."
        )
    elif active_title:
        active_tokens = _extract_focus_tokens(active_text_blob)
        active_proj_low = active_project.strip().lower()
        for pri in remaining_priorities:
            pri_bid = str(pri.get("bubble_id") or "")
            pri_proj = str(pri.get("project") or "").strip().lower()
            pri_tokens = _extract_focus_tokens(pri.get("text") or "")
            direct_bubble = bool(active_bid and pri_bid and active_bid == pri_bid)
            token_overlap = len(active_tokens & pri_tokens) >= 2
            same_project = bool(active_proj_low and pri_proj and (active_proj_low in pri_proj or pri_proj in active_proj_low))
            if direct_bubble or token_overlap or (same_project and len(active_tokens & pri_tokens) >= 1):
                matched_priority = str(pri.get("text") or "")
                break
        if matched_priority:
            focus_status = "aligned"
            focus_headline = f"On track — working directly on an open priority ({open_actions} left)."
        else:
            focus_status = "drift"
            proj_hint = active_project or active_title[:28]
            focus_headline = f"Check-in — you're in {proj_hint}, while {open_actions} priority item{'s' if open_actions != 1 else ''} still need you."

    return {
        "ok": True,
        "generated_at": now_dt.isoformat(timespec="seconds"),
        "today": today_iso,
        "headline": (ai_recap or {}).get("headline") or "Where You Left Off",
        "where_you_left_off": (ai_recap or {}).get("where_you_left_off") or fallback_where,
        "first_move": (ai_recap or {}).get("first_move") or fallback_first,
        "open_decisions": decisions_cap,
        "my_todos": my_todos,
        "shipped_today": shipped_today[:8],
        "progress": {
            "done_count": done_actions,
            "open_count": open_actions,
            "total_count": total_actions,
            "percent": pct,
            "shipped_count": len(shipped_today),
            "today_iso": today_iso,
            "day_label": now_dt.strftime("%a %b %-d"),
        },
        "focus_check": {
            "status": focus_status,
            "active_title": active_title,
            "active_project": active_project,
            "active_bubble_id": active_bid,
            "matched_priority": matched_priority,
            "headline": focus_headline,
            "top_needed": top_needed,
        },
        "active_ttl_seconds": CHAT_ACTIVE_TTL_SECONDS,
        "ready_thread_count": sum(1 for t in unfinished_threads[:12] if t.get("turn_state") == "ready_for_user"),
        "waiting_thread_count": sum(1 for t in unfinished_threads[:12] if t.get("turn_state") == "waiting_agent"),
        "unfinished_threads": unfinished_threads[:12],
        "expired_threads": expired_threads[:10],
        "repo_pulses": repo_pulses,
        "handoff_notes": handoff_notes,
        "live_previews": ub.get("live_previews") or [],
    }


def build_thread_handoff_prompt(
    session_id: str,
    *,
    custom_note: str = "",
    agy_brain_dir: Path | None = None,
    claude_projects_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a crisp, self-contained handoff prompt so a brand-new fresh chat can
    immediately pick up right where an earlier Antigravity or Claude Code thread left off.
    """
    sessions = discover_recent_chats(
        agy_brain_dir=agy_brain_dir,
        claude_projects_dir=claude_projects_dir,
        limit=16,
    )
    target = next((s for s in sessions if s.session_id == session_id or s.session_id.startswith(session_id)), None)
    if not target:
        return {"ok": False, "error": f"Chat session '{session_id[:12]}' not found."}

    digest, ai_sum = _session_digest_payload(target, enable_ai=True, on_ai_ready=None)
    lt = digest.get("latest_turn") or {}
    artifacts = discover_chat_artifacts(target, max_items=3)
    visuals = discover_chat_visuals(target, max_items=4)
    title = (ai_sum or {}).get("headline") or lt.get("headline") or target.title
    repo_root = target.repo_root or ""
    repo_name = target.repo_name

    lines: list[str] = [
        f"# Fresh Chat Handoff — Continuing: {title}",
        "",
        f"- **Previous thread:** `{target.session_id}` ({target.source}, last active {target.age_label})",
    ]
    if repo_root:
        lines.append(f"- **Workspace / Repo:** `{repo_root}` ({repo_name})")
    if digest.get("state") or lt.get("what_happened"):
        lines.extend(["", "## Where We Left Off", str(lt.get("what_happened") or digest.get("state") or "")])

    locked = digest.get("locked") or digest.get("decisions") or []
    if locked:
        lines.append("")
        lines.append("## Already Locked & Shipped")
        for item in locked[:5]:
            lines.append(f"- {item}")

    open_dec = str(lt.get("decision") or "").strip()
    next_up = digest.get("next_up") or []
    if open_dec or next_up:
        lines.append("")
        lines.append("## Open Decision / Next Step")
        if open_dec:
            lines.append(f"- {open_dec}")
        for item in next_up[:3]:
            if item and item != open_dec:
                lines.append(f"- {item}")

    if artifacts:
        lines.append("")
        lines.append("## Latest Reports / Artifacts (Read First If Needed)")
        for art in artifacts:
            lines.append(f"- `{art.path}` — {art.full_title}")

    if visuals:
        lines.append("")
        lines.append("## Latest Generated Visuals")
        for v in visuals[:3]:
            lines.append(f"- `{v['path']}` ({v['label']})")

    touched_docs = digest.get("touched_docs") or []
    touched_code = digest.get("touched_code") or []
    if touched_docs or touched_code:
        lines.append("")
        lines.append("## Key Files Touched")
        for f in (touched_docs + touched_code)[:10]:
            lines.append(f"- `{f}`")

    # Include any tasks the founder already checked off in SpareMonitor Calendar so fresh chats NEVER re-ask!
    try:
        from mindboard.calendar_engine import CalendarStore

        cal_file = get_state_file(".mindboard-calendar.json", Path(__file__).resolve().parent.parent)
        if repo_root and cal_file.is_file():
            cal_payload = CalendarStore(cal_file).build_payload([repo_root])
            done_items = [it for it in cal_payload.get("items", []) if it.get("done")]
            if done_items:
                lines.append("")
                lines.append("## Already Completed By Founder (SpareMonitor Calendar — Do NOT Re-Ask)")
                for dit in done_items[:12]:
                    lines.append(f"- ✅ {dit['title']}")
    except Exception:
        pass

    recent_ex = target.exchanges[-2:]
    if recent_ex:
        lines.append("")
        lines.append("## Last Exchange Snapshot")
        for ex in recent_ex:
            lines.append(f"- **User:** {ex.ask[:240]}")
            if ex.outcome:
                lines.append(f"  **Assistant:** {ex.outcome[:300]}")

    if custom_note.strip():
        lines.extend(["", "## My Note Right Now", custom_note.strip()])

    lines.extend(
        [
            "",
            "---",
            "Pick up seamlessly from where we left off above in this fresh thread. Confirm in 1–2 short sentences that you have the context and immediately present or execute the next step.",
        ]
    )

    return {
        "ok": True,
        "session_id": target.session_id,
        "agent": target.source,
        "title": title,
        "repo_root": repo_root,
        "repo_name": repo_name,
        "handoff_prompt": "\n".join(lines),
    }


def compute_session_future_sync(
    session_id: str,
    *,
    agy_brain_dir: Path | None = None,
    claude_projects_dir: Path | None = None,
    on_ai_ready: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Synchronously compute/return plain-English title + 3 usable next prompts for a session."""
    sessions = discover_recent_chats(
        agy_brain_dir=agy_brain_dir,
        claude_projects_dir=claude_projects_dir,
        limit=16,
    )
    target = next((s for s in sessions if s.session_id == session_id or s.session_id.startswith(session_id)), None)
    if not target:
        return {"ok": False, "error": f"Chat session '{session_id[:12]}' not found."}
    md_docs, code_files = _relative_touched(target)
    last_ex = target.exchanges[-1] if target.exchanges else None
    is_working = _is_session_working(target)
    completed_pairs = [
        (ex.ask, ex.raw_reply or ex.outcome)
        for ex in target.exchanges
        if len((ex.raw_reply or ex.outcome).strip()) >= 20
    ]
    latest_ask_sync = (last_ex.ask if last_ex and last_ex.ask else "") or (target.user_messages[-1] if target.user_messages else "")
    latest_wip_sync = (last_ex.wip_note if last_ex else "") or ""
    latest_reply_sync = str((last_ex.raw_reply or last_ex.outcome) if last_ex else "").strip()
    eff_turns_sync = len(target.user_messages)
    pending_msg_sync = ""
    try:
        from mindboard.dispatch import get_pending_dispatch_prompt

        pending_msg_sync, eff_t_s = get_pending_dispatch_prompt(
            target.session_id,
            current_turns=eff_turns_sync,
            latest_user_message=latest_ask_sync,
        )
        if pending_msg_sync:
            latest_ask_sync = pending_msg_sync
            eff_turns_sync = eff_t_s
            latest_reply_sync = ""
            latest_wip_sync = ""
            is_working = True
    except Exception:
        pass
    is_client_pending_sync = bool(target.client_reply_pending or pending_msg_sync)
    if is_client_pending_sync:
        latest_wip_sync = ""
        latest_reply_sync = ""
    working_phase_sync = _resolve_working_phase(
        is_working,
        wip_note=latest_wip_sync,
        latest_reply=latest_reply_sync,
        client_reply_pending=is_client_pending_sync,
    )
    if is_working:
        fast_t = get_cached_thread_title(
            target.session_id,
            latest_ask_sync,
            pending_questions=target.pending_questions,
            wip_note=latest_wip_sync,
            last_reply=latest_reply_sync,
            touched=md_docs + code_files,
            repo_name=target.repo_name,
            repo_root=target.repo_root,
            source_turns=eff_turns_sync,
            force_sync=True,
        )
        prev_future = get_cached_thread_future(
            target.session_id,
            completed_pairs[-2:],
            md_docs + code_files,
            all_asks=[ex.ask for ex in target.exchanges if ex.ask] + ([pending_msg_sync] if pending_msg_sync else []),
            raw_title=fast_t.get("title") or target.title,
            decision="",
            live_test_url=_extract_session_test_url(target),
            source_turns=eff_turns_sync,
            source_mtime=target.mtime,
            repo_name=target.repo_name,
            repo_root=target.repo_root,
            trigger_async=False,
        )
        resolved_working_title = (
            str(fast_t.get("title") or "").strip()
            if fast_t.get("ready")
            else (
                str(prev_future.get("plain_title") or "").strip()
                if (
                    prev_future
                    and not prev_future.get("is_stale")
                    and int(prev_future.get("source_turns") or 0) == eff_turns_sync
                    and prev_future.get("ready")
                    and not looks_like_raw_prompt_title(str(prev_future.get("plain_title") or ""), latest_ask_sync)
                )
                else (fast_t.get("title") or target.title)
            )
        )
        return {
            "ok": True,
            "session_id": target.session_id,
            "future": {
                **(prev_future or {}),
                "session_id": target.session_id,
                "plain_title": resolved_working_title,
                "title_ready": bool(fast_t.get("ready")),
                "prompts": [],
                "ready": False,
                "is_stale": True,
                "agent_responding": True,
                "working_phase": working_phase_sync,
                "client_reply_pending": is_client_pending_sync,
                "wip_note": latest_wip_sync,
            },
        }
    turn_stopped, stop_reason = _detect_session_stop(target)
    latest_reply_txt = latest_reply_sync
    if turn_stopped or (last_ex and len(latest_reply_txt) < 15):
        fast_t = get_cached_thread_title(
            target.session_id,
            latest_ask_sync,
            pending_questions=target.pending_questions,
            wip_note=latest_wip_sync,
            last_reply=latest_reply_txt,
            touched=md_docs + code_files,
            repo_name=target.repo_name,
            repo_root=target.repo_root,
            source_turns=len(target.user_messages),
            force_sync=True,
        )
        last_ask_clean = _clean_snippet(last_ex.ask, 180) if last_ex else ""
        retry_prompts = (
            [
                {
                    "label": "Retry last ask",
                    "prompt": f"The previous turn stopped before replying. Please go ahead and handle my last request: {last_ask_clean}" if last_ask_clean else "The previous turn stopped before replying. Please go ahead and pick up my last request.",
                },
                {
                    "label": "Check what blocked",
                    "prompt": "Tell me briefly what blocked the last turn and what you need from me to continue.",
                },
            ]
            if turn_stopped
            else []
        )
        return {
            "ok": True,
            "session_id": target.session_id,
            "future": {
                "session_id": target.session_id,
                "plain_title": str(fast_t.get("title") or "").strip() or target.title,
                "title_ready": bool(fast_t.get("ready")),
                "plain_where": stop_reason or "Waiting for the agent to reply before building Next Prompt Picks.",
                "is_done": False,
                "prompts": retry_prompts,
                "ready": bool(turn_stopped),
                "is_stale": not bool(turn_stopped),
                "turn_stopped": bool(turn_stopped),
                "source_turns": len(target.user_messages),
                "source_mtime": round(float(target.mtime or 0.0), 2),
                "provider": "recovery" if turn_stopped else "pending",
            },
            "latest_turn": {
                "headline": "",
                "what_happened": "",
                "bullets": [],
                "decision": stop_reason or "",
                "ask": last_ex.ask if last_ex else "",
                "mtime": target.mtime,
                "ready": False,
                "synthesizing": False,
                "test_url": _resolve_session_test_url(target),
            },
            "needs_user_input": bool(target.pending_questions),
            "pending_questions": list(target.pending_questions or []),
            "pending_question_step": int(getattr(target, "pending_question_step", -1)),
        }
    future_pairs = completed_pairs[-2:] if completed_pairs else [
        (ex.ask, ex.raw_reply or ex.outcome) for ex in target.exchanges[-2:]
    ]
    latest_test_url = _resolve_session_test_url(target)
    cached_sync_title = get_cached_thread_title(
        target.session_id,
        latest_ask_sync,
        pending_questions=target.pending_questions,
        wip_note=latest_wip_sync,
        last_reply=latest_reply_sync,
        touched=md_docs + code_files,
        repo_name=target.repo_name,
        repo_root=target.repo_root,
        source_turns=eff_turns_sync,
        trigger_async=False,
    )
    sync_raw_title = (
        str(cached_sync_title.get("title") or "").strip()
        if cached_sync_title.get("ready")
        else (str(cached_sync_title.get("title") or "").strip() or target.title)
    )
    if completed_pairs:
        turn_brief, res = synthesize_active_turn_fused(
            target.session_id,
            future_pairs,
            md_docs + code_files,
            all_asks=[ex.ask for ex in target.exchanges if ex.ask],
            raw_title=sync_raw_title,
            live_test_url=latest_test_url,
            source_turns=eff_turns_sync,
            source_mtime=target.mtime,
            repo_name=target.repo_name,
            repo_root=target.repo_root,
            force_sync=True,
            on_ready=on_ai_ready,
        )
        tb_ready = bool(turn_brief and turn_brief.get("ready", True) and not turn_brief.get("is_stale"))
        latest_turn_out = {
            "headline": (turn_brief or {}).get("headline", "") if tb_ready else "",
            "what_happened": (turn_brief or {}).get("what_happened", "") if tb_ready else "",
            "bullets": (turn_brief or {}).get("bullets", []) if tb_ready else [],
            "decision": (turn_brief or {}).get("decision", "") if tb_ready else "",
            "ask": last_ex.ask if last_ex else "",
            "mtime": target.mtime,
            "ready": tb_ready,
            "synthesizing": False,
            "test_url": latest_test_url,
        }
    else:
        turn_brief = get_cached_turn_brief(
            target.session_id,
            future_pairs,
            repo_root=target.repo_root,
            force_sync=True,
            on_ready=on_ai_ready,
        )
        tb_ready = bool(turn_brief and turn_brief.get("ready", True) and not turn_brief.get("is_stale"))
        latest_turn_out = {
            "headline": (turn_brief or {}).get("headline", "") if tb_ready else "",
            "what_happened": (turn_brief or {}).get("what_happened", "") if tb_ready else "",
            "bullets": (turn_brief or {}).get("bullets", []) if tb_ready else [],
            "decision": (turn_brief or {}).get("decision", "") if tb_ready else "",
            "ask": last_ex.ask if last_ex else "",
            "mtime": target.mtime,
            "ready": tb_ready,
            "synthesizing": False,
            "test_url": latest_test_url,
        }
        res = get_cached_thread_future(
            target.session_id,
            future_pairs,
            md_docs + code_files,
            all_asks=[ex.ask for ex in target.exchanges if ex.ask],
            raw_title=latest_turn_out["headline"] or sync_raw_title,
            decision=latest_turn_out["decision"],
            live_test_url=latest_test_url,
            source_turns=eff_turns_sync,
            source_mtime=target.mtime,
            repo_name=target.repo_name,
            repo_root=target.repo_root,
            force_sync=True,
        )
    return {
        "ok": True,
        "session_id": target.session_id,
        "future": res,
        "latest_turn": latest_turn_out,
        "needs_user_input": bool(target.pending_questions),
        "pending_questions": list(target.pending_questions or []),
        "pending_question_step": int(getattr(target, "pending_question_step", -1)),
    }


def enhance_session_prompt_for_founder(
    draft: str,
    *,
    session_id: str = "",
    bubble_title: str = "",
    repo_root: str = "",
    viewing_context: str = "",
    agy_brain_dir: Path | None = None,
    claude_projects_dir: Path | None = None,
) -> dict[str, Any]:
    """Sharpen a rough founder note into a clear, natural agent prompt using thread + repo context."""
    recent_pairs: list[tuple[str, str]] = []
    touched: list[str] = []
    repo_name = Path(repo_root).name if repo_root else ""
    if session_id:
        sessions = discover_recent_chats(
            agy_brain_dir=agy_brain_dir,
            claude_projects_dir=claude_projects_dir,
            limit=16,
        )
        target = next((s for s in sessions if s.session_id == session_id or s.session_id.startswith(session_id)), None)
        if target:
            md_docs, code_files = _relative_touched(target)
            touched = md_docs + code_files
            repo_root = repo_root or target.repo_root
            repo_name = target.repo_name or repo_name
            bubble_title = bubble_title or target.title
            recent_pairs = [(ex.ask, ex.raw_reply or ex.outcome) for ex in target.exchanges[-2:]]
    return enhance_founder_prompt(
        draft,
        repo_name=repo_name,
        repo_root=repo_root,
        bubble_title=bubble_title,
        recent_exchanges=recent_pairs,
        touched=touched,
        viewing_context=viewing_context,
    )
