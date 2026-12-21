"""Centralized user data paths and workspace root safety checks for SpareMonitor.

All mutable user data (boards, preferences, calendar, pins, browser history,
auth token, logs, screenshots) lives under `get_data_dir()` (`~/.mindboard` by
default, overridable via `SPAREMONITOR_DATA_DIR`), never inside the git repo.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

_FORBIDDEN_HOME_DOT_ROOTS = frozenset(
    {
        ".claude",
        ".ssh",
        ".mindboard",
        ".aws",
        ".gnupg",
        ".gemini",
        ".codex",
        ".cursor",
        ".config",
    }
)


def _ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def get_data_dir() -> Path:
    """Return the user data directory (`SPAREMONITOR_DATA_DIR` or `~/.mindboard`), created with `0o700`."""
    override = (os.environ.get("SPAREMONITOR_DATA_DIR") or "").strip()
    base = Path(override).expanduser() if override else (Path.home() / ".mindboard")
    return _ensure_private_dir(base)


def get_boards_dir(legacy_repo_boards: Path | None = None) -> Path:
    """Return `<data_dir>/boards`, migrating `.json` boards once from `legacy_repo_boards` if empty."""
    boards_dir = _ensure_private_dir(get_data_dir() / "boards")
    if legacy_repo_boards is not None:
        try:
            legacy = Path(legacy_repo_boards).expanduser().resolve()
            if (
                legacy.is_dir()
                and legacy != boards_dir.resolve()
                and not any(boards_dir.glob("*.json"))
            ):
                for src in sorted(legacy.glob("*.json")):
                    if not src.is_file():
                        continue
                    dst = boards_dir / src.name
                    if not dst.exists():
                        shutil.copy2(src, dst)
        except OSError:
            pass
    return boards_dir


def get_logs_dir() -> Path:
    """Return `<data_dir>/logs`, created with `0o700`."""
    return _ensure_private_dir(get_data_dir() / "logs")


def get_token_path() -> Path:
    """Return `<data_dir>/server.token` (parent dir ensured `0o700`; caller writes with `0o600`)."""
    return get_data_dir() / "server.token"


def write_token_file(token: str, path: Path | None = None) -> Path:
    """Atomically write the localhost auth token with strict `0o600` owner-only permissions."""
    target = path or get_token_path()
    _ensure_private_dir(target.parent)
    tmp = target.with_suffix(".token.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token.strip() + "\n")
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
    return target


def read_token_file(path: Path | None = None) -> str:
    """Read the persisted localhost auth token if present, else return empty string."""
    target = path or get_token_path()
    try:
        return target.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def get_server_info_path() -> Path:
    """Return `<data_dir>/server.json` storing active `{port, preview_port, pid, boot_id, service}`."""
    return get_data_dir() / "server.json"


def write_server_info(
    *,
    port: int,
    preview_port: int = 0,
    boot_id: str = "",
    path: Path | None = None,
) -> Path:
    """Atomically persist active loopback port metadata with `0o600` owner-only permissions."""
    import json

    target = path or get_server_info_path()
    _ensure_private_dir(target.parent)
    payload = {
        "service": "sparemonitor",
        "port": int(port),
        "preview_port": int(preview_port or 0),
        "pid": os.getpid(),
        "boot_id": str(boot_id or ""),
    }
    tmp = target.with_suffix(".json.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2) + "\n")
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
    return target


def read_server_info(path: Path | None = None) -> dict[str, int | str]:
    """Read persisted active server info (`port`, `preview_port`, `pid`, `boot_id`), or `{}` if absent."""
    import json

    target = path or get_server_info_path()
    try:
        raw = target.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("service") == "sparemonitor":
            return data
    except Exception:
        pass
    return {}


def resolve_active_server_port(default: int = 8844) -> int:
    """Resolve the active SpareMonitor loopback port (`8844..8854`), falling back to `default`."""
    env_port = (os.environ.get("SPAREMONITOR_PORT") or "").strip()
    if env_port.isdigit():
        p = int(env_port)
        if 1024 <= p <= 65535:
            return p
    info = read_server_info()
    try:
        pid = int(info.get("pid") or 0)
        if pid > 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return default
            except PermissionError:
                pass
        p = int(info.get("port") or 0)
        if 1024 <= p <= 65535:
            return p
    except (TypeError, ValueError):
        pass
    return default


def get_screenshots_dir() -> Path:
    """Return `<data_dir>/screenshots`, created with `0o700`."""
    return _ensure_private_dir(get_data_dir() / "screenshots")


def get_state_file(filename: str, legacy_root: Path | None = None) -> Path:
    """Return `<data_dir>/<filename>`, migrating once from `legacy_root/<filename>` if not yet present."""
    clean_name = Path(filename).name
    target = get_data_dir() / clean_name
    if not target.exists() and legacy_root is not None:
        try:
            src = Path(legacy_root).expanduser() / clean_name
            if src.is_file() and src.resolve() != target.resolve():
                tmp = target.with_name(f".{clean_name}.migrate.tmp")
                shutil.copy2(src, tmp)
                os.replace(tmp, target)
        except OSError:
            pass
    return target


def get_web_dir() -> Path:
    """Locate the packaged or repo-root `web/` asset directory."""
    pkg_web = Path(__file__).resolve().parent / "web"
    if pkg_web.is_dir():
        return pkg_web
    return Path(__file__).resolve().parent.parent / "web"


def is_safe_workspace_root(path: Path) -> tuple[bool, str]:
    """Validate that `path` is a safe user project workspace root (not `/`, `$HOME`, system, or dot-config)."""
    try:
        resolved = Path(path).expanduser().resolve()
    except OSError as exc:
        return False, f"Invalid workspace path: {exc}"

    home = Path.home().resolve()
    sys_temp = Path(tempfile.gettempdir()).resolve()

    # Exact forbidden broad roots
    exact_forbidden = {
        Path("/"),
        Path("/Users"),
        Path("/home"),
        home,
        Path("/System"),
        Path("/Library"),
        Path("/etc"),
        Path("/private/etc"),
        Path("/var"),
        Path("/private"),
        Path("/private/var"),
        Path("/tmp"),
        Path("/private/tmp"),
        Path("/Applications"),
        Path("/usr"),
        Path("/bin"),
        Path("/sbin"),
        Path("/Volumes"),
        sys_temp,
    }
    if resolved in exact_forbidden:
        return False, f"Workspace root cannot be broad/system directory: {resolved}"

    # Forbidden directory subtrees
    forbidden_subtrees = (
        Path("/System"),
        Path("/Library"),
        Path("/etc"),
        Path("/private/etc"),
        home / "Library",
    )
    for bad in forbidden_subtrees:
        try:
            if resolved == bad or resolved.is_relative_to(bad):
                return False, f"Workspace root cannot reside inside protected directory: {bad}"
        except ValueError:
            continue

    # Allow test/temp subfolders under tempfile.gettempdir() or /tmp/<sub...> / /private/tmp/<sub...>
    # while blocking other /var/* and /private/* system directories (e.g. /var/db, /var/log, /private/var/root)
    in_allowed_temp = False
    for tmp_base in (sys_temp, Path("/tmp").resolve(), Path("/private/tmp"), Path("/var/folders"), Path("/private/var/folders")):
        try:
            if resolved != tmp_base and resolved.is_relative_to(tmp_base):
                in_allowed_temp = True
                break
        except (OSError, ValueError):
            continue

    if not in_allowed_temp:
        for sys_var in (Path("/var"), Path("/private")):
            try:
                if resolved == sys_var or resolved.is_relative_to(sys_var):
                    return False, f"Workspace root cannot reside inside system directory: {sys_var}"
            except ValueError:
                continue

    # Reject hidden dot-config roots under $HOME (e.g. ~/.claude, ~/.ssh, ~/.mindboard, ~/.aws, etc.)
    try:
        rel_home = resolved.relative_to(home)
        if rel_home.parts:
            top = rel_home.parts[0]
            if top in _FORBIDDEN_HOME_DOT_ROOTS or top.startswith("."):
                return False, f"Workspace root cannot point into hidden home config directory: ~/{top}"
    except ValueError:
        pass

    return True, ""
