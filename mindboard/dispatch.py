"""Universal Cross-Editor Chat Reply Dispatcher for Mindboard.

Routes founder replies typed inside Mindboard directly to the real AI coding
editor / agent session that owns the bubble:

- Claude Code (`claude`): Native headless continuation via
  `claude --resume <session_id> -p "<message>"` running in the session's
  `repo_root` on a background thread. Results stream naturally into the real
  session transcript and auto-pop back onto Mindboard.
- Codex CLI (`codex`): Extensible headless CLI adapter when `codex` is on PATH.
- Antigravity (`antigravity`) + macOS GUI AI editors (`cursor`, `windsurf`,
  `vscode`, `claude_desktop`): Safe macOS AppleScript + Accessibility bridge
  that copies the reply cleanly via `pbcopy`, activates the target editor,
  verifies/selects the matching chat title in the sidebar before pasting and
  submitting (`⌘V` + Return), and gracefully falls back to clipboard+focus
  (never blindly hitting Return in the wrong chat tab!).
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class EditorAdapter:
    id: str
    display_name: str
    kind: str  # "cli_resume" | "macos_gui"
    app_name: str = ""
    cli_bin: str = ""
    process_names: tuple[str, ...] = ()


EDITOR_ADAPTERS: dict[str, EditorAdapter] = {
    "claude": EditorAdapter(
        id="claude",
        display_name="Claude Code",
        kind="cli_resume",
        cli_bin="claude",
        app_name="Claude",
        process_names=("Claude",),
    ),
    "antigravity": EditorAdapter(
        id="antigravity",
        display_name="Antigravity",
        kind="macos_gui",
        app_name="Antigravity",
        process_names=("Antigravity", "Electron"),
    ),
    "cursor": EditorAdapter(
        id="cursor",
        display_name="Cursor",
        kind="macos_gui",
        app_name="Cursor",
        process_names=("Cursor",),
    ),
    "devin": EditorAdapter(
        id="devin",
        display_name="Devin",
        kind="macos_gui",
        app_name="Devin",
        process_names=("Devin", "Devin Desktop", "Windsurf"),
    ),
    "windsurf": EditorAdapter(
        id="windsurf",
        display_name="Devin (Windsurf)",
        kind="macos_gui",
        app_name="Windsurf",
        process_names=("Windsurf", "Devin", "Devin Desktop"),
    ),
    "vscode": EditorAdapter(
        id="vscode",
        display_name="VS Code",
        kind="macos_gui",
        app_name="Visual Studio Code",
        process_names=("Code", "Visual Studio Code"),
    ),
    "codex": EditorAdapter(
        id="codex",
        display_name="Codex CLI",
        kind="cli_resume",
        cli_bin="codex",
    ),
}


@dataclass
class DispatchJob:
    job_id: str
    agent: str
    session_id: str
    chat_title: str
    status: str  # "running" | "done" | "error"
    mode: str
    started_at: float
    finished_at: float = 0.0
    detail: str = ""
    error: str = ""


_jobs_lock = threading.Lock()
_recent_jobs: list[DispatchJob] = []
_pending_prompts: dict[str, dict[str, Any]] = {}
MAX_JOBS = 20


def record_pending_dispatch_prompt(
    session_id: str,
    message: str,
    *,
    baseline_turns: int = 0,
) -> None:
    """Remember the newest prompt dispatched from SpareMonitor until the transcript flushes it."""
    sid = (session_id or "").strip()
    msg = (message or "").strip()
    if not sid or not msg:
        return
    with _jobs_lock:
        _pending_prompts[sid] = {
            "message": msg[:1200],
            "sent_at": time.time(),
            "baseline_turns": max(0, int(baseline_turns or 0)),
        }
        if len(_pending_prompts) > 64:
            cutoff = time.time() - 180.0
            for k in list(_pending_prompts.keys()):
                if float(_pending_prompts[k].get("sent_at") or 0.0) < cutoff:
                    _pending_prompts.pop(k, None)


def get_pending_dispatch_prompt(
    session_id: str,
    *,
    current_turns: int = 0,
    latest_user_message: str = "",
    max_age_seconds: float = 120.0,
) -> tuple[str, int]:
    """Return (pending_message, effective_turn_num) if a freshly dispatched prompt has not yet landed in transcript.jsonl."""
    sid = (session_id or "").strip()
    if not sid:
        return "", max(0, int(current_turns or 0))
    now = time.time()
    with _jobs_lock:
        rec = _pending_prompts.get(sid)
        if not rec:
            return "", max(0, int(current_turns or 0))
        sent_at = float(rec.get("sent_at") or 0.0)
        if (now - sent_at) > max_age_seconds:
            _pending_prompts.pop(sid, None)
            return "", max(0, int(current_turns or 0))
        base_t = int(rec.get("baseline_turns") or 0)
        msg = str(rec.get("message") or "").strip()
        cur_t = max(0, int(current_turns or 0))
        if base_t > 0 and cur_t > base_t:
            _pending_prompts.pop(sid, None)
            return "", cur_t
        norm_msg = re.sub(r"\s+", " ", msg.lower()).strip()[:80]
        norm_latest = re.sub(r"\s+", " ", (latest_user_message or "").lower()).strip()[:80]
        if norm_msg and norm_latest and (norm_msg == norm_latest or norm_latest.startswith(norm_msg[:48])):
            _pending_prompts.pop(sid, None)
            return "", cur_t
        if base_t == 0 and (now - sent_at) > 25.0:
            _pending_prompts.pop(sid, None)
            return "", cur_t
        eff_turns = max(cur_t + 1, base_t + 1)
        return msg, eff_turns


def list_dispatch_jobs() -> list[dict[str, Any]]:
    with _jobs_lock:
        return [asdict(j) for j in _recent_jobs[-10:]]


def get_running_dispatch_started_map(max_age_seconds: float = 900.0) -> dict[str, float]:
    """Return {session_id: started_at} for currently running Mindboard-dispatched jobs."""
    now = time.time()
    out: dict[str, float] = {}
    with _jobs_lock:
        for j in _recent_jobs:
            if j.status == "running" and j.session_id and (now - j.started_at) <= max_age_seconds:
                prev = out.get(j.session_id, 0.0)
                if j.started_at > prev:
                    out[j.session_id] = float(j.started_at)
    return out


def get_running_dispatch_session_ids(max_age_seconds: float = 900.0) -> set[str]:
    """Return session_ids that currently have a live Mindboard-dispatched job running."""
    return set(get_running_dispatch_started_map(max_age_seconds=max_age_seconds).keys())


def list_available_editors() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ad in EDITOR_ADAPTERS.values():
        installed = False
        if ad.kind == "cli_resume" and ad.cli_bin:
            installed = bool(shutil.which(ad.cli_bin))
        elif ad.app_name:
            installed = Path(f"/Applications/{ad.app_name}.app").exists()
        out.append(
            {
                "id": ad.id,
                "display_name": ad.display_name,
                "kind": ad.kind,
                "installed": installed,
            }
        )
    return out


def _record_job(job: DispatchJob) -> None:
    with _jobs_lock:
        _recent_jobs.append(job)
        if len(_recent_jobs) > MAX_JOBS:
            del _recent_jobs[:-MAX_JOBS]


_REPLY_UPLOADS_DIR = Path.home() / ".mindboard" / "reply_uploads"
_ALLOWED_IMAGE_EXTS: set[str] = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".heic",
    ".heif",
    ".bmp",
    ".tif",
    ".tiff",
    ".svg",
    ".avif",
}
_EXT_BY_MIME: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/svg+xml": ".svg",
    "image/avif": ".avif",
}
_CONVERT_TO_PNG_EXTS: set[str] = {".heic", ".heif", ".tif", ".tiff", ".bmp"}


def _prune_old_reply_uploads(max_age_seconds: float = 172_800.0) -> None:
    """Best-effort cleanup of staged reply uploads older than 48 hours."""
    try:
        if not _REPLY_UPLOADS_DIR.is_dir():
            return
        cutoff = time.time() - max_age_seconds
        for p in _REPLY_UPLOADS_DIR.iterdir():
            try:
                if p.is_file() and p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _sanitize_upload_stem(raw_name: str) -> str:
    stem = Path(raw_name or "image").stem
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).strip("._-")
    return (cleaned[:36] or "image")


def _sniff_image_ext(data: bytes, fallback_ext: str = ".png") -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"BM"):
        return ".bmp"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return ".tiff"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"hevc", b"mif1", b"msf1"):
        return ".heic"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return ".avif"
    head = data[:256].lstrip().lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:1024].lower()):
        return ".svg"
    return fallback_ext if fallback_ext in _ALLOWED_IMAGE_EXTS else ".png"


def _maybe_convert_staged_to_png(src_path: Path) -> Path:
    """Convert macOS HEIC/TIFF/BMP uploads to PNG via sips so WebKit thumbnails & pasteboard stay universal."""
    if src_path.suffix.lower() not in _CONVERT_TO_PNG_EXTS:
        return src_path
    sips_bin = shutil.which("sips") or "/usr/bin/sips"
    if not Path(sips_bin).is_file():
        return src_path
    png_path = src_path.with_suffix(".png")
    try:
        proc = subprocess.run(
            [sips_bin, "-s", "format", "png", str(src_path), "--out", str(png_path)],
            capture_output=True,
            timeout=6.0,
            check=False,
        )
        if proc.returncode == 0 and png_path.is_file() and png_path.stat().st_size > 0:
            try:
                src_path.unlink(missing_ok=True)
            except OSError:
                pass
            return png_path
    except Exception:
        pass
    return src_path


def _is_safe_public_image_url(raw_url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(raw_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname.strip().lower()
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
            return False
        for info in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80)):
            ip_obj = ipaddress.ip_address(info[4][0])
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
            ):
                return False
        return True
    except Exception:
        return False


class _SafePublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every HTTP 30x redirect Location against `_is_safe_public_image_url` to block redirect SSRF."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_safe_public_image_url(resolved):
            raise urllib.error.URLError(f"Blocked unsafe redirect target: {resolved}")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _build_staged_image_record(dest: Path, display_name: str = "") -> dict[str, Any]:
    mime = mimetypes.guess_type(str(dest))[0] or "image/png"
    size = dest.stat().st_size if dest.is_file() else 0
    return {
        "id": dest.stem,
        "name": (display_name or dest.name)[:80],
        "filename": dest.name,
        "path": str(dest),
        "preview_url": f"/api/reply-attachments/file/{urllib.parse.quote(dest.name)}",
        "mime_type": mime,
        "size": size,
    }


def resolve_staged_reply_image(filename: str) -> tuple[Path, str] | None:
    """Strictly path-jailed lookup for serving a staged composer thumbnail."""
    clean = Path(filename or "").name.strip()
    if not clean or clean in (".", ".."):
        return None
    try:
        root = _REPLY_UPLOADS_DIR.resolve()
        target = (root / clean).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return None
        if target.suffix.lower() not in _ALLOWED_IMAGE_EXTS:
            return None
        mime = mimetypes.guess_type(str(target))[0] or "image/png"
        return (target, mime)
    except OSError:
        return None


def stage_reply_images(
    items: list[dict[str, Any]],
    *,
    max_images: int = 8,
    allow_arbitrary_local_paths: bool = False,
) -> list[dict[str, Any]]:
    """Stage dropped, pasted, or picked images into ~/.mindboard/reply_uploads/ ready for instant AX paste."""
    if not isinstance(items, list) or not items:
        return []
    _REPLY_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    uploads_root = _REPLY_UPLOADS_DIR.resolve()
    _prune_old_reply_uploads()

    staged: list[dict[str, Any]] = []
    for item in items[:max_images]:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name") or "").strip()
        raw_path = str(item.get("path") or "").strip()
        data_url = str(item.get("data_url") or "").strip()
        raw_b64 = str(item.get("data_b64") or "").strip()
        raw_mime = str(item.get("mime_type") or "").strip().lower()
        raw_url = str(item.get("url") or "").strip()

        # 1. Existing staged path (or native macOS file-picker path when allow_arbitrary_local_paths=True)
        if raw_path:
            try:
                cand = Path(raw_path).expanduser().resolve()
                if cand.is_file() and cand.suffix.lower() in _ALLOWED_IMAGE_EXTS:
                    if cand.is_relative_to(uploads_root):
                        staged.append(_build_staged_image_record(cand, raw_name or cand.name))
                        continue
                    if allow_arbitrary_local_paths and cand.stat().st_size <= 35_000_000:
                        raw_bytes = cand.read_bytes()
                        h8 = hashlib.sha256(raw_bytes[:65536] + str(len(raw_bytes)).encode()).hexdigest()[:8]
                        stem = _sanitize_upload_stem(raw_name or cand.name)
                        ext = _sniff_image_ext(raw_bytes, cand.suffix.lower())
                        dest = uploads_root / f"{int(time.time() * 1000)}_{h8}_{stem}{ext}"
                        dest.write_bytes(raw_bytes)
                        dest = _maybe_convert_staged_to_png(dest)
                        staged.append(_build_staged_image_record(dest, raw_name or cand.name))
                        continue
            except OSError:
                pass

        # 2. Base64 data URL or raw base64 bytes from HTML5 File / Clipboard / Canvas drop
        if data_url.startswith("data:"):
            header, _, b64_part = data_url.partition(",")
            raw_b64 = b64_part.strip()
            m_mime = re.match(r"^data:([^;,]+)", header.strip(), re.I)
            if m_mime:
                raw_mime = m_mime.group(1).strip().lower()

        if raw_b64:
            if raw_mime and not raw_mime.startswith("image/"):
                continue
            try:
                img_bytes = base64.b64decode(raw_b64, validate=False)
            except Exception:
                continue
            if not img_bytes or len(img_bytes) > 30_000_000:
                continue
            name_ext = Path(raw_name).suffix.lower() if raw_name else ""
            fallback_ext = _EXT_BY_MIME.get(raw_mime) or (name_ext if name_ext in _ALLOWED_IMAGE_EXTS else ".png")
            ext = _sniff_image_ext(img_bytes, fallback_ext)
            if ext not in _ALLOWED_IMAGE_EXTS:
                continue
            h8 = hashlib.sha256(img_bytes[:65536] + str(len(img_bytes)).encode()).hexdigest()[:8]
            stem = _sanitize_upload_stem(raw_name or f"drop{ext}")
            dest = uploads_root / f"{int(time.time() * 1000)}_{h8}_{stem}{ext}"
            try:
                dest.write_bytes(img_bytes)
                dest = _maybe_convert_staged_to_png(dest)
                staged.append(_build_staged_image_record(dest, raw_name or dest.name))
            except OSError:
                pass
            continue

        # 3. External public image URL dragged from a browser tab
        if raw_url and _is_safe_public_image_url(raw_url):
            try:
                req = urllib.request.Request(
                    raw_url,
                    headers={"User-Agent": "SpareMonitor/1.0", "Accept": "image/*,*/*;q=0.8"},
                )
                safe_opener = urllib.request.build_opener(_SafePublicRedirectHandler())
                with safe_opener.open(req, timeout=5.0) as resp:
                    ctype = str(resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    img_bytes = resp.read(16_000_001)
                if not img_bytes or len(img_bytes) > 16_000_000:
                    continue
                url_path_name = Path(urllib.parse.urlparse(raw_url).path).name or "image.png"
                url_ext = Path(url_path_name).suffix.lower()
                if not ctype.startswith("image/") and url_ext not in _ALLOWED_IMAGE_EXTS:
                    continue
                fallback_ext = _EXT_BY_MIME.get(ctype) or (url_ext if url_ext in _ALLOWED_IMAGE_EXTS else ".png")
                ext = _sniff_image_ext(img_bytes, fallback_ext)
                h8 = hashlib.sha256(img_bytes[:65536] + str(len(img_bytes)).encode()).hexdigest()[:8]
                stem = _sanitize_upload_stem(raw_name or url_path_name)
                dest = uploads_root / f"{int(time.time() * 1000)}_{h8}_{stem}{ext}"
                dest.write_bytes(img_bytes)
                dest = _maybe_convert_staged_to_png(dest)
                staged.append(_build_staged_image_record(dest, raw_name or url_path_name))
            except Exception:
                continue

    return staged


def pick_reply_images_macos() -> dict[str, Any]:
    """Open a native macOS image file picker so SpareMonitor's composer Attach button works live with zero app restart."""
    script = r'''
try
    set chosenFiles to choose file of type {"public.image"} with prompt "Attach image(s) to reply" with multiple selections allowed
    set outLines to {}
    repeat with f in chosenFiles
        set end of outLines to POSIX path of f
    end repeat
    set AppleScript's text item delimiters to linefeed
    return outLines as text
on error errMsg number errNum
    if errNum is -128 then
        return "__CANCELLED__"
    end if
    return "__ERR__:" & errMsg
end try
'''
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
        )
        out = (proc.stdout or "").strip()
        if not out or out == "__CANCELLED__":
            return {"ok": True, "cancelled": True, "images": []}
        if out.startswith("__ERR__:"):
            return {"ok": False, "error": out[8:].strip() or "Could not open image picker."}
        raw_items = [
            {"path": ln.strip(), "name": Path(ln.strip()).name}
            for ln in out.splitlines()
            if ln.strip()
        ]
        staged = stage_reply_images(raw_items, allow_arbitrary_local_paths=True)
        return {"ok": True, "cancelled": False, "images": staged}
    except subprocess.TimeoutExpired:
        return {"ok": True, "cancelled": True, "images": []}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:180]}


def _copy_image_file_to_clipboard(image_path: str) -> bool:
    """Copy a single local image file onto macOS NSPasteboard as PNG/TIFF for manual ⌘V fallback."""
    p = Path(image_path or "")
    if not p.is_file():
        return False
    applescript = r'''
on run argv
    set imgPath to item 1 of argv
    set the clipboard to (read (POSIX file imgPath) as «class PNGf»)
end run
'''
    try:
        proc = subprocess.run(
            ["osascript", "-", str(p)],
            input=applescript,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _copy_to_clipboard(text: str) -> bool:
    try:
        proc = subprocess.run(
            ["pbcopy"],
            input=text.encode("utf-8"),
            check=False,
            timeout=2.0,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _dispatch_claude_resume(
    *,
    session_id: str,
    message: str,
    repo_root: str,
    chat_title: str,
    image_paths: list[str] | None = None,
    on_complete: Any = None,
) -> dict[str, Any]:
    claude_bin = shutil.which("claude")
    if not claude_bin:
        return {
            "ok": False,
            "error": "Claude Code CLI (`claude`) was not found on PATH.",
        }

    clean_imgs = [str(Path(p).resolve()) for p in (image_paths or []) if p and Path(p).is_file()]
    full_prompt = message
    if clean_imgs:
        img_lines = "\n".join(f"- {p}" for p in clean_imgs)
        header = f"Attached image(s) (read directly with your Read tool):\n{img_lines}"
        full_prompt = f"{header}\n\n{message}" if message else f"{header}\n\nInspect the attached image(s)."

    cwd = repo_root if (repo_root and Path(repo_root).is_dir()) else str(Path.home())
    job_id = f"disp-{uuid.uuid4().hex[:8]}"
    job = DispatchJob(
        job_id=job_id,
        agent="claude",
        session_id=session_id,
        chat_title=chat_title or "Claude Code",
        status="running",
        mode="claude_resume",
        started_at=time.time(),
        detail=f"Running in {Path(cwd).name} via `claude --resume`…",
    )
    _record_job(job)

    cmd = [claude_bin]
    if session_id:
        cmd.extend(["--resume", session_id])
    cmd.extend(["-p", full_prompt])

    def worker() -> None:
        try:
            env = dict(os.environ)
            proc = subprocess.run(
                cmd,
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=240,
            )
            with _jobs_lock:
                job.finished_at = time.time()
                if proc.returncode == 0:
                    job.status = "done"
                    snippet = (proc.stdout or "").strip()
                    job.detail = snippet[:280] if snippet else "Claude Code finished your turn."
                else:
                    job.status = "error"
                    err_txt = (proc.stderr or proc.stdout or f"Exit code {proc.returncode}").strip()
                    job.error = err_txt[:260]
        except subprocess.TimeoutExpired:
            with _jobs_lock:
                job.finished_at = time.time()
                job.status = "error"
                job.error = "Claude Code took over 4 minutes; check your terminal session."
        except Exception as exc:
            with _jobs_lock:
                job.finished_at = time.time()
                job.status = "error"
                job.error = str(exc)[:260]
        finally:
            if callable(on_complete):
                try:
                    on_complete(job)
                except Exception:
                    pass

    t = threading.Thread(target=worker, daemon=True, name=f"mindboard-claude-{job_id}")
    t.start()
    return {
        "ok": True,
        "mode": "claude_resume",
        "agent": "claude",
        "display_name": "Claude Code",
        "job_id": job_id,
        "reply": f"Sent directly to Claude Code ({chat_title or session_id[:8]}). Running now — SpareMonitor will pop the result as soon as it lands.",
    }


def _dispatch_codex_resume(
    *,
    session_id: str,
    message: str,
    repo_root: str,
    chat_title: str,
    image_paths: list[str] | None = None,
    on_complete: Any = None,
) -> dict[str, Any]:
    codex_bin = shutil.which("codex")
    if not codex_bin:
        return {
            "ok": False,
            "error": "Codex CLI (`codex`) was not found on PATH.",
        }

    clean_imgs = [str(Path(p).resolve()) for p in (image_paths or []) if p and Path(p).is_file()]
    full_prompt = message
    if clean_imgs:
        img_lines = "\n".join(f"- {p}" for p in clean_imgs)
        header = f"Attached image(s):\n{img_lines}"
        full_prompt = f"{header}\n\n{message}" if message else f"{header}\n\nInspect the attached image(s)."

    cwd = repo_root if (repo_root and Path(repo_root).is_dir()) else str(Path.home())
    job_id = f"disp-{uuid.uuid4().hex[:8]}"
    job = DispatchJob(
        job_id=job_id,
        agent="codex",
        session_id=session_id,
        chat_title=chat_title or "Codex",
        status="running",
        mode="codex_resume",
        started_at=time.time(),
        detail=f"Running in {Path(cwd).name} via `codex exec`…",
    )
    _record_job(job)

    cmd = [codex_bin, "exec"]
    if not session_id:
        for ip in clean_imgs:
            cmd.extend(["-i", ip])
    if session_id:
        cmd.extend(["resume", session_id, full_prompt])
    else:
        cmd.append(full_prompt)

    def worker() -> None:
        try:
            env = dict(os.environ)
            proc = subprocess.run(
                cmd,
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=240,
            )
            with _jobs_lock:
                job.finished_at = time.time()
                if proc.returncode == 0:
                    job.status = "done"
                    snippet = (proc.stdout or "").strip()
                    job.detail = snippet[:280] if snippet else "Codex finished your turn."
                else:
                    job.status = "error"
                    err_txt = (proc.stderr or proc.stdout or f"Exit code {proc.returncode}").strip()
                    job.error = err_txt[:260]
        except subprocess.TimeoutExpired:
            with _jobs_lock:
                job.finished_at = time.time()
                job.status = "error"
                job.error = "Codex took over 4 minutes; check your terminal session."
        except Exception as exc:
            with _jobs_lock:
                job.finished_at = time.time()
                job.status = "error"
                job.error = str(exc)[:260]
        finally:
            if callable(on_complete):
                try:
                    on_complete(job)
                except Exception:
                    pass

    t = threading.Thread(target=worker, daemon=True, name=f"mindboard-codex-{job_id}")
    t.start()
    return {
        "ok": True,
        "mode": "codex_resume",
        "agent": "codex",
        "display_name": "Codex",
        "job_id": job_id,
        "reply": f"Sent directly to Codex ({chat_title or (session_id[:8] if session_id else 'new')}). Running now — SpareMonitor will pop the result as soon as it lands.",
    }


def _resolve_devin_bin() -> str | None:
    found = shutil.which("devin")
    if found:
        return found
    for cand in (
        Path("/Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin"),
        Path.home() / "Applications/Devin.app/Contents/Resources/app/extensions/windsurf/devin/bin/devin",
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _dispatch_devin_resume(
    *,
    session_id: str,
    message: str,
    repo_root: str,
    chat_title: str,
    image_paths: list[str] | None = None,
    on_complete: Any = None,
) -> dict[str, Any]:
    devin_bin = _resolve_devin_bin()
    if not devin_bin:
        return {"ok": False, "error": "Devin CLI (`devin`) was not found."}

    clean_imgs = [str(Path(p).resolve()) for p in (image_paths or []) if p and Path(p).is_file()]
    full_prompt = message
    if clean_imgs:
        img_lines = "\n".join(f"- {p}" for p in clean_imgs)
        header = f"Attached image(s):\n{img_lines}"
        full_prompt = f"{header}\n\n{message}" if message else f"{header}\n\nInspect the attached image(s)."

    cwd = repo_root if (repo_root and Path(repo_root).is_dir()) else str(Path.home())
    job_id = f"disp-{uuid.uuid4().hex[:8]}"
    job = DispatchJob(
        job_id=job_id,
        agent="devin",
        session_id=session_id,
        chat_title=chat_title or "Devin",
        status="running",
        mode="devin_resume",
        started_at=time.time(),
        detail=f"Running in {Path(cwd).name} via `devin -r`…",
    )
    _record_job(job)

    cmd = [devin_bin]
    if session_id:
        cmd.extend(["-r", session_id])
    cmd.extend(["-p", full_prompt])

    def worker() -> None:
        try:
            proc = subprocess.run(
                cmd,
                cwd=cwd,
                env=dict(os.environ),
                capture_output=True,
                text=True,
                timeout=240,
            )
            with _jobs_lock:
                job.finished_at = time.time()
                if proc.returncode == 0:
                    job.status = "done"
                    snippet = (proc.stdout or "").strip()
                    job.detail = snippet[:280] if snippet else "Devin finished your turn."
                else:
                    job.status = "error"
                    err_txt = (proc.stderr or proc.stdout or f"Exit code {proc.returncode}").strip()
                    job.error = err_txt[:260]
        except Exception as exc:
            with _jobs_lock:
                job.finished_at = time.time()
                job.status = "error"
                job.error = str(exc)[:260]
        finally:
            if callable(on_complete):
                try:
                    on_complete(job)
                except Exception:
                    pass

    t = threading.Thread(target=worker, daemon=True, name=f"mindboard-devin-{job_id}")
    t.start()
    return {
        "ok": True,
        "mode": "devin_resume",
        "agent": "devin",
        "display_name": "Devin",
        "job_id": job_id,
        "reply": f"Sent directly to Devin ({chat_title or (session_id[:8] if session_id else 'new')}). Running now — SpareMonitor will pop the result as soon as it lands.",
    }


def _extract_match_tokens(chat_title: str, raw_title: str) -> list[str]:
    """Build concise, high-signal lowercase tokens to locate the exact chat row in an editor sidebar."""
    tokens: list[str] = []
    stop = {"the", "and", "for", "with", "that", "this", "from", "your", "into", "chat", "active", "live", "locked", "pass"}
    for src in (raw_title, chat_title):
        if not src:
            continue
        for w in "".join(ch if ch.isalnum() or ch == " " else " " for ch in src.lower()).split():
            if len(w) >= 4 and w not in stop and w not in tokens:
                tokens.append(w)
    return tokens[:4]


_AGY_SUMMARIES_DB = Path.home() / ".gemini" / "antigravity" / "conversation_summaries.db"
_AX_BIN_CACHE_DIR = Path.home() / ".cache" / "mindboard"
_ax_compile_lock = threading.Lock()


def _lookup_antigravity_conversation_meta(session_id: str) -> tuple[str, str]:
    """Return (exact_sidebar_title, project_id) from Antigravity's local SQLite index (<1ms, read-only)."""
    sid = (session_id or "").strip()
    if not sid or not _AGY_SUMMARIES_DB.is_file():
        return ("", "")
    try:
        uri = f"file:{_AGY_SUMMARIES_DB}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        try:
            row = conn.execute(
                "SELECT title, project_id FROM conversation_summaries WHERE conversation_id = ? OR conversation_id LIKE ? LIMIT 1",
                (sid, f"{sid}%"),
            ).fetchone()
            if row:
                return (str(row[0] or "").strip(), str(row[1] or "").strip())
        finally:
            conn.close()
    except Exception:
        pass
    return ("", "")


_SWIFT_AX_DISPATCH_SRC = r'''
import Cocoa
import ApplicationServices

func attr(_ el: AXUIElement, _ k: String) -> Any? {
    var v: CFTypeRef?
    return AXUIElementCopyAttributeValue(el, k as CFString, &v) == .success ? v : nil
}
func attrStr(_ el: AXUIElement, _ k: String) -> String {
    if let s = attr(el, k) as? String { return s }
    if let u = attr(el, k) as? URL { return u.absoluteString }
    if let u = attr(el, k) as? NSURL { return u.absoluteString ?? "" }
    return ""
}
func attrBool(_ el: AXUIElement, _ k: String) -> Bool {
    if let b = attr(el, k) as? Bool { return b }
    if let n = attr(el, k) as? NSNumber { return n.boolValue }
    return false
}
func elemRect(_ el: AXUIElement) -> CGRect? {
    var pos = CGPoint.zero
    var sz = CGSize.zero
    guard let pv = attr(el, kAXPositionAttribute as String),
          let sv = attr(el, kAXSizeAttribute as String) else { return nil }
    AXValueGetValue(pv as! AXValue, .cgPoint, &pos)
    AXValueGetValue(sv as! AXValue, .cgSize, &sz)
    if sz.width < 1 || sz.height < 1 { return nil }
    return CGRect(origin: pos, size: sz)
}
func elemCenter(_ el: AXUIElement) -> CGPoint? {
    guard let r = elemRect(el), r.width >= 4, r.height >= 4 else { return nil }
    return CGPoint(x: r.midX, y: r.midY)
}
func composerText(_ el: AXUIElement) -> String {
    let direct = attrStr(el, kAXValueAttribute as String)
    if !direct.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
        return direct
    }
    var parts: [String] = []
    func collect(_ node: AXUIElement, _ d: Int) {
        if d > 5 { return }
        let r = attrStr(node, kAXRoleAttribute as String)
        if r == "AXStaticText" {
            let v = attrStr(node, kAXValueAttribute as String)
            if !v.isEmpty { parts.append(v) }
        }
        if let kids = attr(node, kAXChildrenAttribute as String) as? [AXUIElement] {
            for k in kids { collect(k, d + 1) }
        }
    }
    collect(el, 0)
    return parts.joined(separator: "\n")
}
func isAppOnScreen(_ pid: pid_t) -> Bool {
    guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
        return false
    }
    for w in list {
        let layer = w[kCGWindowLayer as String] as? Int ?? 0
        if layer != 0 { continue }
        let ownerPid = pid_t(w[kCGWindowOwnerPID as String] as? Int ?? 0)
        if ownerPid != pid { continue }
        if let bd = w[kCGWindowBounds as String] as? [String: Any],
           let rect = CGRect(dictionaryRepresentation: bd as CFDictionary),
           rect.width >= 100 && rect.height >= 100 {
            return true
        }
    }
    return false
}
func isAppTopmostAt(_ pid: pid_t, _ pt: CGPoint) -> Bool {
    guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
        return false
    }
    for w in list {
        let layer = w[kCGWindowLayer as String] as? Int ?? 0
        if layer != 0 { continue }
        let alpha = w[kCGWindowAlpha as String] as? Double ?? 1.0
        if alpha < 0.05 { continue }
        guard let bd = w[kCGWindowBounds as String] as? [String: Any],
              let rect = CGRect(dictionaryRepresentation: bd as CFDictionary),
              rect.width >= 40 && rect.height >= 40 else { continue }
        if rect.contains(pt) {
            let ownerPid = pid_t(w[kCGWindowOwnerPID as String] as? Int ?? 0)
            return ownerPid == pid
        }
    }
    return false
}
func setZeroMouseSuppression() {
    if let comb = CGEventSource(stateID: .combinedSessionState) {
        comb.localEventsSuppressionInterval = 0.0
    }
    CGAssociateMouseAndMouseCursorPosition(1)
}
func postClick(_ pt: CGPoint) {
    // Atomic micro-click with zero macOS mouse-suppression freeze and immediate live-cursor restore
    // so we NEVER leave the cursor stranded or yank it back to a stale position seconds later.
    let src = CGEventSource(stateID: .privateState)
    src?.localEventsSuppressionInterval = 0.0
    setZeroMouseSuppression()
    let beforePt = CGEvent(source: nil)?.location
    CGWarpMouseCursorPosition(pt)
    if let mv = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) {
        mv.post(tap: .cghidEventTap)
    }
    usleep(12_000)
    if let down = CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: pt, mouseButton: .left),
       let up = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: pt, mouseButton: .left) {
        down.post(tap: .cghidEventTap)
        usleep(16_000)
        up.post(tap: .cghidEventTap)
    }
    if let bp = beforePt {
        usleep(6_000)
        CGWarpMouseCursorPosition(bp)
        CGAssociateMouseAndMouseCursorPosition(1)
    }
}
func postScroll(_ pt: CGPoint, deltaY: Int32) {
    let src = CGEventSource(stateID: .privateState)
    src?.localEventsSuppressionInterval = 0.0
    setZeroMouseSuppression()
    let beforePt = CGEvent(source: nil)?.location
    CGWarpMouseCursorPosition(pt)
    if let mv = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) {
        mv.post(tap: .cghidEventTap)
    }
    usleep(12_000)
    if let ev = CGEvent(scrollWheelEvent2Source: src, units: .pixel, wheelCount: 1, wheel1: deltaY, wheel2: 0, wheel3: 0) {
        ev.post(tap: .cghidEventTap)
    }
    if let bp = beforePt {
        usleep(6_000)
        CGWarpMouseCursorPosition(bp)
        CGAssociateMouseAndMouseCursorPosition(1)
    }
}
func axPressElement(_ el: AXUIElement) -> Bool {
    _ = AXUIElementPerformAction(el, "AXScrollToVisible" as CFString)
    return AXUIElementPerformAction(el, kAXPressAction as CFString) == .success
}
func runOsascript(_ script: String) {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
    p.arguments = ["-e", script]
    p.standardOutput = Pipe()
    p.standardError = Pipe()
    try? p.run()
    p.waitUntilExit()
}
var didActivateEditor = false
func ensureAppActive(_ app: NSRunningApplication, _ axApp: AXUIElement, _ appName: String, mainWin: AXUIElement? = nil, targetPoint: CGPoint? = nil) {
    let pid = app.processIdentifier
    func isReady() -> Bool {
        if !app.isActive { return false }
        if let pt = targetPoint {
            return isAppTopmostAt(pid, pt)
        }
        return isAppOnScreen(pid)
    }
    if isReady() { return }
    didActivateEditor = true
    _ = AXUIElementSetAttributeValue(axApp, kAXFrontmostAttribute as CFString, kCFBooleanTrue)
    if let w = mainWin {
        _ = AXUIElementSetAttributeValue(w, kAXMainAttribute as CFString, kCFBooleanTrue)
        _ = AXUIElementPerformAction(w, kAXRaiseAction as CFString)
    }
    app.activate(options: [.activateAllWindows, .activateIgnoringOtherApps])
    for _ in 0..<6 {
        if isReady() {
            usleep(100_000)
            return
        }
        usleep(50_000)
    }
    let safeAppName = appName.replacingOccurrences(of: "\\", with: "").replacingOccurrences(of: "\"", with: "")
    runOsascript("tell application \"\(safeAppName)\" to activate")
    if let w = mainWin {
        _ = AXUIElementSetAttributeValue(w, kAXMainAttribute as CFString, kCFBooleanTrue)
        _ = AXUIElementPerformAction(w, kAXRaiseAction as CFString)
    }
    for _ in 0..<18 {
        if isReady() {
            usleep(120_000)
            return
        }
        usleep(55_000)
    }
    usleep(150_000)
}
func postCmdV() {
    let src = CGEventSource(stateID: .privateState)
    let cmdKey: CGKeyCode = 55
    let vKey: CGKeyCode = 9
    if let cmdDown = CGEvent(keyboardEventSource: src, virtualKey: cmdKey, keyDown: true) {
        cmdDown.flags = .maskCommand
        cmdDown.post(tap: .cghidEventTap)
    }
    usleep(18_000)
    if let vDown = CGEvent(keyboardEventSource: src, virtualKey: vKey, keyDown: true),
       let vUp = CGEvent(keyboardEventSource: src, virtualKey: vKey, keyDown: false) {
        vDown.flags = .maskCommand
        vUp.flags = .maskCommand
        vDown.post(tap: .cghidEventTap)
        usleep(28_000)
        vUp.post(tap: .cghidEventTap)
    }
    usleep(18_000)
    if let cmdUp = CGEvent(keyboardEventSource: src, virtualKey: cmdKey, keyDown: false) {
        cmdUp.flags = []
        cmdUp.post(tap: .cghidEventTap)
    }
}
func postCmdVToPid(_ pid: pid_t) {
    let src = CGEventSource(stateID: .privateState)
    let vKey: CGKeyCode = 9
    if let vDown = CGEvent(keyboardEventSource: src, virtualKey: vKey, keyDown: true),
       let vUp = CGEvent(keyboardEventSource: src, virtualKey: vKey, keyDown: false) {
        vDown.flags = .maskCommand
        vUp.flags = .maskCommand
        vDown.postToPid(pid)
        usleep(28_000)
        vUp.postToPid(pid)
    }
}
func postReturn() {
    let src = CGEventSource(stateID: .privateState)
    let retKey: CGKeyCode = 36
    if let down = CGEvent(keyboardEventSource: src, virtualKey: retKey, keyDown: true),
       let up = CGEvent(keyboardEventSource: src, virtualKey: retKey, keyDown: false) {
        down.flags = []
        up.flags = []
        down.post(tap: .cghidEventTap)
        usleep(28_000)
        up.post(tap: .cghidEventTap)
    }
}
func postReturnToPid(_ pid: pid_t) {
    let src = CGEventSource(stateID: .privateState)
    let retKey: CGKeyCode = 36
    if let down = CGEvent(keyboardEventSource: src, virtualKey: retKey, keyDown: true),
       let up = CGEvent(keyboardEventSource: src, virtualKey: retKey, keyDown: false) {
        down.flags = []
        up.flags = []
        down.postToPid(pid)
        usleep(28_000)
        up.postToPid(pid)
    }
}
func postEscape() {
    let src = CGEventSource(stateID: .privateState)
    let escKey: CGKeyCode = 53
    if let down = CGEvent(keyboardEventSource: src, virtualKey: escKey, keyDown: true),
       let up = CGEvent(keyboardEventSource: src, virtualKey: escKey, keyDown: false) {
        down.flags = []
        up.flags = []
        down.post(tap: .cghidEventTap)
        usleep(28_000)
        up.post(tap: .cghidEventTap)
    }
}
func postUnicodeText(_ text: String) {
    let src = CGEventSource(stateID: .privateState)
    let utf16 = Array(text.utf16)
    let chunkSize = 16
    var idx = 0
    while idx < utf16.count {
        let end = min(idx + chunkSize, utf16.count)
        var slice = Array(utf16[idx..<end])
        if let down = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true),
           let up = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false) {
            down.flags = []
            up.flags = []
            down.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: &slice)
            up.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: &slice)
            down.post(tap: .cghidEventTap)
            usleep(10_000)
            up.post(tap: .cghidEventTap)
            usleep(12_000)
        }
        idx = end
    }
}

let args = CommandLine.arguments
if args.count < 8 {
    print("BAD_ARGS")
    exit(0)
}
let appName = args[1]
let sessionId = args[2]
let exactTitle = args[3]
let projectId = args[4]
let repoName = args[5]
let tokenCsv = args[6]
let autoFlag = args[7]
let msgNeedle = args.count >= 9 ? args[8].lowercased().trimmingCharacters(in: .whitespacesAndNewlines) : ""
let isAntigravity = appName.lowercased() == "antigravity"

guard let app = NSWorkspace.shared.runningApplications.first(where: {
    ($0.localizedName ?? "").lowercased() == appName.lowercased()
}) else {
    print("NO_PROCESS")
    exit(0)
}

let prevFrontApp = NSWorkspace.shared.frontmostApplication
let keepEditorFocus = (ProcessInfo.processInfo.environment["MINDBOARD_KEEP_EDITOR_FOCUS"] ?? "") == "1"
let replyTextEnv = ProcessInfo.processInfo.environment["MINDBOARD_REPLY_TEXT"] ?? ""
let attachPathsJson = ProcessInfo.processInfo.environment["MINDBOARD_ATTACH_PATHS"] ?? ""
var attachPaths: [String] = []
if !attachPathsJson.isEmpty,
   let attachData = attachPathsJson.data(using: .utf8),
   let rawArr = try? JSONSerialization.jsonObject(with: attachData) as? [String] {
    attachPaths = rawArr.filter { !$0.isEmpty && FileManager.default.fileExists(atPath: $0) }
}
let hasTextMessage = !replyTextEnv.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || !msgNeedle.isEmpty
let preferBackground = !keepEditorFocus && (autoFlag == "1" || autoFlag == "3" || autoFlag == "5") && attachPaths.isEmpty

func restoreCursor() {
    // Cursor is NEVER held or warped back to a stale start-of-run position.
    // Only return window focus cleanly to the user's previous app (e.g. SpareMonitor) when we were the ones who activated the editor.
    if keepEditorFocus || autoFlag == "0" || autoFlag == "2" || !didActivateEditor { return }
    if let pf = prevFrontApp,
       pf.processIdentifier != app.processIdentifier,
       NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier {
        usleep(35_000)
        pf.activate(options: [.activateIgnoringOtherApps])
    }
}

let axApp = AXUIElementCreateApplication(app.processIdentifier)
if autoFlag != "4" && !preferBackground {
    ensureAppActive(app, axApp, appName)
}

if autoFlag == "0" {
    print("FOCUSED_ONLY")
    exit(0)
}
if !AXIsProcessTrusted() {
    print("AX_FALLBACK:NOT_TRUSTED")
    exit(0)
}

struct ScanResult {
    var win: AXUIElement?
    var winTitle = ""
    var activeWebUrl = ""
    var activeConvDesc = ""
    var alreadyActive = false
    var sidLink: AXUIElement?
    var titleElem: AXUIElement?
    var projLink: AXUIElement?
    var projectFolderBtn: AXUIElement?
    var repoFolderBtn: AXUIElement?
    var showMoreBtns: [AXUIElement] = []
    var toggleSidebarBtn: AXUIElement?
    var searchConvBtn: AXUIElement?
    var sidebarLinkCount = 0
    var composer: AXUIElement?
    var sendButton: AXUIElement?
    var fallbackTextArea: AXUIElement?
    var visitedCount = 0
}

func candidateWindows() -> [AXUIElement] {
    var list: [AXUIElement] = []
    if let fw = attr(axApp, kAXFocusedWindowAttribute as String) {
        list.append(fw as! AXUIElement)
    }
    if let wins = attr(axApp, kAXWindowsAttribute as String) as? [AXUIElement] {
        for w in wins {
            if !list.contains(where: { CFEqual($0, w) }) {
                list.append(w)
            }
        }
    }
    return list
}

func findAntigravityMainWebArea(_ root: AXUIElement) -> AXUIElement? {
    var found: AXUIElement?
    var checks = 0
    func search(_ el: AXUIElement, _ d: Int) {
        if found != nil || d > 16 || checks > 400 { return }
        checks += 1
        let role = attrStr(el, kAXRoleAttribute as String)
        if role == "AXWebArea" {
            let u = attrStr(el, "AXURL")
            let t = attrStr(el, kAXTitleAttribute as String)
            let lowT = t.lowercased()
            if u.contains(":8844") || lowT.contains("sparemonitor") || lowT.contains("mindboard") { return }
            if u.contains("/c/") || u.contains("?project=") || t.hasSuffix("- Antigravity") || t == "Antigravity" {
                found = el
                return
            }
            return
        }
        if let kids = attr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
            for k in kids { search(k, d + 1) }
        }
    }
    search(root, 0)
    return found
}

func scanWindow(_ root: AXUIElement) -> ScanResult {
    var res = ScanResult()
    res.win = root
    let winTitle = attrStr(root, kAXTitleAttribute as String)
    res.winTitle = winTitle
    var visited = 0
    let sidNeedle = sessionId.isEmpty ? "" : "/c/\(sessionId.prefix(12))"
    let projNeedle = projectId.isEmpty ? "" : "project=\(projectId)"
    if sidNeedle.isEmpty && !exactTitle.isEmpty && winTitle.lowercased().hasPrefix(exactTitle.lowercased()) {
        res.alreadyActive = true
    }

    let walkRoot: AXUIElement
    if isAntigravity, let mainWeb = findAntigravityMainWebArea(root) {
        walkRoot = mainWeb
    } else {
        walkRoot = root
    }

    func walk(_ el: AXUIElement, _ d: Int) {
        if visited > 6000 || d > 44 { return }
        visited += 1
        let role = attrStr(el, kAXRoleAttribute as String)
        let desc = attrStr(el, kAXDescriptionAttribute as String)
        let title = attrStr(el, kAXTitleAttribute as String)
        let val = attrStr(el, kAXValueAttribute as String)
        let lowD = desc.lowercased()
        let lowT = title.lowercased()

        if role == "AXWebArea" {
            let u = attrStr(el, "AXURL")
            if isAntigravity && u.contains(":8844") {
                return
            }
            if u.contains("/c/") {
                res.activeWebUrl = u
                if !sidNeedle.isEmpty && u.contains(sidNeedle) {
                    res.alreadyActive = true
                }
            }
        }
        if role == "AXButton" {
            if lowD.hasPrefix("conversation:") {
                res.activeConvDesc = desc
                if sidNeedle.isEmpty && !exactTitle.isEmpty && lowD == "conversation: \(exactTitle.lowercased())" {
                    res.alreadyActive = true
                }
            }
            if lowD == "toggle sidebar" && res.toggleSidebarBtn == nil {
                res.toggleSidebarBtn = el
            }
            if lowD == "search conversations" && res.searchConvBtn == nil {
                res.searchConvBtn = el
            }
            if lowD == "send message" || lowD == "send" || (isAntigravity && lowD.hasPrefix("send message")) {
                res.sendButton = el
            }
            if lowT.hasPrefix("show ") && lowT.hasSuffix(" more") {
                res.showMoreBtns.append(el)
            }
            if !repoName.isEmpty && lowT == repoName.lowercased() && res.repoFolderBtn == nil {
                res.repoFolderBtn = el
            }
        }
        if role == "AXTextArea" {
            if desc == "Message input" {
                res.composer = el
            } else if !isAntigravity {
                res.fallbackTextArea = el
            }
        }
        if role == "AXLink" {
            let urlStr = attrStr(el, "AXURL")
            if urlStr.contains("/c/") {
                res.sidebarLinkCount += 1
            }
            if !sidNeedle.isEmpty && urlStr.contains(sidNeedle) {
                res.sidLink = el
            }
            if !projNeedle.isEmpty && urlStr.contains(projNeedle) && lowD.hasPrefix("project:") {
                res.projLink = el
            }
            if !projNeedle.isEmpty && urlStr.contains(projNeedle) && lowD == "new conversation in project" && res.projectFolderBtn == nil {
                var rowEl: AXUIElement = el
                for _ in 0..<2 {
                    if let p = attr(rowEl, kAXParentAttribute as String) {
                        rowEl = p as! AXUIElement
                    }
                }
                func findFolderButton(_ node: AXUIElement, _ depth: Int) -> AXUIElement? {
                    if depth > 4 { return nil }
                    let r = attrStr(node, kAXRoleAttribute as String)
                    if r == "AXButton" {
                        let bt = attrStr(node, kAXTitleAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines)
                        let bd = attrStr(node, kAXDescriptionAttribute as String).lowercased()
                        if !bt.isEmpty && bd != "project options" {
                            return node
                        }
                    }
                    if let kids = attr(node, kAXChildrenAttribute as String) as? [AXUIElement] {
                        for k in kids {
                            if let foundBtn = findFolderButton(k, depth + 1) { return foundBtn }
                        }
                    }
                    return nil
                }
                res.projectFolderBtn = findFolderButton(rowEl, 0)
            }
            if !exactTitle.isEmpty && lowD == exactTitle.lowercased() && res.titleElem == nil {
                res.titleElem = el
            }
        } else if !exactTitle.isEmpty && (!isAntigravity || sidNeedle.isEmpty) && (role == "AXRow" || role == "AXButton" || role == "AXCell" || role == "AXStaticText") {
            let lbl = !desc.isEmpty ? desc : (!title.isEmpty ? title : val)
            if lbl.lowercased() == exactTitle.lowercased() && res.titleElem == nil {
                res.titleElem = el
            }
        }
        if let kids = attr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
            for k in kids { walk(k, d + 1) }
        }
    }
    // Fast shallow pass (<5ms) on main web area so top-chrome controls (Toggle Sidebar, Search Conversations)
    // are ALWAYS found even when a massive conversation transcript exhausts the deep walk budget!
    if isAntigravity {
        var shallowVisited = 0
        func walkChrome(_ el: AXUIElement, _ d: Int) {
            if shallowVisited > 500 || d > 11 { return }
            shallowVisited += 1
            let role = attrStr(el, kAXRoleAttribute as String)
            if role == "AXButton" {
                let lowD = attrStr(el, kAXDescriptionAttribute as String).lowercased()
                if lowD == "toggle sidebar" && res.toggleSidebarBtn == nil {
                    res.toggleSidebarBtn = el
                }
                if lowD == "search conversations" && res.searchConvBtn == nil {
                    res.searchConvBtn = el
                }
            }
            if res.toggleSidebarBtn != nil && res.searchConvBtn != nil { return }
            if let kids = attr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
                for k in kids.reversed() { walkChrome(k, d + 1) }
            }
        }
        walkChrome(walkRoot, 0)
    }

    walk(walkRoot, 0)
    res.visitedCount = visited
    return res
}

func scanBestWindow() -> ScanResult? {
    let wins = candidateWindows()
    if wins.isEmpty { return nil }
    var best: ScanResult? = nil
    var bestRank = -1
    for w in wins {
        let s = scanWindow(w)
        var rank = 0
        if s.alreadyActive { rank += 1000 }
        if s.sidLink != nil { rank += 500 }
        if s.titleElem != nil { rank += 250 }
        if s.composer != nil { rank += 100 }
        if s.visitedCount > 20 { rank += 50 }
        if rank > bestRank {
            bestRank = rank
            best = s
        }
    }
    return best
}

if autoFlag == "4" {
    // Non-destructive read-dot sync for Antigravity:
    // 1. Read-only check first (zero focus change / cursor move if Antigravity isn't on screen or no target has an unread dot).
    // 2. For any cleared chat that STILL shows Antigravity's unread dot, briefly select it so Antigravity marks it read,
    //    then immediately switch back to the previously active chat and restore cursor + frontmost app.
    let rawTargets = sessionId
        .split(separator: ",")
        .map { String($0).trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }
        .filter { $0.count >= 8 }
    var targetPrefixes: [String] = []
    for raw in rawTargets {
        let pfx = String(raw.prefix(12))
        if !targetPrefixes.contains(pfx) {
            targetPrefixes.append(pfx)
        }
    }
    if targetPrefixes.isEmpty {
        print("NO_TARGETS")
        exit(0)
    }
    if !isAppOnScreen(app.processIdentifier) {
        print("NOT_ON_SCREEN")
        exit(0)
    }

    func extractConvId(_ url: String) -> String {
        guard let r = url.range(of: "/c/") else { return "" }
        let tail = url[r.upperBound...]
        let end = tail.firstIndex(where: { $0 == "?" || $0 == "#" || $0 == "/" }) ?? tail.endIndex
        return String(tail[..<end]).lowercased()
    }

    func rowHasUnreadDot(_ rowEl: AXUIElement) -> Bool {
        var found = false
        var checks = 0
        func inspect(_ el: AXUIElement, _ d: Int) {
            if found || d > 5 || checks > 45 { return }
            checks += 1
            let clsList = (attr(el, "AXDOMClassList") as? [String]) ?? []
            if clsList.contains("agy-row-actions") || clsList.contains("agy-button") {
                return
            }
            if (clsList.contains("bg-primary") && clsList.contains("rounded-full"))
                || clsList.contains("unread") {
                found = true
                return
            }
            if let kids = attr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
                for k in kids { inspect(k, d + 1) }
            }
        }
        inspect(rowEl, 0)
        return found
    }

    struct UnreadSnapshot {
        var activeConvId = ""
        var linksByPrefix: [String: AXUIElement] = [:]
        var unreadPrefixes: Set<String> = []
    }

    func scanUnreadSnapshot(_ win: AXUIElement) -> UnreadSnapshot {
        var snap = UnreadSnapshot()
        let walkRoot = (isAntigravity ? findAntigravityMainWebArea(win) : nil) ?? win
        var visited = 0
        func walk(_ el: AXUIElement, _ d: Int) {
            if visited > 6500 || d > 44 { return }
            visited += 1
            let role = attrStr(el, kAXRoleAttribute as String)
            if role == "AXWebArea" {
                let u = attrStr(el, "AXURL")
                if isAntigravity && u.contains(":8844") { return }
                if u.contains("/c/") {
                    snap.activeConvId = extractConvId(u)
                }
            }
            if role == "AXLink" {
                let u = attrStr(el, "AXURL")
                if u.contains("/c/") {
                    let cid = extractConvId(u)
                    if cid.count >= 8 {
                        let pfx = String(cid.prefix(12))
                        snap.linksByPrefix[pfx] = el
                        if let parent = attr(el, kAXParentAttribute as String) {
                            let pEl = parent as! AXUIElement
                            if rowHasUnreadDot(pEl) {
                                snap.unreadPrefixes.insert(pfx)
                            }
                        }
                    }
                    return
                }
            }
            if let kids = attr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
                for k in kids { walk(k, d + 1) }
            }
        }
        walk(walkRoot, 0)
        return snap
    }

    func clickLinkInSidebar(_ el: AXUIElement, _ w: AXUIElement, preferAX: Bool = true) {
        _ = AXUIElementPerformAction(el, "AXScrollToVisible" as CFString)
        usleep(60_000)
        if preferAX && AXUIElementPerformAction(el, kAXPressAction as CFString) == .success {
            return
        }
        let winR = elemRect(w) ?? CGRect(x: 0, y: 32, width: 1728, height: 1085)
        let safeTop = winR.minY + 75
        let safeBot = winR.maxY - 28
        let midSafe = (safeTop + safeBot) * 0.5
        var r = elemRect(el)
        if r == nil || r!.height < 14 || r!.midY < safeTop || r!.midY > safeBot {
            let scrollPt = CGPoint(x: winR.minX + 145, y: winR.minY + min(420, winR.height * 0.45))
            ensureAppActive(app, axApp, appName, mainWin: w, targetPoint: scrollPt)
            var dirSign: Int32 = (r != nil && r!.midY < safeTop) ? 1 : -1
            for _ in 0..<8 {
                let beforeDist = r.map { abs($0.midY - midSafe) } ?? 99999
                postScroll(scrollPt, deltaY: dirSign * 220)
                usleep(95_000)
                let nextR = elemRect(el)
                let afterDist = nextR.map { abs($0.midY - midSafe) } ?? 99999
                if afterDist > beforeDist + 2 {
                    dirSign = -dirSign
                }
                r = nextR
                if let nr = r, nr.height >= 14 && nr.midY >= safeTop && nr.midY <= safeBot {
                    break
                }
            }
        }
        if let nr = elemRect(el), nr.width >= 4 && nr.height >= 4 && nr.midY >= safeTop && nr.midY <= safeBot {
            let pt = CGPoint(x: nr.midX, y: nr.midY)
            ensureAppActive(app, axApp, appName, mainWin: w, targetPoint: pt)
            postClick(pt)
        } else {
            _ = AXUIElementPerformAction(el, kAXPressAction as CFString)
        }
    }

    let wins = candidateWindows()
    var bestWin: AXUIElement? = nil
    var bestSnap = UnreadSnapshot()
    for w in wins {
        let sn = scanUnreadSnapshot(w)
        if bestWin == nil || sn.linksByPrefix.count > bestSnap.linksByPrefix.count {
            bestWin = w
            bestSnap = sn
        }
    }
    guard let mainWin = bestWin else {
        print("NO_WINDOW")
        exit(0)
    }

    let prevPfx = bestSnap.activeConvId.count >= 8 ? String(bestSnap.activeConvId.prefix(12)) : ""
    let toClear = targetPrefixes.filter { pfx in
        pfx != prevPfx && bestSnap.unreadPrefixes.contains(pfx) && bestSnap.linksByPrefix[pfx] != nil
    }
    if toClear.isEmpty {
        print("ALREADY_READ")
        exit(0)
    }

    var cleared: [String] = []

    for pfx in toClear {
        var reached = false
        for att in 0..<2 {
            let cur = scanUnreadSnapshot(mainWin)
            guard cur.unreadPrefixes.contains(pfx), let linkEl = cur.linksByPrefix[pfx] else {
                reached = !cur.unreadPrefixes.contains(pfx)
                break
            }
            clickLinkInSidebar(linkEl, mainWin, preferAX: att == 0)
            for _ in 0..<(att == 0 ? 5 : 12) {
                usleep(65_000)
                let after = scanUnreadSnapshot(mainWin)
                if after.activeConvId.hasPrefix(pfx) {
                    reached = true
                    if !after.unreadPrefixes.contains(pfx) {
                        break
                    }
                }
            }
            if reached { break }
        }
        if reached {
            usleep(110_000)
            cleared.append(pfx)
        }
    }

    // Switch Antigravity right back to whichever conversation the user had open!
    if !prevPfx.isEmpty {
        for att in 0..<3 {
            let backSnap = scanUnreadSnapshot(mainWin)
            if backSnap.activeConvId.hasPrefix(prevPfx) {
                break
            }
            guard let backEl = backSnap.linksByPrefix[prevPfx] else {
                break
            }
            clickLinkInSidebar(backEl, mainWin, preferAX: att == 0)
            var backOk = false
            for _ in 0..<(att == 0 ? 5 : 10) {
                usleep(65_000)
                if scanUnreadSnapshot(mainWin).activeConvId.hasPrefix(prevPfx) {
                    backOk = true
                    break
                }
            }
            if backOk { break }
        }
    }

    restoreCursor()
    print("MARKED_READ:\(cleared.count):\(cleared.joined(separator: ","))")
    exit(0)
}

var s1Opt = scanBestWindow()
if (s1Opt == nil || s1Opt?.win == nil) && preferBackground {
    // Window not exposed in background (minimized or on another Space) — activate and rescan cleanly.
    ensureAppActive(app, axApp, appName)
    s1Opt = scanBestWindow()
}
guard var s1 = s1Opt, let mainWin = s1.win else {
    print("NO_WINDOW")
    exit(0)
}
if !preferBackground {
    ensureAppActive(app, axApp, appName, mainWin: mainWin)
}

let hasTargetSpec = !sessionId.isEmpty || !exactTitle.isEmpty
let canVerifyActive = !sessionId.isEmpty || !exactTitle.isEmpty

func waitUntilTargetActive(_ w: AXUIElement, maxChecks: Int = 10) -> ScanResult {
    let sidNeedle = sessionId.isEmpty ? "" : "/c/\(sessionId.prefix(12))"
    if isAntigravity && !sidNeedle.isEmpty {
        for i in 0...maxChecks {
            if i > 0 { usleep(85_000) }
            if let mw = findAntigravityMainWebArea(w) {
                let u = attrStr(mw, "AXURL")
                if u.contains(sidNeedle) {
                    var res = scanWindow(w)
                    res.activeWebUrl = u
                    res.alreadyActive = true
                    return res
                }
            }
        }
        return scanWindow(w)
    }
    var latest = scanWindow(w)
    if latest.alreadyActive { return latest }
    for _ in 0..<maxChecks {
        usleep(95_000)
        latest = scanWindow(w)
        if latest.alreadyActive { return latest }
    }
    return latest
}

func clickSidebarElement(_ el: AXUIElement, _ w: AXUIElement, preferAX: Bool = true, xBias: CGFloat = 0.5, allowScroll: Bool = true) {
    if allowScroll {
        _ = AXUIElementPerformAction(el, "AXScrollToVisible" as CFString)
        usleep(60_000)
    }
    if preferAX && AXUIElementPerformAction(el, kAXPressAction as CFString) == .success {
        return
    }
    let winR = elemRect(w) ?? CGRect(x: 0, y: 32, width: 1728, height: 1085)
    let safeTop = winR.minY + 75
    let safeBot = winR.maxY - 28
    var r = elemRect(el)
    if allowScroll && (r == nil || r!.height < 14 || r!.midY < safeTop || r!.midY > safeBot) {
        let scrollPt = CGPoint(x: winR.minX + 145, y: winR.minY + min(420, winR.height * 0.45))
        ensureAppActive(app, axApp, appName, mainWin: w, targetPoint: scrollPt)
        for _ in 0..<6 {
            let dy: Int32 = (r != nil && r!.midY < safeTop) ? 180 : -180
            postScroll(scrollPt, deltaY: dy)
            usleep(100_000)
            r = elemRect(el)
            if let nr = r, nr.height >= 14 && nr.midY >= safeTop && nr.midY <= safeBot {
                break
            }
        }
    }
    if let nr = elemRect(el), nr.width >= 4 && nr.height >= 4 {
        let clampedBias = max(0.1, min(0.9, xBias))
        let px = nr.minX + (nr.width * clampedBias)
        let py = allowScroll ? max(safeTop, min(safeBot, nr.midY)) : nr.midY
        let pt = CGPoint(x: px, y: py)
        ensureAppActive(app, axApp, appName, mainWin: w, targetPoint: pt)
        postClick(pt)
    } else {
        _ = AXUIElementPerformAction(el, kAXPressAction as CFString)
    }
}

var didSwitch = false

if autoFlag == "5" {
    // Brand-new conversation mode: open a fresh chat (preferring the matching project row if repoName is given)
    // and then flow straight into the standard image-attach + text-paste + submit + restoreCursor pipeline!
    let prevUrl = s1.activeWebUrl

    func findNewChatLink(_ win: AXUIElement) -> (AXUIElement?, AXUIElement?) {
        let walkRoot = (isAntigravity ? findAntigravityMainWebArea(win) : nil) ?? win
        var visited = 0
        var projectLink: AXUIElement? = nil
        var globalLink: AXUIElement? = nil
        let targetRepoLow = repoName.lowercased()

        func subtreeContainsRepo(_ el: AXUIElement, _ depth: Int) -> Bool {
            if depth > 4 { return false }
            let t = attrStr(el, kAXTitleAttribute as String).lowercased()
            let d = attrStr(el, kAXDescriptionAttribute as String).lowercased()
            let v = attrStr(el, kAXValueAttribute as String).lowercased()
            if t == targetRepoLow || d == targetRepoLow || v == targetRepoLow { return true }
            if let kids = attr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
                for k in kids {
                    if subtreeContainsRepo(k, depth + 1) { return true }
                }
            }
            return false
        }

        func walk(_ el: AXUIElement, _ d: Int) {
            if visited > 6000 || d > 44 { return }
            visited += 1
            let role = attrStr(el, kAXRoleAttribute as String)
            if role == "AXWebArea" {
                let u = attrStr(el, "AXURL")
                if isAntigravity && u.contains(":8844") { return }
            }
            if role == "AXLink" || role == "AXButton" {
                let desc = attrStr(el, kAXDescriptionAttribute as String).lowercased()
                let title = attrStr(el, kAXTitleAttribute as String).lowercased()
                if desc == "new conversation in project" || title == "new conversation in project" {
                    if !targetRepoLow.isEmpty && projectLink == nil {
                        var cur: AXUIElement = el
                        for _ in 0..<2 {
                            if let p = attr(cur, kAXParentAttribute as String) {
                                cur = p as! AXUIElement
                            }
                        }
                        if subtreeContainsRepo(cur, 0) {
                            projectLink = el
                        }
                    } else if targetRepoLow.isEmpty && projectLink == nil {
                        projectLink = el
                    }
                } else if (desc == "new conversation" || title == "new conversation") && globalLink == nil {
                    globalLink = el
                }
            }
            if let kids = attr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
                for k in kids { walk(k, d + 1) }
            }
        }
        walk(walkRoot, 0)
        return (projectLink, globalLink)
    }

    var (projNewEl, globNewEl) = findNewChatLink(mainWin)
    if projNewEl == nil && globNewEl == nil && isAntigravity, let sbBtn = s1.toggleSidebarBtn {
        _ = axPressElement(sbBtn)
        usleep(220_000)
        s1 = scanWindow(mainWin)
        let pair = findNewChatLink(mainWin)
        projNewEl = pair.0
        globNewEl = pair.1
    }

    if let newBtn = projNewEl ?? globNewEl {
        clickSidebarElement(newBtn, mainWin, preferAX: true)
        didSwitch = true
    } else if isAntigravity {
        runOsascript("tell application \"System Events\" to keystroke \"n\" using command down")
        didSwitch = true
    }

    if didSwitch {
        for _ in 0..<14 {
            usleep(110_000)
            let scNew = scanWindow(mainWin)
            let urlChanged = prevUrl.isEmpty || scNew.activeWebUrl != prevUrl
            if let c = scNew.composer ?? scNew.fallbackTextArea,
               let cr = elemRect(c), cr.width >= 60 && cr.height >= 16,
               urlChanged {
                s1 = scNew
                break
            }
        }
    }
}

if hasTargetSpec && !s1.alreadyActive {
    // STRICT IDENTITY ONLY: never click loose 1-token matches that can fire into the wrong chat!
    var targetEl = s1.sidLink ?? s1.titleElem
    var hitFromSearchModal = false

    // If Antigravity sidebar is collapsed (0 /c/ links visible), open it first (cursor-free AXPress first!)
    if targetEl == nil && isAntigravity && s1.sidebarLinkCount == 0, let sbBtn = s1.toggleSidebarBtn {
        _ = axPressElement(sbBtn)
        usleep(220_000)
        s1 = scanWindow(mainWin)
        if s1.sidebarLinkCount == 0, let pt = elemCenter(sbBtn) {
            ensureAppActive(app, axApp, appName, mainWin: mainWin, targetPoint: pt)
            postClick(pt)
            usleep(260_000)
            s1 = scanWindow(mainWin)
        }
        targetEl = s1.sidLink ?? s1.titleElem
    }

    func tryShowMoreButtons(_ buttons: [AXUIElement]) {
        for moreBtn in buttons.prefix(3) {
            let beforeCount = s1.sidebarLinkCount
            clickSidebarElement(moreBtn, mainWin, preferAX: true)
            usleep(220_000)
            var sMore = scanWindow(mainWin)
            if sMore.sidLink == nil && sMore.titleElem == nil && sMore.sidebarLinkCount == beforeCount {
                // Chromium/React buttons often return AXPress=.success without firing click; fall back to real click
                clickSidebarElement(moreBtn, mainWin, preferAX: false)
                usleep(240_000)
                sMore = scanWindow(mainWin)
            }
            if let hit = sMore.sidLink ?? sMore.titleElem {
                s1 = sMore
                targetEl = hit
                return
            }
            if sMore.sidebarLinkCount > beforeCount {
                s1 = sMore
            }
        }
    }

    // Fallback 1: click any "Show N More" buttons in the sidebar
    if targetEl == nil && !s1.showMoreBtns.isEmpty {
        tryShowMoreButtons(s1.showMoreBtns)
    }

    // Fallback 2: expand collapsed project folder matching projectId (exact) or repoName (and restore if it was already expanded!)
    if targetEl == nil, let rBtn = s1.projectFolderBtn ?? s1.repoFolderBtn {
        let prevCount = s1.sidebarLinkCount
        var usedMouseToggle = false
        clickSidebarElement(rBtn, mainWin, preferAX: true, xBias: 0.32)
        usleep(220_000)
        var sProj = scanWindow(mainWin)
        if sProj.sidLink == nil && sProj.titleElem == nil && sProj.sidebarLinkCount == prevCount {
            // Antigravity collapsible project headers ignore AXPress while still returning .success
            usedMouseToggle = true
            clickSidebarElement(rBtn, mainWin, preferAX: false, xBias: 0.32)
            usleep(260_000)
            sProj = scanWindow(mainWin)
        }
        targetEl = sProj.sidLink ?? sProj.titleElem
        if targetEl == nil && sProj.sidebarLinkCount > prevCount {
            s1 = sProj
            if !sProj.showMoreBtns.isEmpty {
                tryShowMoreButtons(sProj.showMoreBtns)
            }
        } else if targetEl == nil && sProj.sidebarLinkCount < prevCount {
            // It was already expanded and our click collapsed it — re-expand it cleanly!
            clickSidebarElement(rBtn, mainWin, preferAX: !usedMouseToggle, xBias: 0.32)
            usleep(220_000)
        } else if targetEl != nil {
            s1 = sProj
        }
    }

    // Fallback 2b: open project link matching projectId if sidebar is scoped to another project
    if targetEl == nil, let pLink = s1.projLink {
        let prevCount = s1.sidebarLinkCount
        let prevUrl = s1.activeWebUrl
        clickSidebarElement(pLink, mainWin, preferAX: true)
        usleep(240_000)
        var sProjLink = scanWindow(mainWin)
        if sProjLink.sidLink == nil && sProjLink.titleElem == nil && sProjLink.sidebarLinkCount == prevCount && sProjLink.activeWebUrl == prevUrl {
            clickSidebarElement(pLink, mainWin, preferAX: false)
            usleep(260_000)
            sProjLink = scanWindow(mainWin)
        }
        if let hit = sProjLink.sidLink ?? sProjLink.titleElem {
            s1 = sProjLink
            targetEl = hit
        }
    }

    // Fallback 3: use Antigravity's "Search Conversations" modal for outside-of-project, other-project, or older chats!
    if targetEl == nil && isAntigravity, let searchBtn = s1.searchConvBtn {
        let rawQuery = !exactTitle.isEmpty
            ? exactTitle
            : tokenCsv.split(separator: ",").prefix(4).map(String.init).joined(separator: " ")
        let searchQuery = String(rawQuery.trimmingCharacters(in: .whitespacesAndNewlines).prefix(48))
        if !searchQuery.isEmpty {
            func findSearchInput(_ root: AXUIElement) -> AXUIElement? {
                if let focused = attr(axApp, kAXFocusedUIElementAttribute as String) {
                    let fEl = focused as! AXUIElement
                    let fr = attrStr(fEl, kAXRoleAttribute as String)
                    let fd = attrStr(fEl, kAXDescriptionAttribute as String).lowercased()
                    let fph = attrStr(fEl, "AXPlaceholderValue").lowercased()
                    if (fr == "AXTextField" || fr == "AXSearchField" || fr == "AXComboBox")
                        && (fd.contains("search") || fph.contains("search")) {
                        return fEl
                    }
                }
                let walkRoot = findAntigravityMainWebArea(root) ?? root
                var searchInput: AXUIElement? = nil
                var visited = 0
                // Walk shallowly in reverse child order: React portals (Search modal) mount at the end of document.body (~d<=10)
                // so this finds "Search for conversations..." in ~4ms even when a 10,000-node conversation is open!
                // Require explicit "search" in desc/placeholder so we NEVER match unrelated comboboxes (e.g. model picker or filter dropdown).
                func walkIn(_ el: AXUIElement, _ d: Int) {
                    if searchInput != nil || visited > 1200 || d > 14 { return }
                    visited += 1
                    let r = attrStr(el, kAXRoleAttribute as String)
                    if r == "AXSearchField" || r == "AXTextField" || r == "AXComboBox" {
                        let desc = attrStr(el, kAXDescriptionAttribute as String).lowercased()
                        let ph = attrStr(el, "AXPlaceholderValue").lowercased()
                        if desc.contains("search") || ph.contains("search") {
                            searchInput = el
                            return
                        }
                    }
                    if let kids = attr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
                        for k in kids.reversed() { walkIn(k, d + 1) }
                    }
                }
                walkIn(walkRoot, 0)
                return searchInput
            }

            func findSearchModalHit(_ modalRoot: AXUIElement) -> AXUIElement? {
                if exactTitle.isEmpty { return nil }
                let wantLow = exactTitle.lowercased()
                var hitEl: AXUIElement? = nil
                var prefixHitEl: AXUIElement? = nil
                var visited = 0
                func walkHit(_ el: AXUIElement, _ d: Int) {
                    if hitEl != nil || visited > 800 || d > 14 { return }
                    visited += 1
                    let r = attrStr(el, kAXRoleAttribute as String)
                    if r == "AXLink" || r == "AXButton" || r == "AXRow" || r == "AXStaticText" {
                        let desc = attrStr(el, kAXDescriptionAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                        let title = attrStr(el, kAXTitleAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                        let val = attrStr(el, kAXValueAttribute as String).trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                        if desc == wantLow || title == wantLow || val == wantLow {
                            if r == "AXStaticText" {
                                var cur: AXUIElement = el
                                for _ in 0..<4 {
                                    if let p = attr(cur, kAXParentAttribute as String) {
                                        let pEl = p as! AXUIElement
                                        let pr = attrStr(pEl, kAXRoleAttribute as String)
                                        if pr == "AXLink" || pr == "AXButton" || pr == "AXRow" {
                                            hitEl = pEl
                                            return
                                        }
                                        cur = pEl
                                    }
                                }
                            }
                            hitEl = el
                            return
                        } else if prefixHitEl == nil && (val.hasPrefix(wantLow + " ") || desc.hasPrefix(wantLow + " ")) {
                            prefixHitEl = el
                        }
                    }
                    if let kids = attr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
                        for k in kids { walkHit(k, d + 1) }
                    }
                }
                walkHit(modalRoot, 0)
                return hitEl ?? prefixHitEl
            }

            ensureAppActive(app, axApp, appName, mainWin: mainWin)
            _ = axPressElement(searchBtn)
            var inputEl: AXUIElement? = nil
            for _ in 0..<2 {
                usleep(65_000)
                inputEl = findSearchInput(mainWin)
                if inputEl != nil { break }
            }
            if inputEl == nil, let pt = elemCenter(searchBtn) {
                // Antigravity's Search Conversations toolbar button ignores AXPress while returning .success
                ensureAppActive(app, axApp, appName, mainWin: mainWin, targetPoint: pt)
                postClick(pt)
                for _ in 0..<8 {
                    usleep(65_000)
                    inputEl = findSearchInput(mainWin)
                    if inputEl != nil { break }
                }
            }
            if let inp = inputEl {
                var modalRoot: AXUIElement = inp
                for _ in 0..<3 {
                    if let p = attr(modalRoot, kAXParentAttribute as String) {
                        modalRoot = p as! AXUIElement
                    }
                }
                _ = AXUIElementSetAttributeValue(inp, kAXFocusedAttribute as CFString, kCFBooleanTrue)
                if let ipt = elemCenter(inp) {
                    ensureAppActive(app, axApp, appName, mainWin: mainWin, targetPoint: ipt)
                    postClick(ipt)
                    usleep(45_000)
                }
                postUnicodeText(searchQuery)
                // Wait for Antigravity's search filter debounce (~180-250ms) so the filtered row settles
                // at its final Y coordinate instead of clicking an unfiltered row mid-rerender!
                usleep(260_000)
                for _ in 0..<10 {
                    if let hit = findSearchModalHit(modalRoot), let r1 = elemRect(hit) {
                        usleep(60_000)
                        if let r2 = elemRect(hit), abs(r1.minY - r2.minY) < 2.0 {
                            targetEl = hit
                            hitFromSearchModal = true
                            break
                        }
                    }
                    usleep(85_000)
                }
                if targetEl == nil {
                    // Leave Antigravity clean by dismissing the search modal if nothing matched
                    postEscape()
                    usleep(60_000)
                }
            }
        }
    }

    guard let pick = targetEl else {
        restoreCursor()
        print("NEEDS_CHAT_SELECT")
        exit(0)
    }

    // Try cursor-free AXPress first (attempt 0); fall back to atomic micro-click if Chromium ignores AXPress
    // (or click immediately when the match came from the Search Conversations modal).
    for attempt in 0..<3 {
        let sCur = attempt == 0 ? s1 : scanWindow(mainWin)
        if sCur.alreadyActive {
            s1 = sCur
            break
        }
        let isModalClick = hitFromSearchModal && sCur.sidLink == nil && sCur.titleElem == nil
        let pickEl = sCur.sidLink ?? sCur.titleElem ?? pick
        if isModalClick && elemRect(pickEl) == nil {
            // Search modal already closed after previous click; no point retrying a detached modal node
            break
        }
        clickSidebarElement(
            pickEl,
            mainWin,
            preferAX: !isModalClick && attempt == 0,
            xBias: 0.5,
            allowScroll: !isModalClick
        )
        s1 = waitUntilTargetActive(mainWin, maxChecks: (!isModalClick && attempt == 0) ? 4 : 10)
        if s1.alreadyActive {
            didSwitch = true
            break
        }
        usleep(90_000)
    }
}

// HARD SAFETY GATE: NEVER paste or hit Return unless we verified the exact target conversation is active!
if canVerifyActive && !s1.alreadyActive {
    restoreCursor()
    let activeNow = !s1.activeWebUrl.isEmpty ? s1.activeWebUrl : (!s1.activeConvDesc.isEmpty ? s1.activeConvDesc : s1.winTitle)
    print("WRONG_CHAT_ABORT:\(activeNow)")
    exit(0)
}

if autoFlag == "2" {
    _ = AXUIElementSetAttributeValue(mainWin, kAXMinimizedAttribute as CFString, kCFBooleanFalse)
    _ = AXUIElementSetAttributeValue(mainWin, kAXMainAttribute as CFString, kCFBooleanTrue)
    _ = AXUIElementPerformAction(mainWin, kAXRaiseAction as CFString)
    if let comp = s1.composer ?? s1.fallbackTextArea {
        focusComposerCursorFree(comp)
    }
    ensureAppActive(app, axApp, appName, mainWin: mainWin)
    restoreCursor()
    print("SWITCH_VERIFIED:\(s1.activeWebUrl)")
    exit(0)
}

if autoFlag == "3" {
    // Native interactive ask_question answerer inside the verified Antigravity conversation!
    let qaJson = ProcessInfo.processInfo.environment["MINDBOARD_QA_JSON"] ?? ""
    guard let qaData = qaJson.data(using: .utf8),
          let qaList = try? JSONSerialization.jsonObject(with: qaData) as? [[String: Any]],
          !qaList.isEmpty else {
        restoreCursor()
        print("BAD_QA_PAYLOAD")
        exit(0)
    }

    if didSwitch {
        usleep(220_000)
    }

    struct QNode {
        let el: AXUIElement
        let role: String
        let rect: CGRect
        let ownText: String
        let text: String
        let enabled: Bool
    }

    func normText(_ s: String) -> String {
        return s.lowercased()
            .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    func shallowText(_ el: AXUIElement, maxDepth: Int = 7) -> String {
        var parts: [String] = []
        var count = 0
        func gather(_ n: AXUIElement, _ d: Int) {
            if d > maxDepth || count > 80 { return }
            count += 1
            let r = attrStr(n, kAXRoleAttribute as String)
            if r == "AXStaticText" || r == "AXButton" || r == "AXRadioButton" || r == "AXCheckBox" {
                for k in [kAXTitleAttribute as String, kAXDescriptionAttribute as String, kAXValueAttribute as String] {
                    let v = attrStr(n, k).trimmingCharacters(in: .whitespacesAndNewlines)
                    if !v.isEmpty && !parts.contains(v) {
                        parts.append(v)
                    }
                }
            }
            if let kids = attr(n, kAXChildrenAttribute as String) as? [AXUIElement] {
                for k in kids { gather(k, d + 1) }
            }
        }
        gather(el, 0)
        return normText(parts.joined(separator: " "))
    }

    func resolveClickableAncestor(_ el: AXUIElement, maxUp: Int = 4) -> AXUIElement {
        var cur = el
        let r0 = attrStr(cur, kAXRoleAttribute as String)
        if r0 == "AXButton" || r0 == "AXRadioButton" || r0 == "AXCheckBox" {
            return cur
        }
        for _ in 0..<maxUp {
            guard let parent = attr(cur, kAXParentAttribute as String) else { break }
            let pEl = parent as! AXUIElement
            let pr = attrStr(pEl, kAXRoleAttribute as String)
            if pr == "AXButton" || pr == "AXRadioButton" || pr == "AXCheckBox" {
                return pEl
            }
            if pr == "AXWebArea" || pr == "AXWindow" || pr == "AXScrollArea" {
                break
            }
            cur = pEl
        }
        return el
    }

    func collectQNodes(_ win: AXUIElement) -> ([QNode], CGRect, CGFloat) {
        let winR = elemRect(win) ?? CGRect(x: 0, y: 32, width: 1728, height: 1085)
        let walkRoot = (isAntigravity ? findAntigravityMainWebArea(win) : nil) ?? win
        var composerY: CGFloat = winR.maxY - 95
        var out: [QNode] = []
        var visited = 0

        func walk(_ el: AXUIElement, _ d: Int) {
            if visited > 7000 || d > 44 { return }
            visited += 1
            let role = attrStr(el, kAXRoleAttribute as String)
            if role == "AXWebArea" {
                let u = attrStr(el, "AXURL")
                if isAntigravity && u.contains(":8844") { return }
            }
            let desc = attrStr(el, kAXDescriptionAttribute as String)
            if role == "AXTextArea" && desc == "Message input" {
                if let cr = elemRect(el) {
                    composerY = min(composerY, cr.minY)
                }
            }
            if role == "AXButton" || role == "AXRadioButton" || role == "AXCheckBox" ||
               role == "AXGroup" || role == "AXRow" || role == "AXCell" ||
               role == "AXStaticText" || role == "AXTextField" || role == "AXTextArea" {
                if let r = elemRect(el), r.width >= 10 && r.height >= 10 {
                    let title = attrStr(el, kAXTitleAttribute as String)
                    let val = attrStr(el, kAXValueAttribute as String)
                    let own = normText([title, desc, val].filter { !$0.isEmpty }.joined(separator: " "))
                    let full = (role == "AXStaticText" || role == "AXTextField" || role == "AXTextArea")
                        ? own
                        : (own.count >= 4 ? own : shallowText(el, maxDepth: 7))
                    let en = (attr(el, kAXEnabledAttribute as String) == nil) ? true : attrBool(el, kAXEnabledAttribute as String)
                    if !full.isEmpty || role == "AXTextField" || role == "AXTextArea" {
                        out.append(QNode(el: el, role: role, rect: r, ownText: own, text: full, enabled: en))
                    }
                }
            }
            if let kids = attr(el, kAXChildrenAttribute as String) as? [AXUIElement] {
                for k in kids { walk(k, d + 1) }
            }
        }
        walk(walkRoot, 0)
        return (out, winR, composerY)
    }

    func pickBestOptionNode(_ nodes: [QNode], _ winR: CGRect, _ composerY: CGFloat, needles: [String]) -> QNode? {
        let cleanNeedles = needles.map { normText($0) }.filter { $0.count >= 3 }
        if cleanNeedles.isEmpty { return nil }
        var best: QNode? = nil
        var bestScore: Double = -1e9
        let minContentX = winR.minX + 120
        for n in nodes {
            if n.rect.width > winR.width * 0.92 && n.rect.height > winR.height * 0.65 { continue }
            if n.rect.minY > composerY + 18 { continue }
            if n.text.isEmpty || n.text.count > 680 { continue }
            var matched = false
            var matchQuality: Double = 0
            for nd in cleanNeedles {
                let shortNd = String(nd.prefix(48))
                if n.text == nd || n.ownText == nd {
                    matched = true
                    matchQuality = max(matchQuality, 120)
                } else if n.text.contains(shortNd) {
                    matched = true
                    matchQuality = max(matchQuality, 90)
                } else if shortNd.count >= 18 && n.text.contains(String(shortNd.prefix(24))) {
                    matched = true
                    matchQuality = max(matchQuality, 65)
                }
            }
            if !matched { continue }
            var score = matchQuality
            if n.role == "AXButton" || n.role == "AXRadioButton" || n.role == "AXCheckBox" {
                score += 45
            } else if n.role == "AXGroup" || n.role == "AXRow" || n.role == "AXCell" {
                score += 22
            } else if n.role == "AXStaticText" {
                score += 12
            }
            if n.rect.minX >= minContentX { score += 20 }
            // Strongly prefer matches sitting lower in the viewport (inside the bottom ask_question card above the composer!)
            let yRatio = Double(max(0, min(1, (n.rect.midY - winR.minY) / max(1, composerY - winR.minY))))
            score += yRatio * 60.0
            // Prefer tighter bounding boxes so we click the exact option button, not an outer wrapper
            let area = Double(n.rect.width * n.rect.height)
            score -= min(40.0, area / 25000.0)
            if score > bestScore {
                bestScore = score
                best = n
            }
        }
        return best
    }

    func pickActionButton(_ nodes: [QNode], _ winR: CGRect, _ composerY: CGFloat, names: [String]) -> QNode? {
        let targets = names.map { normText($0) }
        var best: QNode? = nil
        var bestScore: Double = -1e9
        let maxActionY = max(composerY + 54, winR.maxY - 6)
        for n in nodes {
            let isButton = (n.role == "AXButton")
            let isClickableFallback = (n.role == "AXLink" || n.role == "AXGroup")
            if !isButton && !isClickableFallback { continue }
            if n.rect.minY > maxActionY || n.rect.minY < winR.minY + 40 { continue }
            if n.rect.width > 280 || n.rect.height > 76 { continue }
            let txt = n.ownText.isEmpty ? n.text : n.ownText
            if txt.isEmpty || txt.count > 44 { continue }
            var hit = false
            var exactBonus: Double = 0
            for t in targets {
                if txt == t {
                    hit = true
                    exactBonus = max(exactBonus, 32.0)
                    break
                } else if txt.hasPrefix(t + " ") || txt.hasPrefix(t + "(") || txt.hasPrefix(t + "↵") || txt == "\(t) ↵" {
                    hit = true
                    exactBonus = max(exactBonus, 20.0)
                    break
                } else if txt.contains(t) && txt.count <= t.count + 12 {
                    hit = true
                    exactBonus = max(exactBonus, 8.0)
                    break
                }
            }
            if !hit { continue }
            var score: Double = (n.enabled ? 80.0 : 20.0) + exactBonus
            score += isButton ? 45.0 : 10.0
            let yRatio = Double(max(0, min(1, (n.rect.midY - winR.minY) / max(1, maxActionY - winR.minY))))
            score += yRatio * 70.0
            if n.rect.minX >= winR.minX + 140 { score += 20.0 }
            if score > bestScore {
                bestScore = score
                best = n
            }
        }
        return best
    }

    func clickNode(_ n: QNode, forceClick: Bool = false) {
        if !forceClick {
            if n.role == "AXTextField" || n.role == "AXTextArea" {
                _ = AXUIElementPerformAction(n.el, "AXScrollToVisible" as CFString)
                if AXUIElementSetAttributeValue(n.el, kAXFocusedAttribute as CFString, kCFBooleanTrue) == .success {
                    return
                }
            } else {
                let targetEl = resolveClickableAncestor(n.el)
                if axPressElement(targetEl) {
                    return
                }
            }
        }
        _ = AXUIElementPerformAction(n.el, "AXScrollToVisible" as CFString)
        let r = elemRect(n.el) ?? n.rect
        let pt = CGPoint(x: r.midX, y: r.midY)
        ensureAppActive(app, axApp, appName, mainWin: mainWin, targetPoint: pt)
        postClick(pt)
    }

    func setClipboard(_ text: String) {
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(text, forType: .string)
    }

    func waitForQuestionNodes(_ win: AXUIElement, needles: [String], maxPolls: Int) -> ([QNode], CGRect, CGFloat) {
        var latest = collectQNodes(win)
        for p in 0..<maxPolls {
            let (ns, wr, cy) = latest
            if pickActionButton(ns, wr, cy, names: ["submit", "next", "skip"]) != nil
                || (!needles.isEmpty && pickBestOptionNode(ns, wr, cy, needles: needles) != nil)
                || pickBestOptionNode(ns, wr, cy, needles: ["other (write your answer)"]) != nil {
                return latest
            }
            if p + 1 < maxPolls {
                usleep(100_000)
                latest = collectQNodes(win)
            }
        }
        return latest
    }

    func isQuestionCardDismissed(_ win: AXUIElement, actionNames: [String], optionNeedles: [String]) -> (Bool, QNode?) {
        let (ns, wr, cy) = collectQNodes(win)
        let stillBtn = pickActionButton(ns, wr, cy, names: actionNames)
        if stillBtn == nil {
            return (true, nil)
        }
        if !optionNeedles.isEmpty && pickBestOptionNode(ns, wr, cy, needles: optionNeedles) == nil {
            // Option text disappeared (e.g., multi-question card advanced to next question or dismissed)
            return (true, stillBtn)
        }
        return (false, stillBtn)
    }

    let skipNames = ["skip", "skip question", "skip all", "dismiss", "cancel", "decline"]
    var anyMatched = false
    var submitVerified = true
    var submitFailReason = ""
    for (qIdx, item) in qaList.enumerated() {
        let isLastQ = (qIdx == qaList.count - 1)
        let skipped = (item["skipped"] as? Bool) ?? false
        let qPromptText = ((item["question"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let optHints = (item["option_hints"] as? [String]) ?? []
        let otherText = ((item["other_text"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let selRaw = (item["selected_options"] as? [String]) ?? []
        let selLabels = (item["selected_labels"] as? [String]) ?? []
        let allSelectedNeedles: [String] = (selLabels + selRaw).filter { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }

        let (nodes1, winR1, compY1) = waitForQuestionNodes(
            mainWin,
            needles: allSelectedNeedles.isEmpty ? optHints : allSelectedNeedles,
            maxPolls: (qIdx == 0 && didSwitch) ? 8 : 2
        )
        if skipped {
            if let skipBtn = pickActionButton(nodes1, winR1, compY1, names: skipNames) {
                clickNode(skipBtn)
                anyMatched = true
                usleep(240_000)
                let (afterSkipNodes, afterSkipWinR, afterSkipCompY) = collectQNodes(mainWin)
                if let stillSkip = pickActionButton(afterSkipNodes, afterSkipWinR, afterSkipCompY, names: skipNames) {
                    // AXPress on Skip didn't register in Chromium — retry with real micro-click!
                    clickNode(stillSkip, forceClick: true)
                    usleep(240_000)
                }
                if isLastQ {
                    let (afterSkipNodes2, afterSkipWinR2, afterSkipCompY2) = collectQNodes(mainWin)
                    if let submitStill = pickActionButton(afterSkipNodes2, afterSkipWinR2, afterSkipCompY2, names: ["submit"]), submitStill.enabled {
                        clickNode(submitStill)
                        usleep(220_000)
                        let (gone, stillBtn2) = isQuestionCardDismissed(mainWin, actionNames: ["submit"], optionNeedles: optHints)
                        if !gone, let sb = stillBtn2, sb.enabled {
                            clickNode(sb, forceClick: true)
                            usleep(220_000)
                        }
                    }
                }
                continue
            }
            // Fallback 1: Verify the question widget is actually visible on screen (Submit/Next/Other/question match)
            var widgetNeedles: [String] = []
            if qPromptText.count >= 8 { widgetNeedles.append(qPromptText) }
            for h in optHints.prefix(3) where h.count >= 4 { widgetNeedles.append(h) }
            let submitVisible = pickActionButton(nodes1, winR1, compY1, names: ["submit", "next"])
            let otherVisible = pickBestOptionNode(nodes1, winR1, compY1, needles: ["other (write your answer)", "other"])
            let qTextVisible = !widgetNeedles.isEmpty ? pickBestOptionNode(nodes1, winR1, compY1, needles: widgetNeedles) : nil
            let widgetAnchor = submitVisible ?? otherVisible ?? qTextVisible
            if let anchor = widgetAnchor {
                // Try Escape first to dismiss cleanly
                let focusPt = CGPoint(x: anchor.rect.midX, y: anchor.rect.midY)
                ensureAppActive(app, axApp, appName, mainWin: mainWin, targetPoint: focusPt)
                postEscape()
                usleep(260_000)
                let (afterEscNodes, afterEscWinR, afterEscCompY) = collectQNodes(mainWin)
                let stillSubmit = pickActionButton(afterEscNodes, afterEscWinR, afterEscCompY, names: ["submit", "next"])
                let stillOther = pickBestOptionNode(afterEscNodes, afterEscWinR, afterEscCompY, needles: ["other (write your answer)", "other"])
                if stillSubmit == nil && stillOther == nil {
                    anyMatched = true
                    continue
                }
                // Fallback 2: Widget ignored Escape — answer "Skip" via Other + Submit so the agent unblocks immediately!
                if let otherNode = stillOther ?? otherVisible {
                    clickNode(otherNode, forceClick: true)
                    anyMatched = true
                    usleep(180_000)
                    setClipboard("Skip")
                    let (afterOtherNodes, afterOtherWinR, afterOtherCompY) = collectQNodes(mainWin)
                    let customInput = afterOtherNodes
                        .filter { ($0.role == "AXTextField" || $0.role == "AXTextArea") && $0.ownText != "message input" && $0.rect.maxY <= afterOtherCompY + 24 && $0.rect.minY >= afterOtherWinR.minY + 100 }
                        .max(by: { $0.rect.midY < $1.rect.midY })
                    if let ci = customInput {
                        clickNode(ci, forceClick: true)
                        usleep(90_000)
                    }
                    postCmdV()
                    usleep(160_000)
                    let (subNodes, subWinR, subCompY) = collectQNodes(mainWin)
                    let subActionNames = isLastQ ? ["submit"] : ["next", "submit"]
                    if let actBtn = pickActionButton(subNodes, subWinR, subCompY, names: subActionNames) {
                        clickNode(actBtn, forceClick: true)
                        usleep(240_000)
                    } else {
                        postReturn()
                        usleep(240_000)
                    }
                    continue
                }
            }
            restoreCursor()
            print("QUESTION_WIDGET_NOT_FOUND")
            exit(0)
        }

        // Helper to click every chosen option (first via cursor-free AXPress; fallback to atomic micro-click if Chromium ignores AXPress!)
        let optCount = max(selRaw.count, selLabels.count)
        func clickSelectedOptions(forceClick: Bool, initialNodes: ([QNode], CGRect, CGFloat)? = nil) -> Bool {
            var hitAny = false
            for oi in 0..<optCount {
                var needles: [String] = []
                if oi < selLabels.count && !selLabels[oi].isEmpty { needles.append(selLabels[oi]) }
                if oi < selRaw.count && !selRaw[oi].isEmpty { needles.append(selRaw[oi]) }
                let (curNodes, curWinR, curCompY) = (oi == 0 && initialNodes != nil) ? initialNodes! : collectQNodes(mainWin)
                if let optNode = pickBestOptionNode(curNodes, curWinR, curCompY, needles: needles) {
                    clickNode(optNode, forceClick: forceClick)
                    hitAny = true
                    usleep(forceClick ? 160_000 : 120_000)
                }
            }
            return hitAny
        }

        // 1. Click each chosen option (AXPress first)
        if clickSelectedOptions(forceClick: false, initialNodes: (nodes1, winR1, compY1)) {
            anyMatched = true
        }

        // 2. Handle "Other (write your answer)" custom input
        func fillOtherInput(forceClick: Bool) -> Bool {
            let (curNodes, curWinR, curCompY) = collectQNodes(mainWin)
            guard let otherNode = pickBestOptionNode(curNodes, curWinR, curCompY, needles: ["other (write your answer)", "other"]) else {
                return false
            }
            clickNode(otherNode, forceClick: forceClick)
            usleep(180_000)
            setClipboard(otherText)
            let (afterNodes, afterWinR, afterCompY) = collectQNodes(mainWin)
            let customInput = afterNodes
                .filter { ($0.role == "AXTextField" || $0.role == "AXTextArea") && $0.ownText != "message input" && $0.rect.maxY <= afterCompY + 12 && $0.rect.minY >= afterWinR.minY + 120 }
                .max(by: { $0.rect.midY < $1.rect.midY })
            if let ci = customInput {
                clickNode(ci, forceClick: forceClick)
                usleep(90_000)
            }
            postCmdV()
            usleep(160_000)
            return true
        }

        if !otherText.isEmpty {
            if fillOtherInput(forceClick: false) {
                anyMatched = true
            }
        }

        if !anyMatched {
            restoreCursor()
            print("QUESTION_WIDGET_NOT_FOUND")
            exit(0)
        }

        // 3. Verify option selection actually enabled Submit/Next; if Chromium ignored AXPress, retry with atomic real click!
        usleep(100_000)
        let actionNames = isLastQ ? ["submit"] : ["next", "submit"]
        var (btnNodes, btnWinR, btnCompY) = collectQNodes(mainWin)
        var actBtn = pickActionButton(btnNodes, btnWinR, btnCompY, names: actionNames)

        if let ab = actBtn, !ab.enabled {
            // Submit is still disabled -> AXPress on the option/Other row was a silent no-op in Chromium/React!
            if optCount > 0 {
                _ = clickSelectedOptions(forceClick: true)
            }
            if !otherText.isEmpty {
                _ = fillOtherInput(forceClick: true)
            }
            usleep(140_000)
            (btnNodes, btnWinR, btnCompY) = collectQNodes(mainWin)
            actBtn = pickActionButton(btnNodes, btnWinR, btnCompY, names: actionNames)
        }

        // 4. Click Submit (or Next) and VERIFY the question card actually dismissed/advanced!
        var stepDismissed = false
        if let ab = actBtn {
            if ab.enabled {
                clickNode(ab)
                for _ in 0..<3 {
                    usleep(110_000)
                    let (gone, _) = isQuestionCardDismissed(mainWin, actionNames: actionNames, optionNeedles: allSelectedNeedles)
                    if gone {
                        stepDismissed = true
                        break
                    }
                }
            }
            if !stepDismissed {
                // Retry: if Submit is still disabled (or option click didn't take), force-click the option first, then force-click Submit!
                var (_, stillBtn) = isQuestionCardDismissed(mainWin, actionNames: actionNames, optionNeedles: allSelectedNeedles)
                if let sb = stillBtn, !sb.enabled {
                    if optCount > 0 {
                        _ = clickSelectedOptions(forceClick: true)
                    }
                    if !otherText.isEmpty {
                        _ = fillOtherInput(forceClick: true)
                    }
                    usleep(140_000)
                    (_, stillBtn) = isQuestionCardDismissed(mainWin, actionNames: actionNames, optionNeedles: allSelectedNeedles)
                }
                if let sb = stillBtn {
                    if sb.enabled {
                        clickNode(sb, forceClick: true)
                        for _ in 0..<4 {
                            usleep(110_000)
                            let (gone, _) = isQuestionCardDismissed(mainWin, actionNames: actionNames, optionNeedles: allSelectedNeedles)
                            if gone {
                                stepDismissed = true
                                break
                            }
                        }
                    } else {
                        submitFailReason = "submit_disabled"
                    }
                } else {
                    stepDismissed = true
                }
            }
            if !stepDismissed {
                // Final fallback: press Return when Submit is enabled (Antigravity's button is "Submit ↵")
                let (goneBeforeRet, stillRetBtn) = isQuestionCardDismissed(mainWin, actionNames: actionNames, optionNeedles: allSelectedNeedles)
                if goneBeforeRet {
                    stepDismissed = true
                } else if let srb = stillRetBtn, srb.enabled {
                    let focusPt = CGPoint(x: srb.rect.midX, y: srb.rect.midY)
                    ensureAppActive(app, axApp, appName, mainWin: mainWin, targetPoint: focusPt)
                    postReturn()
                    for _ in 0..<4 {
                        usleep(110_000)
                        let (goneAfterRet, _) = isQuestionCardDismissed(mainWin, actionNames: actionNames, optionNeedles: allSelectedNeedles)
                        if goneAfterRet {
                            stepDismissed = true
                            break
                        }
                    }
                    if !stepDismissed && submitFailReason.isEmpty {
                        submitFailReason = "still_visible"
                    }
                } else if submitFailReason.isEmpty {
                    submitFailReason = "submit_disabled"
                }
            }
        } else {
            // Fallback: press Return if Submit button label wasn't exposed via AX
            postReturn()
            usleep(260_000)
            let (goneAfterRet, _) = isQuestionCardDismissed(mainWin, actionNames: actionNames, optionNeedles: allSelectedNeedles)
            stepDismissed = goneAfterRet
            if !stepDismissed {
                submitFailReason = "no_submit_button"
            }
        }

        if !stepDismissed {
            submitVerified = false
            break
        }
    }

    restoreCursor()
    if !anyMatched {
        print("QUESTION_WIDGET_NOT_FOUND")
    } else if !submitVerified {
        let suffix = submitFailReason.isEmpty ? "not_dismissed" : submitFailReason
        print("QUESTION_SUBMIT_NOT_CONFIRMED:\(suffix)")
    } else {
        print("QUESTION_ANSWERED")
    }
    exit(0)
}

// Wait for the active conversation's fresh composer to mount & settle after switching chats!
if didSwitch {
    usleep(160_000)
}
var comp: AXUIElement? = nil
for _ in 0..<12 {
    let sc = scanWindow(mainWin)
    if canVerifyActive && !sc.alreadyActive {
        restoreCursor()
        print("WRONG_CHAT_ABORT:\(sc.activeWebUrl)")
        exit(0)
    }
    if let c = sc.composer ?? sc.fallbackTextArea,
       let cr = elemRect(c), cr.width >= 60 && cr.height >= 16 {
        s1 = sc
        comp = c
        break
    }
    usleep(100_000)
}

guard let activeComp = comp else {
    restoreCursor()
    print("NO_COMPOSER")
    exit(0)
}

func composerClickPoint(_ el: AXUIElement) -> CGPoint? {
    guard let r = elemRect(el), r.width >= 10, r.height >= 10 else { return nil }
    return CGPoint(x: min(r.minX + 120, r.midX), y: r.midY)
}

func focusComposerCursorFree(_ el: AXUIElement) {
    _ = AXUIElementPerformAction(el, "AXScrollToVisible" as CFString)
    _ = AXUIElementSetAttributeValue(el, kAXFocusedAttribute as CFString, kCFBooleanTrue)
    if !attrBool(el, kAXFocusedAttribute as String) {
        _ = AXUIElementPerformAction(el, kAXPressAction as CFString)
        usleep(35_000)
        _ = AXUIElementSetAttributeValue(el, kAXFocusedAttribute as CFString, kCFBooleanTrue)
    }
}

// Cursor-free focus first: AXFocused + AXPress focuses the composer with 0px cursor movement!
focusComposerCursorFree(activeComp)
usleep(70_000)

func setClipboardText(_ text: String) {
    let pb = NSPasteboard.general
    pb.clearContents()
    pb.setString(text, forType: .string)
}

func setClipboardImage(_ path: String) -> Bool {
    let url = URL(fileURLWithPath: path)
    let pb = NSPasteboard.general
    pb.clearContents()
    if path.lowercased().hasSuffix(".png"),
       let rawPng = try? Data(contentsOf: url),
       !rawPng.isEmpty {
        pb.setData(rawPng, forType: .png)
        if let img = NSImage(data: rawPng), let tiff = img.tiffRepresentation {
            pb.setData(tiff, forType: .tiff)
        }
        return true
    }
    guard let img = NSImage(contentsOf: url),
          let tiff = img.tiffRepresentation,
          let rep = NSBitmapImageRep(data: tiff),
          let pngData = rep.representation(using: .png, properties: [:]) else {
        return false
    }
    pb.setData(pngData, forType: .png)
    pb.setData(tiff, forType: .tiff)
    return true
}

// 1. Paste each attached image directly into the verified target conversation composer via NSPasteboard + ⌘V!
var pastedImageCount = 0
if !attachPaths.isEmpty {
    for (idx, imgPath) in attachPaths.enumerated() {
        let scImg = scanWindow(mainWin)
        if canVerifyActive && !scImg.alreadyActive {
            restoreCursor()
            print("WRONG_CHAT_ABORT:\(scImg.activeWebUrl)")
            exit(0)
        }
        if idx > 0 {
            focusComposerCursorFree(scImg.composer ?? activeComp)
            usleep(55_000)
        }
        if setClipboardImage(imgPath) {
            usleep(35_000)
            postCmdV()
            pastedImageCount += 1
            usleep(260_000)
        }
    }
    if pastedImageCount == 0 && !hasTextMessage {
        restoreCursor()
        print("IMAGE_PASTE_FAILED")
        exit(0)
    }
}

// 2. Background-first PID-targeted paste & send (zero focus jump, ~80ms early-exit polling up to ~500ms sweet spot),
//    falling back cleanly to focus-and-paste only if the editor doesn't confirm in the background!
var afterPaste = composerText(activeComp)
var pastedLen = 0
var skipFallbackTextPaste = false
if preferBackground && hasTextMessage && attachPaths.isEmpty && !replyTextEnv.isEmpty {
    let bgBeforeVal = composerText(activeComp)
    func isBgFillConfirmed(_ txt: String) -> Bool {
        let trimmed = txt.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { return false }
        if !msgNeedle.isEmpty && trimmed.lowercased().contains(msgNeedle) { return true }
        return txt != bgBeforeVal && trimmed.count > bgBeforeVal.trimmingCharacters(in: .whitespacesAndNewlines).count
    }

    setClipboardText(replyTextEnv)
    usleep(30_000)
    focusComposerCursorFree(activeComp)
    usleep(50_000)
    postCmdVToPid(app.processIdentifier)

    var bgFilled = false
    var bgFillLen = 0
    // Fast ~80ms early-exit polling up to ~480ms ceiling for background paste confirmation
    for _ in 0..<6 {
        usleep(80_000)
        let curTxt = composerText(activeComp)
        if isBgFillConfirmed(curTxt) {
            bgFilled = true
            afterPaste = curTxt
            bgFillLen = curTxt.trimmingCharacters(in: .whitespacesAndNewlines).count
            pastedLen = bgFillLen
            break
        }
    }

    if bgFilled {
        let scBeforeSend = scanWindow(mainWin)
        if canVerifyActive && !scBeforeSend.alreadyActive {
            restoreCursor()
            print("WRONG_CHAT_ABORT:\(scBeforeSend.activeWebUrl)")
            exit(0)
        }
        func didBgSend() -> Bool {
            let curAfter = composerText(activeComp).trimmingCharacters(in: .whitespacesAndNewlines)
            if curAfter.isEmpty { return true }
            if !msgNeedle.isEmpty && !curAfter.lowercased().contains(msgNeedle) { return true }
            if bgFillLen > 0 && curAfter.count * 2 < bgFillLen { return true }
            return false
        }

        // 1st background submit: PID-targeted Return (zero focus jump!)
        postReturnToPid(app.processIdentifier)
        var bgSentOk = false
        for _ in 0..<6 {
            usleep(80_000)
            if didBgSend() {
                bgSentOk = true
                break
            }
        }
        // 2nd background submit: cursor-free AXPress on enabled "Send message" button
        if !bgSentOk {
            let scBtn = scanWindow(mainWin)
            if let sBtn = scBtn.sendButton, attrBool(sBtn, kAXEnabledAttribute as String) {
                _ = axPressElement(sBtn)
                for _ in 0..<4 {
                    usleep(80_000)
                    if didBgSend() {
                        bgSentOk = true
                        break
                    }
                }
            }
        }
        if bgSentOk {
            restoreCursor()
            print(didActivateEditor ? "AUTO_SENT" : "AUTO_SENT_BG")
            exit(0)
        }
        // Text is already pasted cleanly in the composer — skip re-pasting during focus fallback so we never duplicate it!
        skipFallbackTextPaste = true
    }

    // Background pass couldn't confirm within the ~500ms sweet spot -> activate cleanly for focus-and-paste fallback
    ensureAppActive(app, axApp, appName, mainWin: mainWin)
    focusComposerCursorFree(activeComp)
    usleep(60_000)
} else if !didActivateEditor && !app.isActive {
    ensureAppActive(app, axApp, appName, mainWin: mainWin)
    focusComposerCursorFree(activeComp)
    usleep(60_000)
}

// 2b. Focus-and-paste text reply (if present and not already pasted in background) right alongside any attached images
if hasTextMessage && !skipFallbackTextPaste {
    afterPaste = composerText(activeComp)
    if !replyTextEnv.isEmpty {
        setClipboardText(replyTextEnv)
        usleep(30_000)
    }
    let beforeVal = composerText(activeComp)
    func isPasteConfirmed(_ txt: String) -> Bool {
        let trimmed = txt.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { return false }
        if !msgNeedle.isEmpty && trimmed.lowercased().contains(msgNeedle) { return true }
        return txt != beforeVal && trimmed.count > beforeVal.trimmingCharacters(in: .whitespacesAndNewlines).count
    }

    postCmdV()
    usleep(190_000)
    afterPaste = composerText(activeComp)

    if !isPasteConfirmed(afterPaste) {
        if let cpt = composerClickPoint(activeComp) {
            ensureAppActive(app, axApp, appName, mainWin: mainWin, targetPoint: cpt)
            postClick(cpt)
            usleep(120_000)
        }
        postCmdV()
        usleep(210_000)
        afterPaste = composerText(activeComp)
    }

    if !isPasteConfirmed(afterPaste) {
        // Fallback via System Events keystroke Cmd+V
        runOsascript("tell application \"System Events\" to keystroke \"v\" using command down")
        usleep(220_000)
        afterPaste = composerText(activeComp)
    }

    if !isPasteConfirmed(afterPaste) {
        restoreCursor()
        print("PASTE_EMPTY")
        exit(0)
    }
    pastedLen = afterPaste.trimmingCharacters(in: .whitespacesAndNewlines).count
}

// 3. When images were attached, wait briefly until Antigravity finishes staging the upload & enables "Send message"
var hadEnabledSendBeforeSubmit = false
if pastedImageCount > 0 {
    for pollIdx in 0..<18 {
        let scReady = scanWindow(mainWin)
        if canVerifyActive && !scReady.alreadyActive {
            restoreCursor()
            print("WRONG_CHAT_ABORT:\(scReady.activeWebUrl)")
            exit(0)
        }
        if let sBtn = scReady.sendButton {
            if attrBool(sBtn, kAXEnabledAttribute as String) {
                hadEnabledSendBeforeSubmit = true
                usleep(120_000)
                break
            }
        } else if pollIdx >= 4 {
            // Editor either queues mid-run without a separate Send button or doesn't expose one via AX
            break
        }
        usleep(100_000)
    }
} else if let sBtn = scanWindow(mainWin).sendButton, attrBool(sBtn, kAXEnabledAttribute as String) {
    hadEnabledSendBeforeSubmit = true
}

func didMessageSend() -> Bool {
    if hasTextMessage {
        let direct = composerText(activeComp).trimmingCharacters(in: .whitespacesAndNewlines)
        if direct.isEmpty { return true }
        if !msgNeedle.isEmpty && !direct.lowercased().contains(msgNeedle) { return true }
        if direct.count * 2 < pastedLen { return true }
        return false
    }
    // Image-only send: confirmed as soon as the enabled "Send message" button clears/disables on submit
    let scNow = scanWindow(mainWin)
    if let sBtn = scNow.sendButton {
        return !attrBool(sBtn, kAXEnabledAttribute as String)
    }
    return true
}

// 1st submit attempt: clean Return key (isolated privateState — never polluted by Shift/Cmd!)
postReturn()
var sentOk = false
for _ in 0..<6 {
    usleep(105_000)
    if didMessageSend() {
        sentOk = true
        break
    }
}

// 2nd submit attempt: try cursor-free AXPress on Antigravity's "Send message" button first, then atomic click only if needed!
if !sentOk {
    let scSend = scanWindow(mainWin)
    if let sBtn = scSend.sendButton, attrBool(sBtn, kAXEnabledAttribute as String) {
        _ = axPressElement(sBtn)
        for _ in 0..<4 {
            usleep(90_000)
            if didMessageSend() {
                sentOk = true
                break
            }
        }
        if !sentOk, let spt = elemCenter(sBtn) {
            ensureAppActive(app, axApp, appName, mainWin: mainWin, targetPoint: spt)
            postClick(spt)
            for _ in 0..<6 {
                usleep(100_000)
                if didMessageSend() {
                    sentOk = true
                    break
                }
            }
        }
    }
}

// 3rd submit attempt: cursor-free refocus composer + Return once more
if !sentOk {
    focusComposerCursorFree(activeComp)
    usleep(70_000)
    postReturn()
    for _ in 0..<5 {
        usleep(100_000)
        if didMessageSend() {
            sentOk = true
            break
        }
    }
}

restoreCursor()
if sentOk {
    print("AUTO_SENT")
} else {
    print("SUBMIT_NOT_CONFIRMED")
}
'''


def _find_precompiled_ax_dispatch_binary(*, include_installed_apps: bool = True) -> Path | None:
    """Locate a pre-compiled SpareMonitorAXDispatch binary before ever falling back to swiftc."""
    candidates: list[Path] = []
    env_override = (os.environ.get("SPAREMONITOR_AX_BIN") or "").strip()
    if env_override:
        candidates.append(Path(env_override).expanduser())

    here = Path(__file__).resolve()
    # Inside SpareMonitor.app/Contents/Resources/runtime/mindboard/dispatch.py -> Contents/MacOS/SpareMonitorAXDispatch
    if len(here.parents) >= 4:
        candidates.append(here.parents[3] / "MacOS" / "SpareMonitorAXDispatch")
    # Adjacent to runtime root (e.g. bundled runtime dir)
    candidates.append(here.parent.parent / "SpareMonitorAXDispatch")
    if include_installed_apps:
        # Installed macOS app locations (fallback when swiftc is unavailable in dev checkouts)
        candidates.append(Path("/Applications/SpareMonitor.app/Contents/MacOS/SpareMonitorAXDispatch"))
        candidates.append(Path.home() / "Applications" / "SpareMonitor.app" / "Contents" / "MacOS" / "SpareMonitorAXDispatch")

    for cand in candidates:
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                return cand
        except OSError:
            continue
    return None


def _has_xcode_clt() -> bool:
    try:
        res = subprocess.run(
            ["/usr/bin/xcode-select", "-p"],
            capture_output=True,
            timeout=2.0,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def _ensure_ax_dispatch_binary() -> Path | None:
    """Return pre-compiled SpareMonitorAXDispatch binary, or compile once into ~/.cache/mindboard/ (<180ms runtime)."""
    # 1. Explicit env override or sibling binary inside the running .app bundle always wins (zero-swiftc path for end users)
    bundled = _find_precompiled_ax_dispatch_binary(include_installed_apps=False)
    if bundled is not None:
        return bundled
    # 2. In a dev checkout, prefer the source-hashed cached/compiled binary so live edits take effect immediately
    src_hash = hashlib.sha256(_SWIFT_AX_DISPATCH_SRC.encode("utf-8")).hexdigest()[:10]
    bin_path = _AX_BIN_CACHE_DIR / f"ax_dispatch_{src_hash}"
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        return bin_path
    swiftc = shutil.which("swiftc")
    can_compile = bool(swiftc and not (swiftc == "/usr/bin/swiftc" and not _has_xcode_clt()))
    if can_compile and swiftc:
        with _ax_compile_lock:
            if bin_path.is_file() and os.access(bin_path, os.X_OK):
                return bin_path
            try:
                _AX_BIN_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                src_path = _AX_BIN_CACHE_DIR / f"ax_dispatch_{src_hash}.swift"
                tmp_bin = _AX_BIN_CACHE_DIR / f"ax_dispatch_{src_hash}.tmp"
                src_path.write_text(_SWIFT_AX_DISPATCH_SRC, encoding="utf-8")
                proc = subprocess.run(
                    [swiftc, "-O", str(src_path), "-o", str(tmp_bin)],
                    capture_output=True,
                    text=True,
                    timeout=25.0,
                    check=False,
                )
                if proc.returncode == 0 and tmp_bin.is_file():
                    os.chmod(tmp_bin, 0o755)
                    os.replace(tmp_bin, bin_path)
                    return bin_path
            except Exception:
                pass
    # 3. Fallback to installed SpareMonitor.app binary if swiftc is unavailable or compilation failed
    return _find_precompiled_ax_dispatch_binary(include_installed_apps=True)


def is_accessibility_trusted() -> bool:
    """Return True if this server process has macOS Accessibility trust (zero-cost ctypes check)."""
    try:
        import ctypes
        lib = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        lib.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(lib.AXIsProcessTrusted())
    except Exception:
        return False


def _log_dispatch_event(entry: str) -> None:
    try:
        logs_dir = Path.home() / ".mindboard" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(logs_dir, 0o700)
        except OSError:
            pass
        log_path = logs_dir / "dispatch.log"
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.chmod(log_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {entry}\n")
    except Exception:
        pass


def _dispatch_macos_gui(
    adapter: EditorAdapter,
    *,
    message: str,
    image_paths: list[str] | None = None,
    session_id: str = "",
    repo_root: str = "",
    chat_title: str,
    raw_title: str,
    auto_submit: bool = True,
    open_chat_in_env: bool = False,
    new_chat: bool = False,
) -> dict[str, Any]:
    """Copy reply + any dropped images cleanly, switch to exact conversation by session_id/title & submit reliably."""
    t0 = time.time()
    clean_imgs = [str(Path(p).resolve()) for p in (image_paths or []) if p and Path(p).is_file()]
    if message:
        copied = _copy_to_clipboard(message)
    elif len(clean_imgs) == 1:
        copied = _copy_image_file_to_clipboard(clean_imgs[0])
    else:
        copied = False

    app_name = adapter.app_name
    if not app_name:
        return {"ok": False, "error": f"No macOS application configured for {adapter.display_name}."}

    exact_title = ""
    project_id = ""
    if not new_chat and adapter.id == "antigravity" and session_id:
        exact_title, project_id = _lookup_antigravity_conversation_meta(session_id)
    repo_name = Path(repo_root).name if repo_root else ""

    tokens = [] if new_chat else _extract_match_tokens(exact_title or chat_title, raw_title)
    token_csv = ",".join(tokens)
    auto_flag = "5" if new_chat else ("1" if auto_submit else "0")
    first_line = next((ln.strip() for ln in message.splitlines() if ln.strip()), "")
    msg_needle = first_line[:28]

    out = ""
    ax_bin = _ensure_ax_dispatch_binary()
    if ax_bin:
        try:
            env = dict(os.environ)
            env["MINDBOARD_REPLY_TEXT"] = message
            if open_chat_in_env:
                env["MINDBOARD_KEEP_EDITOR_FOCUS"] = "1"
            if clean_imgs:
                env["MINDBOARD_ATTACH_PATHS"] = json.dumps(clean_imgs, ensure_ascii=False)
            proc = subprocess.run(
                [str(ax_bin), app_name, session_id or "", exact_title, project_id, repo_name, token_csv, auto_flag, msg_needle],
                capture_output=True,
                text=True,
                env=env,
                timeout=18.0 if clean_imgs else 12.0,
            )
            out = (proc.stdout or "").strip()
            if not out and proc.stderr:
                out = f"ERR:{proc.stderr.strip()[:120]}"
        except subprocess.TimeoutExpired:
            out = "TIMEOUT"
        except Exception as exc:
            out = f"ERR:{exc}"
    else:
        # Ultra-light fallback without `entire contents` if swiftc is unavailable
        try:
            subprocess.run(
                ["osascript", "-e", f'tell application "{app_name}" to activate'],
                capture_output=True,
                timeout=2.0,
                check=False,
            )
            out = "FOCUSED_ONLY"
        except Exception as exc:
            out = f"ERR:{exc}"

    elapsed_ms = int((time.time() - t0) * 1000)
    display_target = exact_title or chat_title or adapter.display_name
    _log_dispatch_event(
        f"agent={adapter.id} sid={session_id[:12]} target={display_target!r} imgs={len(clean_imgs)} ax_trusted={is_accessibility_trusted()} out={out!r} ms={elapsed_ms}"
    )

    is_auto_sent = out in ("AUTO_SENT", "AUTO_SENT_BG")
    sent_in_background = out == "AUTO_SENT_BG"
    job = DispatchJob(
        job_id=f"disp-{uuid.uuid4().hex[:8]}",
        agent=adapter.id,
        session_id=session_id,
        chat_title=display_target,
        status="done" if is_auto_sent else "error",
        mode="auto_sent" if is_auto_sent else "clipboard_focused",
        started_at=t0,
        finished_at=time.time(),
        detail=out,
    )
    _record_job(job)

    if is_auto_sent:
        if open_chat_in_env and app_name:
            try:
                subprocess.run(
                    ["osascript", "-e", f'tell application "{app_name}" to activate'],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                    check=False,
                )
            except Exception:
                pass
        img_note = (
            ""
            if not clean_imgs
            else (
                " with 1 image"
                if len(clean_imgs) == 1
                else f" with {len(clean_imgs)} images"
            )
        )
        return {
            "ok": True,
            "mode": "auto_sent",
            "background": sent_in_background,
            "agent": adapter.id,
            "display_name": adapter.display_name,
            "copied": copied,
            "attached_images": len(clean_imgs),
            "opened_chat_in_env": bool(open_chat_in_env),
            "reply": (
                f"Opened \"{display_target}\" in {adapter.display_name} — receive your flowchart right in chat ✓"
                if open_chat_in_env
                else f"Sent{img_note} directly into {adapter.display_name} (\"{display_target}\") ✓ — SpareMonitor will pop the new reply as soon as it lands."
            ),
        }

    # Ensure fallback clipboard carries a clean payload for manual ⌘V if auto-send did not complete
    if clean_imgs:
        if not message and len(clean_imgs) == 1:
            copied = _copy_image_file_to_clipboard(clean_imgs[0])
        else:
            fallback_clip = "\n".join([*( [message] if message else [] ), *clean_imgs])
            copied = _copy_to_clipboard(fallback_clip)

    if out == "SUBMIT_NOT_CONFIRMED":
        return {
            "ok": True,
            "mode": "clipboard_focused",
            "agent": adapter.id,
            "display_name": adapter.display_name,
            "copied": copied,
            "attached_images": len(clean_imgs),
            "reply": f"Pasted into \"{display_target}\" in {adapter.display_name}, but submit was not confirmed — press ↵ to send.",
        }

    if out == "NEEDS_CHAT_SELECT" or out.startswith("WRONG_CHAT_ABORT"):
        return {
            "ok": True,
            "mode": "clipboard_focused",
            "agent": adapter.id,
            "display_name": adapter.display_name,
            "copied": copied,
            "attached_images": len(clean_imgs),
            "reply": (
                f"Did not auto-send (safety guard prevented sending into the wrong chat). "
                f"Click \"{display_target}\" in {adapter.display_name} and press ⌘V ↵."
            ),
        }

    needs_ax = "NOT_TRUSTED" in out or out.startswith("AX_FALLBACK:") or "not allowed assistive access" in out.lower()
    hint = (
        f"Focused {adapter.display_name} + copied your reply (press ⌘V ↵). Grant Accessibility to SpareMonitor.app in System Settings → Privacy & Security → Accessibility for 1-click Auto-Send."
        if needs_ax
        else f"Focused {adapter.display_name} + copied your reply — press ⌘V ↵ to send ({out})."
    )
    return {
        "ok": True,
        "mode": "clipboard_focused",
        "agent": adapter.id,
        "display_name": adapter.display_name,
        "copied": copied,
        "attached_images": len(clean_imgs),
        "needs_accessibility": needs_ax,
        "reply": hint,
    }


def dispatch_chat_reply(
    *,
    agent: str,
    message: str,
    image_paths: list[str] | None = None,
    session_id: str = "",
    chat_title: str = "",
    raw_title: str = "",
    repo_root: str = "",
    auto_submit: bool = True,
    open_chat_in_env: bool = False,
    on_complete: Any = None,
) -> dict[str, Any]:
    """Route a founder reply (and any attached images) from SpareMonitor to the right AI editor or CLI session."""
    msg = (message or "").strip()
    clean_imgs = [str(Path(p).resolve()) for p in (image_paths or []) if p and Path(p).is_file()]
    if not msg and not clean_imgs:
        return {"ok": False, "error": "Enter a message or attach an image."}

    key = (agent or "").strip().lower()
    adapter = EDITOR_ADAPTERS.get(key)
    if not adapter:
        # Unknown editor: still copy cleanly so user never loses their prompt
        if not msg and len(clean_imgs) == 1:
            _copy_image_file_to_clipboard(clean_imgs[0])
        else:
            _copy_to_clipboard("\n".join([*( [msg] if msg else [] ), *clean_imgs]))
        return {
            "ok": True,
            "mode": "clipboard_focused",
            "agent": key or "unknown",
            "display_name": key or "AI Editor",
            "copied": True,
            "attached_images": len(clean_imgs),
            "reply": f"Copied your reply to clipboard — paste into {key or 'your AI editor'} (⌘V ↵).",
        }

    if adapter.id == "claude":
        return _dispatch_claude_resume(
            session_id=session_id,
            message=msg,
            image_paths=clean_imgs,
            repo_root=repo_root,
            chat_title=chat_title,
            on_complete=on_complete,
        )

    if adapter.id == "codex":
        if shutil.which("codex"):
            return _dispatch_codex_resume(
                session_id=session_id,
                message=msg,
                image_paths=clean_imgs,
                repo_root=repo_root,
                chat_title=chat_title,
                on_complete=on_complete,
            )
        clip_txt = "\n".join([*( [msg] if msg else [] ), *clean_imgs])
        _copy_to_clipboard(clip_txt)
        return {
            "ok": True,
            "mode": "clipboard_focused",
            "agent": "codex",
            "display_name": "Codex CLI",
            "copied": True,
            "attached_images": len(clean_imgs),
            "reply": "Copied your reply — paste into your active Codex CLI session (⌘V ↵).",
        }

    if adapter.id == "devin" and session_id and _resolve_devin_bin():
        return _dispatch_devin_resume(
            session_id=session_id,
            message=msg,
            image_paths=clean_imgs,
            repo_root=repo_root,
            chat_title=chat_title,
            on_complete=on_complete,
        )

    return _dispatch_macos_gui(
        adapter,
        message=msg,
        image_paths=clean_imgs,
        session_id=session_id,
        repo_root=repo_root,
        chat_title=chat_title,
        raw_title=raw_title,
        auto_submit=auto_submit,
        open_chat_in_env=open_chat_in_env,
    )


def dispatch_new_chat(
    *,
    agent: str = "antigravity",
    message: str,
    image_paths: list[str] | None = None,
    repo_root: str = "",
    auto_submit: bool = True,
    on_complete: Any = None,
) -> dict[str, Any]:
    """Launch a brand-new AI chat directly from SpareMonitor (text + optional images) without stealing focus."""
    msg = (message or "").strip()
    clean_imgs = [str(Path(p).resolve()) for p in (image_paths or []) if p and Path(p).is_file()]
    if not msg and not clean_imgs:
        return {"ok": False, "error": "Enter a message or attach an image."}

    key = (agent or "antigravity").strip().lower()
    adapter = EDITOR_ADAPTERS.get(key) or EDITOR_ADAPTERS["antigravity"]
    title_seed = (msg.splitlines()[0].strip()[:56] if msg else "New chat") or "New chat"

    if adapter.id == "claude":
        return _dispatch_claude_resume(
            session_id="",
            message=msg,
            image_paths=clean_imgs,
            repo_root=repo_root,
            chat_title=title_seed,
            on_complete=on_complete,
        )

    if adapter.id == "codex" and shutil.which("codex"):
        return _dispatch_codex_resume(
            session_id="",
            message=msg,
            image_paths=clean_imgs,
            repo_root=repo_root,
            chat_title=title_seed,
            on_complete=on_complete,
        )

    if adapter.id == "antigravity" and not clean_imgs and msg:
        created = _try_antigravity_create_conversation(
            prev_session_id="",
            title=title_seed,
            handoff_prompt=msg,
        )
        if created:
            return {
                "ok": True,
                "mode": "agy_api",
                "agent": "antigravity",
                "display_name": adapter.display_name,
                "conversation_id": created["conversation_id"],
                "attached_images": 0,
                "reply": f"Started new Antigravity chat \"{created['title']}\" ✓",
            }

    if adapter.id == "devin" and session_id and _resolve_devin_bin():
        return _dispatch_devin_resume(
            session_id=session_id,
            message=msg,
            image_paths=clean_imgs,
            repo_root=repo_root,
            chat_title=chat_title,
            on_complete=on_complete,
        )

    return _dispatch_macos_gui(
        adapter,
        message=msg,
        image_paths=clean_imgs,
        session_id="",
        repo_root=repo_root,
        chat_title=title_seed,
        raw_title="",
        auto_submit=auto_submit,
        open_chat_in_env=False,
        new_chat=True,
    )


def _activate_macos_app(app_name: str) -> bool:
    """Bring a macOS application to the foreground cleanly (open -a first, osascript fallback)."""
    clean = (app_name or "").strip().replace("\\", "").replace('"', "")
    if not clean:
        return False
    # `open -a` raises & unminimizes macOS windows reliably on macOS 14-26 without AppleEvents TCC blocks
    try:
        proc_open = subprocess.run(
            ["/usr/bin/open", "-a", clean],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        if proc_open.returncode == 0:
            return True
    except Exception:
        pass
    try:
        proc = subprocess.run(
            ["osascript", "-e", f'tell application "{clean}" to activate'],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _pick_running_cli_host_app() -> str:
    """Find the active terminal/editor host app for CLI agents (Claude Code / Codex)."""
    candidates = ("Ghostty", "Warp", "iTerm2", "Terminal", "Cursor", "Visual Studio Code", "Antigravity")
    try:
        proc = subprocess.run(
            ["osascript", "-e", 'tell application "System Events" to get name of every process whose background only is false'],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        running = {p.strip().lower(): p.strip() for p in (proc.stdout or "").split(",") if p.strip()}
        for cand in candidates:
            if cand.lower() in running:
                return running[cand.lower()]
    except Exception:
        pass
    return "Terminal"


def focus_chat_in_editor(
    *,
    agent: str,
    session_id: str = "",
    chat_title: str = "",
    raw_title: str = "",
    repo_root: str = "",
) -> dict[str, Any]:
    """Jump straight to the active chat window in the user's code editor without pasting or sending anything."""
    key = (agent or "").strip().lower()
    if "antigravity" in key or key == "agy":
        key = "antigravity"
    elif "claude" in key or "anthropic" in key:
        key = "claude"
    elif "cursor" in key:
        key = "cursor"
    elif "devin" in key or "cognition" in key:
        key = "devin"
    elif "windsurf" in key:
        key = "windsurf"
    elif "vscode" in key or "vs code" in key or "visual studio code" in key:
        key = "vscode"
    elif "codex" in key or "openai" in key:
        key = "codex"

    adapter = EDITOR_ADAPTERS.get(key)
    display_name = adapter.display_name if adapter else (agent or "Code Editor")

    # CLI agents (Claude Code / Codex): focus the running terminal or host editor cleanly
    if key in ("claude", "codex") or (adapter and not adapter.app_name):
        host_app = _pick_running_cli_host_app()
        ok_act = _activate_macos_app(host_app)
        return {
            "ok": ok_act,
            "mode": "focused_cli_host",
            "agent": key or "claude",
            "display_name": display_name,
            "app_name": host_app,
            "reply": f"Jumped to {display_name} ({host_app})",
        }

    app_name = adapter.app_name if adapter else "Antigravity"
    exact_title = ""
    project_id = ""
    if key == "antigravity" and session_id:
        exact_title, project_id = _lookup_antigravity_conversation_meta(session_id)
    repo_name = Path(repo_root).name if repo_root else ""
    tokens = _extract_match_tokens(exact_title or chat_title, raw_title)
    token_csv = ",".join(tokens)
    display_target = exact_title or chat_title or display_name

    out = ""
    ax_bin = _ensure_ax_dispatch_binary()
    if ax_bin:
        try:
            proc = subprocess.run(
                [str(ax_bin), app_name, session_id or "", exact_title, project_id, repo_name, token_csv, "2", ""],
                capture_output=True,
                text=True,
                timeout=8.0,
            )
            out = (proc.stdout or "").strip()
        except Exception as exc:
            out = f"ERR:{exc}"

    # Always make sure the editor app itself is frontmost so the user lands right in it
    activated = _activate_macos_app(app_name)
    switched = out.startswith("SWITCH_VERIFIED:")
    needs_ax = (
        "NOT_TRUSTED" in out
        or out.startswith("AX_FALLBACK:")
        or "not allowed assistive access" in out.lower()
    )
    ok = switched or activated
    _log_dispatch_event(
        f"focus_chat agent={key or 'antigravity'} app={app_name} sid={(session_id or '')[:12]} "
        f"switched={switched} activated={activated} needs_ax={needs_ax} out={out[:120]!r}"
    )
    if switched:
        reply_msg = f"Jumped to \"{display_target}\" in {display_name}"
    elif needs_ax:
        reply_msg = (
            f"Opened {display_name} — grant Accessibility to SpareMonitor in "
            f"System Settings → Privacy & Security → Accessibility to jump straight to \"{display_target}\"."
        )
    elif out == "NEEDS_CHAT_SELECT" or out.startswith("WRONG_CHAT_ABORT"):
        reply_msg = f"Opened {display_name} — couldn't auto-select \"{display_target}\"."
    else:
        reply_msg = f"Opened {display_name}"
    return {
        "ok": ok,
        "mode": "switched_chat" if switched else "focused_app",
        "switched": switched,
        "needs_accessibility": needs_ax,
        "agent": key or "antigravity",
        "display_name": display_name,
        "target_title": display_target,
        "app_name": app_name,
        "detail": out,
        "reply": reply_msg,
    }


def _format_question_answers_text(answers: list[dict[str, Any]]) -> str:
    """Format structured question answers into a clean fallback / Claude CLI reply string."""
    lines: list[str] = []
    for idx, ans in enumerate(answers, start=1):
        if not isinstance(ans, dict):
            continue
        q = str(ans.get("question") or "").strip()
        skipped = bool(ans.get("skipped"))
        other_txt = str(ans.get("other_text") or "").strip()
        sel_opts = [str(x).strip() for x in (ans.get("selected_options") or []) if str(x).strip()]
        chosen = list(sel_opts)
        if other_txt:
            chosen.append(other_txt)
        if skipped and not chosen:
            ans_str = "Skip"
        else:
            ans_str = "; ".join(chosen)
        if not ans_str:
            continue
        if len(answers) > 1 and q:
            lines.append(f"{idx}. {q}\nAnswer: {ans_str}")
        else:
            lines.append(ans_str)
    return "\n\n".join(lines).strip()


def dispatch_question_answer(
    *,
    agent: str,
    answers: list[dict[str, Any]],
    session_id: str = "",
    chat_title: str = "",
    raw_title: str = "",
    repo_root: str = "",
    on_complete: Any = None,
) -> dict[str, Any]:
    """Answer an agent's active `ask_question` / `AskUserQuestion` widget directly from SpareMonitor."""
    if not isinstance(answers, list) or not answers:
        return {"ok": False, "error": "answers list required."}

    formatted_text = _format_question_answers_text(answers)
    if not formatted_text:
        return {"ok": False, "error": "Select an option, enter an answer, or click Skip."}

    key = (agent or "antigravity").strip().lower()
    adapter = EDITOR_ADAPTERS.get(key) or EDITOR_ADAPTERS["antigravity"]

    if adapter.id == "claude":
        return _dispatch_claude_resume(
            session_id=session_id,
            message=formatted_text,
            repo_root=repo_root,
            chat_title=chat_title,
            on_complete=on_complete,
        )

    t0 = time.time()
    copied = _copy_to_clipboard(formatted_text)
    app_name = adapter.app_name or "Antigravity"

    exact_title = ""
    project_id = ""
    if adapter.id == "antigravity" and session_id:
        exact_title, project_id = _lookup_antigravity_conversation_meta(session_id)
    repo_name = Path(repo_root).name if repo_root else ""
    tokens = _extract_match_tokens(exact_title or chat_title, raw_title)
    token_csv = ",".join(tokens)

    out = ""
    ax_bin = _ensure_ax_dispatch_binary()
    if ax_bin:
        try:
            env = dict(os.environ)
            env["MINDBOARD_QA_JSON"] = json.dumps(answers, ensure_ascii=False)
            proc = subprocess.run(
                [str(ax_bin), app_name, session_id or "", exact_title, project_id, repo_name, token_csv, "3", ""],
                capture_output=True,
                text=True,
                env=env,
                timeout=14.0,
            )
            out = (proc.stdout or "").strip()
            if not out and proc.stderr:
                out = f"ERR:{proc.stderr.strip()[:120]}"
        except subprocess.TimeoutExpired:
            out = "TIMEOUT"
        except Exception as exc:
            out = f"ERR:{exc}"
    else:
        out = "NO_AX_BIN"

    elapsed_ms = int((time.time() - t0) * 1000)
    display_target = exact_title or chat_title or adapter.display_name
    _log_dispatch_event(
        f"qa_answer agent={adapter.id} sid={session_id[:12]} target={display_target!r} out={out!r} ms={elapsed_ms}"
    )

    job = DispatchJob(
        job_id=f"qa-{uuid.uuid4().hex[:8]}",
        agent=adapter.id,
        session_id=session_id,
        chat_title=display_target,
        status="done" if out == "QUESTION_ANSWERED" else "error",
        mode="question_answered" if out == "QUESTION_ANSWERED" else "clipboard_focused",
        started_at=t0,
        finished_at=time.time(),
        detail=out,
    )
    _record_job(job)

    all_skipped = bool(answers) and all(
        isinstance(a, dict)
        and bool(a.get("skipped"))
        and not (a.get("selected_options") or str(a.get("other_text") or "").strip())
        for a in answers
    )

    if out == "QUESTION_ANSWERED":
        return {
            "ok": True,
            "mode": "question_answered",
            "skipped": all_skipped,
            "agent": adapter.id,
            "display_name": adapter.display_name,
            "copied": copied,
            "reply": (
                f"Skipped question directly in {adapter.display_name} (\"{display_target}\") ✓"
                if all_skipped
                else f"Submitted your choice directly in {adapter.display_name} (\"{display_target}\") ✓"
            ),
        }

    if out == "NEEDS_CHAT_SELECT" or out.startswith("WRONG_CHAT_ABORT"):
        return {
            "ok": True,
            "mode": "clipboard_focused",
            "agent": adapter.id,
            "display_name": adapter.display_name,
            "copied": copied,
            "reply": f"Safety guard kept your choice from firing into another chat — click \"{display_target}\" in {adapter.display_name} to select it.",
        }

    if out == "QUESTION_WIDGET_NOT_FOUND":
        return {
            "ok": True,
            "mode": "clipboard_focused",
            "agent": adapter.id,
            "display_name": adapter.display_name,
            "copied": copied,
            "reply": f"Focused \"{display_target}\" in {adapter.display_name} (the question prompt wasn't visible on screen — your choice is copied to clipboard).",
        }

    if out.startswith("QUESTION_SUBMIT_NOT_CONFIRMED"):
        return {
            "ok": True,
            "mode": "clipboard_focused",
            "agent": adapter.id,
            "display_name": adapter.display_name,
            "copied": copied,
            "reply": f"Focused \"{display_target}\" in {adapter.display_name}, but the question card didn't submit — click your choice there (copied to clipboard).",
        }

    needs_ax = "NOT_TRUSTED" in out or out.startswith("AX_FALLBACK:")
    return {
        "ok": True,
        "mode": "clipboard_focused",
        "agent": adapter.id,
        "display_name": adapter.display_name,
        "copied": copied,
        "needs_accessibility": needs_ax,
        "reply": (
            f"Focused {adapter.display_name} + copied your answer — grant Accessibility to SpareMonitor for 1-click question submit."
            if needs_ax
            else f"Focused {adapter.display_name} + copied your answer ({out})."
        ),
    }


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class _CGRect(ctypes.Structure):
    _fields_ = [("origin", _CGPoint), ("size", _CGSize)]


_CG_LOCK = threading.Lock()
_CG_LIBS: tuple[Any, Any] | None = None


def _get_macos_cg_libs() -> tuple[Any, Any] | None:
    """Lazily load and configure CoreGraphics + CoreFoundation ctypes bindings."""
    global _CG_LIBS
    if sys.platform != "darwin":
        return None
    if _CG_LIBS is not None:
        return _CG_LIBS
    with _CG_LOCK:
        if _CG_LIBS is not None:
            return _CG_LIBS
        try:
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

            cg.CGGetActiveDisplayList.argtypes = [
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
            ]
            cg.CGGetActiveDisplayList.restype = ctypes.c_int32
            cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
            cg.CGDisplayBounds.restype = _CGRect

            cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
            cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
            cg.CGRectMakeWithDictionaryRepresentation.argtypes = [ctypes.c_void_p, ctypes.POINTER(_CGRect)]
            cg.CGRectMakeWithDictionaryRepresentation.restype = ctypes.c_bool

            cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
            cf.CFArrayGetCount.restype = ctypes.c_long
            cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
            cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
            cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            cf.CFDictionaryGetValue.restype = ctypes.c_void_p
            cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
            cf.CFStringCreateWithCString.restype = ctypes.c_void_p
            cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
            cf.CFStringGetCString.restype = ctypes.c_bool
            cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p]
            cf.CFNumberGetValue.restype = ctypes.c_bool
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            cf.CFRelease.restype = None

            _CG_LIBS = (cg, cf)
            return _CG_LIBS
        except Exception:
            return None


def _macos_active_display_bounds() -> list[tuple[float, float, float, float]]:
    """Return active macOS display rects `(x, y, w, h)` in CoreGraphics top-left coordinates."""
    libs = _get_macos_cg_libs()
    if not libs:
        return []
    cg, _ = libs
    try:
        max_displays = 16
        dids = (ctypes.c_uint32 * max_displays)()
        count = ctypes.c_uint32(0)
        if cg.CGGetActiveDisplayList(max_displays, dids, ctypes.byref(count)) != 0:
            return []
        out: list[tuple[float, float, float, float]] = []
        for i in range(min(int(count.value), max_displays)):
            r = cg.CGDisplayBounds(dids[i])
            if r.size.width > 0 and r.size.height > 0:
                out.append((float(r.origin.x), float(r.origin.y), float(r.size.width), float(r.size.height)))
        return out
    except Exception:
        return []


def _macos_find_sparemonitor_window_bounds(
    *,
    detached_role: str = "",
    viewport_w: int = 0,
    viewport_h: int = 0,
) -> tuple[float, float, float, float] | None:
    """Return the CoreGraphics bounds `(x, y, w, h)` of the matching on-screen SpareMonitor window."""
    libs = _get_macos_cg_libs()
    if not libs:
        return None
    cg, cf = libs
    k_on_screen = 1 << 0
    k_exclude_desktop = 1 << 4
    k_utf8 = 0x08000100
    k_sint32 = 3

    def mk_cfstr(s: str) -> Any:
        return cf.CFStringCreateWithCString(None, s.encode("utf-8"), k_utf8)

    def cfstr_to_py(ptr: Any) -> str:
        if not ptr:
            return ""
        buf = ctypes.create_string_buffer(512)
        if cf.CFStringGetCString(ptr, buf, 512, k_utf8):
            return buf.value.decode("utf-8", errors="replace")
        return ""

    keys = [mk_cfstr(k) for k in ("kCGWindowOwnerName", "kCGWindowName", "kCGWindowBounds", "kCGWindowLayer")]
    k_owner, k_name, k_bounds, k_layer = keys
    arr = None
    candidates: list[tuple[int, float, tuple[float, float, float, float]]] = []
    role = detached_role.strip().lower()
    try:
        arr = cg.CGWindowListCopyWindowInfo(k_on_screen | k_exclude_desktop, 0)
        if not arr:
            return None
        n = int(cf.CFArrayGetCount(arr))
        for i in range(n):
            d = cf.CFArrayGetValueAtIndex(arr, i)
            if not d:
                continue
            owner = cfstr_to_py(cf.CFDictionaryGetValue(d, k_owner))
            if owner.lower() not in ("sparemonitor", "mindboard"):
                continue
            layer_num = cf.CFDictionaryGetValue(d, k_layer)
            layer = ctypes.c_int32(0)
            if layer_num:
                cf.CFNumberGetValue(layer_num, k_sint32, ctypes.byref(layer))
            if layer.value < 0 or layer.value > 25:
                continue
            b_dict = cf.CFDictionaryGetValue(d, k_bounds)
            rect = _CGRect()
            if not b_dict or not cg.CGRectMakeWithDictionaryRepresentation(b_dict, ctypes.byref(rect)):
                continue
            ww, wh = float(rect.size.width), float(rect.size.height)
            if ww < 200 or wh < 200:
                continue
            name = cfstr_to_py(cf.CFDictionaryGetValue(d, k_name)).strip().lower()
            if role == "browser":
                if name == "sparemonitor browser":
                    name_rank = 0
                elif "browser" in name:
                    name_rank = 1
                else:
                    name_rank = 3
            else:
                if name in ("sparemonitor", "mindboard"):
                    name_rank = 0
                elif any(tok in name for tok in ("browser", "threads", "calendar")):
                    name_rank = 3
                else:
                    name_rank = 1
            size_delta = (
                abs(ww - viewport_w) + abs(wh - viewport_h)
                if viewport_w > 0 and viewport_h > 0
                else -(ww * wh)
            )
            candidates.append((name_rank, size_delta, (float(rect.origin.x), float(rect.origin.y), ww, wh)))
    except Exception:
        return None
    finally:
        if arr:
            cf.CFRelease(arr)
        for k in keys:
            if k:
                cf.CFRelease(k)

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]


def _rect_intersects_any_display(
    x: float,
    y: float,
    w: float,
    h: float,
    displays: list[tuple[float, float, float, float]],
) -> bool:
    for dx, dy, dw, dh in displays:
        if min(x + w, dx + dw) > max(x, dx) and min(y + h, dy + dh) > max(y, dy):
            return True
    return False


def _resolve_capture_rect(
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    native_mac: bool = False,
    detached_role: str = "",
    rel_x: int | None = None,
    rel_y: int | None = None,
    viewport_w: int = 0,
    viewport_h: int = 0,
    screen_y: int | None = None,
    displays: list[tuple[float, float, float, float]] | None = None,
    window_bounds: tuple[float, float, float, float] | None = None,
) -> tuple[int, int, int, int]:
    """Resolve browser/WKWebView coordinates into CoreGraphics top-left display coordinates."""
    iw = max(40, min(5000, int(round(w))))
    ih = max(40, min(5000, int(round(h))))
    ix = int(round(x))
    iy = int(round(y))

    if native_mac and rel_x is not None and rel_y is not None:
        win = (
            window_bounds
            if window_bounds is not None
            else _macos_find_sparemonitor_window_bounds(
                detached_role=detached_role,
                viewport_w=viewport_w,
                viewport_h=viewport_h,
            )
        )
        if win is not None:
            wx, wy, ww, wh = win
            offset_x = int(round((ww - viewport_w) / 2.0)) if viewport_w > 0 and 0 <= (ww - viewport_w) <= 24 else 0
            offset_y = int(round(wh - viewport_h)) if viewport_h > 0 and 0 <= (wh - viewport_h) <= 64 else 0
            ix = int(round(wx + offset_x + rel_x))
            iy = int(round(wy + offset_y + rel_y))

    active_displays = displays if displays is not None else _macos_active_display_bounds()
    if active_displays and not _rect_intersects_any_display(ix, iy, iw, ih, active_displays):
        primary_h = next(
            (dh for dx, dy, _dw, dh in active_displays if abs(dx) < 1.0 and abs(dy) < 1.0),
            active_displays[0][3],
        )
        y_candidates: list[int] = []
        if screen_y is not None and rel_y is not None and viewport_h > 0:
            # Cocoa bottom-left screenY (window bottom) -> CoreGraphics top-left
            y_candidates.append(int(round(primary_h - (screen_y + viewport_h) + rel_y)))
        y_candidates.append(int(round(primary_h - (iy + ih))))
        y_candidates.append(int(round(primary_h - iy)))
        for cand_y in y_candidates:
            if _rect_intersects_any_display(ix, cand_y, iw, ih, active_displays):
                iy = cand_y
                break

    return ix, iy, iw, ih


def copy_png_file_to_clipboard(png_path: str) -> bool:
    """Copy an existing PNG file onto the macOS clipboard so `⌘V` pastes it as an image."""
    p = Path(png_path)
    if not p.is_file():
        return False
    try:
        proc = subprocess.run(
            [
                "osascript",
                "-e",
                "on run argv",
                "-e",
                "set the clipboard to (read (POSIX file (item 1 of argv)) as «class PNGf»)",
                "-e",
                "end run",
                "--",
                str(p),
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def capture_screen_region_to_clipboard(
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    native_mac: bool = False,
    detached_role: str = "",
    rel_x: int | None = None,
    rel_y: int | None = None,
    viewport_w: int = 0,
    viewport_h: int = 0,
    screen_y: int | None = None,
) -> dict[str, Any]:
    """Capture an exact on-screen rectangle natively on macOS straight to the clipboard (PNG).

    Uses macOS `screencapture -x -c -R x,y,w,h` so `<video>`, WebGL, iframes, and
    the iPhone titanium bezel capture pixel-perfectly at Retina resolution for
    immediate `⌘V` pasting into Antigravity, Claude Code, or any chat.
    In native SpareMonitor WKWebView windows on multi-monitor setups (where
    `window.screenX`/`window.screenY` can report Cocoa bottom-up coordinates),
    resolves exact CoreGraphics window bounds via `CGWindowListCopyWindowInfo`.
    """
    ix, iy, iw, ih = _resolve_capture_rect(
        x,
        y,
        w,
        h,
        native_mac=native_mac,
        detached_role=detached_role,
        rel_x=rel_x,
        rel_y=rel_y,
        viewport_w=viewport_w,
        viewport_h=viewport_h,
        screen_y=screen_y,
    )
    region = f"{ix},{iy},{iw},{ih}"
    try:
        proc = subprocess.run(
            ["screencapture", "-x", "-c", "-R", region],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"screencapture exited {proc.returncode}").strip()
            return {"ok": False, "error": err[:220], "region": region}
        return {"ok": True, "region": region}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:220], "region": region}


def _parse_local_antigravity_port(raw_addr: str) -> int | None:
    """Strictly validate that ANTIGRAVITY_LS_ADDRESS is local loopback (`127.0.0.1`/`localhost`/`[::1]`) and return its port."""
    s = str(raw_addr or "").strip()
    if not s or "/" in s or "@" in s or "?" in s or "#" in s:
        return None
    if s.startswith("[::1]:"):
        host, port_s = "::1", s[6:]
    elif ":" in s:
        host, port_s = s.rsplit(":", 1)
    else:
        return None
    if host.strip().lower() not in ("127.0.0.1", "localhost", "::1"):
        return None
    if not port_s.isdigit():
        return None
    port = int(port_s)
    return port if 1024 <= port <= 65535 else None


def _try_antigravity_create_conversation(
    *,
    prev_session_id: str,
    title: str,
    handoff_prompt: str,
) -> dict[str, Any] | None:
    """Use documented local Antigravity ConversationService/CreateConversation if reachable on loopback."""
    ls_port = _parse_local_antigravity_port(os.environ.get("ANTIGRAVITY_LS_ADDRESS", ""))
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if ls_port is None or not csrf:
        return None

    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
    }
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # 1. Try reading projectId & environmentId from the previous conversation so the fresh chat lands in the exact same project!
    project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    env_id = ""
    if prev_session_id:
        try:
            g_req = urllib.request.Request(
                f"http://127.0.0.1:{ls_port}/product.v1.ConversationService/GetConversation",
                data=json.dumps({"conversationId": prev_session_id}).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with opener.open(g_req, timeout=2.5) as gr:
                g_obj = json.loads(gr.read().decode("utf-8", errors="replace"))
            meta = (g_obj.get("conversation") or g_obj).get("metadata") or {}
            if meta.get("projectId"):
                project_id = str(meta["projectId"])
            if meta.get("environmentId"):
                env_id = str(meta["environmentId"])
        except Exception:
            pass

    # 2. Spawn a brand-new fresh Antigravity conversation pre-loaded with the handoff prompt!
    payload: dict[str, Any] = {
        "title": f"Continued: {title}"[:70],
        "prompt": [{"text": handoff_prompt}],
    }
    if project_id:
        payload["projectId"] = project_id
        if env_id:
            payload["environmentId"] = env_id

    try:
        c_req = urllib.request.Request(
            f"http://127.0.0.1:{ls_port}/product.v1.ConversationService/CreateConversation",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with opener.open(c_req, timeout=4.0) as cr:
            c_obj = json.loads(cr.read().decode("utf-8", errors="replace"))
        conv = c_obj.get("conversation") or {}
        cid = str(conv.get("id") or "")
        if cid:
            return {"conversation_id": cid, "title": payload["title"]}
    except Exception:
        return None
    return None


def spawn_fresh_handoff_chat(
    *,
    agent: str,
    prev_session_id: str,
    title: str,
    handoff_prompt: str,
    repo_root: str = "",
    copy_only: bool = False,
) -> dict[str, Any]:
    """Start a brand-new fresh AI chat pre-loaded with the handoff context from last night's thread."""
    copied = _copy_to_clipboard(handoff_prompt)
    if copy_only:
        return {
            "ok": True,
            "mode": "copied",
            "copied": copied,
            "handoff_prompt": handoff_prompt,
            "reply": "Handoff brief copied — open any fresh chat and press ⌘V ↵ to pick right up.",
        }

    ag = (agent or "antigravity").strip().lower()

    # 1. Claude Code: launch a fresh background session in the exact repo with the handoff brief!
    if ag == "claude":
        return _dispatch_claude_resume(
            session_id="",  # empty session_id => fresh Claude Code thread!
            message=handoff_prompt,
            repo_root=repo_root,
            chat_title=f"Continued: {title}",
        )

    # 2. Antigravity: try official documented CreateConversation API first!
    if ag == "antigravity":
        created = _try_antigravity_create_conversation(
            prev_session_id=prev_session_id,
            title=title,
            handoff_prompt=handoff_prompt,
        )
        if created:
            # Also bring Antigravity to front cleanly so the user sees the fresh thread live
            try:
                subprocess.run(
                    ["osascript", "-e", 'tell application "Antigravity" to activate'],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                    check=False,
                )
            except Exception:
                pass
            return {
                "ok": True,
                "mode": "agy_api",
                "conversation_id": created["conversation_id"],
                "copied": copied,
                "reply": f"Started fresh Antigravity chat \"{created['title']}\" with full context from last night ✓",
            }

    # 3. Native macOS New-Chat Bridge (Antigravity / Cursor / Windsurf / VS Code):
    # Activates editor, opens a fresh chat (⌘N in Antigravity), pastes handoff (⌘V), and submits!
    adapter = EDITOR_ADAPTERS.get(ag) or EDITOR_ADAPTERS["antigravity"]
    app_name = adapter.app_name or "Antigravity"
    applescript = r'''
on run argv
    set appName to item 1 of argv
    tell application appName to activate
    delay 0.30
    try
        tell application "System Events"
            tell process appName
                set frontmost to true
                if appName is "Antigravity" then
                    -- Open a brand-new conversation in Antigravity (⌘N)
                    keystroke "n" using command down
                    delay 0.42
                    keystroke "v" using command down
                    delay 0.18
                    key code 36
                    return "NEW_CHAT_SENT"
                end if
            end tell
        end tell
        return "FOCUSED_COPIED"
    on error errMsg number errNum
        return "AX_FALLBACK:" & (errNum as text)
    end try
end run
'''
    try:
        proc = subprocess.run(
            ["osascript", "-", app_name],
            input=applescript,
            capture_output=True,
            text=True,
            timeout=6.0,
        )
        out = (proc.stdout or "").strip()
    except Exception:
        out = "ERR"

    if out == "NEW_CHAT_SENT":
        return {
            "ok": True,
            "mode": "agy_new_chat",
            "copied": copied,
            "reply": f"Opened a brand-new {app_name} chat and pasted your full handoff from \"{title}\" ✓",
        }
    return {
        "ok": True,
        "mode": "copied_focused",
        "copied": copied,
        "reply": f"Focused {app_name} with your full handoff brief on the clipboard — hit ⌘N → ⌘V ↵ to pick right up.",
    }


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_HEX_PREFIX_RE = re.compile(r"^[0-9a-f]{8,}(?:-[0-9a-f]+)*$", re.I)
_AGY_READ_SYNC_LOCK = threading.Lock()
_AGY_READ_QUEUE_LOCK = threading.Lock()
_AGY_READ_PENDING: list[str] = []
_AGY_READ_CALLBACKS: list[Any] = []
_AGY_READ_TIMER: threading.Timer | None = None


def _normalize_antigravity_session_ids(raw_ids: list[str] | tuple[str, ...] | set[str]) -> list[str]:
    """Normalize session/bubble IDs into unique Antigravity conversation ID prefixes (>=8 chars)."""
    full_uuids: list[str] = []
    fallback_prefixes: list[str] = []
    for item in raw_ids or []:
        s = str(item or "").strip().lower()
        if not s:
            continue
        if _UUID_RE.match(s):
            full_uuids.append(s)
            continue
        if s.startswith("chat-"):
            tail = s[5:].strip()
            if len(tail) >= 8 and _HEX_PREFIX_RE.match(tail):
                fallback_prefixes.append(tail)
        elif len(s) >= 8 and _HEX_PREFIX_RE.match(s):
            fallback_prefixes.append(s)

    seen_pfx: set[str] = set()
    out: list[str] = []
    for uid in full_uuids:
        pfx = uid[:12]
        if pfx not in seen_pfx:
            seen_pfx.add(pfx)
            out.append(uid)
    for fb in fallback_prefixes:
        pfx = fb[:8]
        if any(x.startswith(pfx) for x in seen_pfx):
            continue
        if fb[:12] not in seen_pfx:
            seen_pfx.add(fb[:12])
            out.append(fb)
    return out


def sync_antigravity_read_indicators(
    session_ids: list[str] | tuple[str, ...] | set[str],
    *,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Clear Antigravity's unread dots for threads already cleared in SpareMonitor.

    Strictly non-destructive: inspects Antigravity's sidebar read-only first, does nothing
    if Antigravity isn't on screen or none of the threads still have an unread dot, and
    returns Antigravity right back to its previously active chat + restores focus & cursor.
    """
    norm_ids = _normalize_antigravity_session_ids(session_ids)
    if not norm_ids:
        return {"ok": True, "status": "no_targets", "cleared_count": 0, "cleared_ids": []}

    ax_bin = _ensure_ax_dispatch_binary()
    if not ax_bin:
        return {"ok": False, "status": "no_ax_bin", "cleared_count": 0, "cleared_ids": []}

    t0 = time.time()
    csv_ids = ",".join(norm_ids[:40])
    with _AGY_READ_SYNC_LOCK:
        try:
            proc = subprocess.run(
                [str(ax_bin), "Antigravity", csv_ids, "", "", "", "", "4", ""],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            raw_out = (proc.stdout or "").strip()
            if not raw_out and proc.stderr:
                raw_out = f"ERR:{proc.stderr.strip()[:120]}"
        except subprocess.TimeoutExpired:
            raw_out = "TIMEOUT"
        except Exception as exc:
            raw_out = f"ERR:{exc}"

    elapsed_ms = int((time.time() - t0) * 1000)
    _log_dispatch_event(
        f"agy_read_sync targets={len(norm_ids)} out={raw_out!r} ms={elapsed_ms}"
    )

    if raw_out.startswith("MARKED_READ:"):
        parts = raw_out.split(":", 2)
        try:
            count = int(parts[1]) if len(parts) > 1 else 0
        except ValueError:
            count = 0
        ids_part = parts[2] if len(parts) > 2 else ""
        cleared_ids = [x for x in ids_part.split(",") if x]
        return {
            "ok": True,
            "status": "marked_read",
            "cleared_count": count or len(cleared_ids),
            "cleared_ids": cleared_ids,
            "elapsed_ms": elapsed_ms,
        }

    if raw_out in ("ALREADY_READ", "NO_TARGETS"):
        return {
            "ok": True,
            "status": "already_read",
            "cleared_count": 0,
            "cleared_ids": [],
            "elapsed_ms": elapsed_ms,
        }

    if raw_out in ("NO_PROCESS", "NOT_ON_SCREEN", "NO_WINDOW"):
        return {
            "ok": True,
            "status": raw_out.lower(),
            "cleared_count": 0,
            "cleared_ids": [],
            "elapsed_ms": elapsed_ms,
        }

    needs_ax = "NOT_TRUSTED" in raw_out or raw_out.startswith("AX_FALLBACK:")
    return {
        "ok": False,
        "status": "needs_accessibility" if needs_ax else "error",
        "needs_accessibility": needs_ax,
        "detail": raw_out,
        "cleared_count": 0,
        "cleared_ids": [],
        "elapsed_ms": elapsed_ms,
    }


def queue_antigravity_read_sync(
    session_ids: list[str] | tuple[str, ...] | set[str],
    *,
    delay_sec: float = 0.65,
    on_done: Any = None,
) -> bool:
    """Debounce and batch rapid clears into one clean background Antigravity read-dot sweep."""
    global _AGY_READ_TIMER
    norm = _normalize_antigravity_session_ids(session_ids)
    if not norm:
        return False

    def _flush() -> None:
        global _AGY_READ_TIMER
        with _AGY_READ_QUEUE_LOCK:
            batch = list(_AGY_READ_PENDING)
            callbacks = list(_AGY_READ_CALLBACKS)
            _AGY_READ_PENDING.clear()
            _AGY_READ_CALLBACKS.clear()
            _AGY_READ_TIMER = None
        if not batch:
            return
        res = sync_antigravity_read_indicators(batch)
        for cb in callbacks:
            try:
                cb(res)
            except Exception:
                pass

    with _AGY_READ_QUEUE_LOCK:
        for sid in norm:
            if sid not in _AGY_READ_PENDING:
                _AGY_READ_PENDING.append(sid)
        if callable(on_done):
            _AGY_READ_CALLBACKS.append(on_done)
        if _AGY_READ_TIMER is not None:
            try:
                _AGY_READ_TIMER.cancel()
            except Exception:
                pass
        timer = threading.Timer(max(0.05, float(delay_sec)), _flush)
        timer.daemon = True
        _AGY_READ_TIMER = timer
        timer.start()
    return True
