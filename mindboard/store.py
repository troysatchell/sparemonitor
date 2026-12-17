"""Multi-board atomic JSON storage and workspace-scoped live doc reader."""
from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from mindboard.agent_sync import record_mindboard_edit
from mindboard.docs_engine import build_startup_docs_board, scan_startup_docs
from mindboard.paths import is_safe_workspace_root

SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ALLOWED_DOC_READ_EXTS = frozenset({".md", ".markdown", ".mdx", ".txt"})
_ALLOWED_DOC_DOTDIRS = frozenset(
    {
        ".claude",
        ".agents",
        ".cursor",
        ".github",
        ".codex",
        ".gemini",
        ".devin",
        ".windsurf",
    }
)
_SENSITIVE_DOC_NAMES = frozenset(
    {
        ".env",
        ".npmrc",
        ".pypirc",
        ".netrc",
        "id_rsa",
        "id_ed25519",
        "credentials.json",
        "secrets.json",
        "server.token",
    }
)


def is_safe_readable_workspace_doc(target: Path, root: Path) -> bool:
    """Allow reading only safe Markdown/text docs inside `root` (never `.env`, `.git/*`, keys, or DBs).

    Permits known repo agent/tooling doc dot-directories (e.g. `.claude/`, `.agents/`, `.github/`)
    as parent directories when the file itself is a non-hidden Markdown/text document.
    """
    try:
        rel = target.relative_to(root)
    except ValueError:
        return False
    parts = rel.parts
    if not parts:
        return False
    last_idx = len(parts) - 1
    for idx, part in enumerate(parts):
        low = part.lower()
        if low in _SENSITIVE_DOC_NAMES or low.startswith(".env"):
            return False
        if part.startswith("."):
            if idx < last_idx and low in _ALLOWED_DOC_DOTDIRS:
                continue
            return False
    return target.suffix.lower() in _ALLOWED_DOC_READ_EXTS


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def write_workspace_doc(
    workspace_root: str,
    rel_path: str,
    content: str,
    *,
    source: str = "mindboard_edit",
) -> dict[str, Any]:
    """Atomically write a Markdown document inside workspace_root (strictly path-safe) and log diff for terminal agents."""
    if not workspace_root:
        raise FileNotFoundError("No workspace_root configured")
    clean_rel = (rel_path or "").strip().lstrip("/")
    if not clean_rel or not clean_rel.lower().endswith(".md"):
        raise ValueError("Only .md files can be edited via SpareMonitor")
    root = Path(workspace_root).expanduser().resolve()
    safe_ok, safe_reason = is_safe_workspace_root(root)
    if not safe_ok:
        raise ValueError(safe_reason)
    target = (root / clean_rel).resolve()
    if not target.is_relative_to(root):
        raise ValueError("Path escapes workspace_root")
    old_content = ""
    if target.is_file():
        try:
            old_content = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".mindboard.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)
    change_ev = record_mindboard_edit(str(root), clean_rel, old_content, content, source=source)
    return {
        "path": clean_rel,
        "abs_path": str(target),
        "mtime": target.stat().st_mtime,
        "bytes": target.stat().st_size,
        "agent_notified": bool(change_ev),
        "added": (change_ev or {}).get("added", 0),
        "removed": (change_ev or {}).get("removed", 0),
    }


def slugify(text: str, fallback: str = "board") -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    s = s[:48].strip("-")
    return s if s and SAFE_ID_RE.match(s) else f"{fallback}-{int(time.time())}"


class BoardStore:
    def __init__(self, boards_dir: Path) -> None:
        self.boards_dir = boards_dir.resolve()
        self.boards_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._board_cache: dict[str, tuple[int, dict[str, Any]]] = {}
        self._resolved_root_cache: dict[str, Path] = {}
        self._resolved_doc_cache: dict[tuple[str, str], Path | None] = {}

    def _board_path(self, board_id: str) -> Path:
        if not SAFE_ID_RE.match(board_id):
            raise ValueError(f"Invalid board id: {board_id!r}")
        return self.boards_dir / f"{board_id}.json"

    def _load_board_cached_unlocked(self, board_id: str, p: Path, mt_ns: int | None = None) -> dict[str, Any]:
        stat_ns = mt_ns if mt_ns is not None else p.stat().st_mtime_ns
        hit = self._board_cache.get(board_id)
        if hit is not None and hit[0] == stat_ns:
            return hit[1]
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Invalid board payload in {p}")
        data["id"] = board_id
        data.setdefault("bubbles", [])
        data.setdefault("links", [])
        data.setdefault("watched_docs", [])
        self._board_cache[board_id] = (stat_ns, data)
        return data

    def board_count_fast(self) -> int:
        with self._lock:
            count = 0
            try:
                with os.scandir(self.boards_dir) as it:
                    for entry in it:
                        if entry.name.endswith(".json") and SAFE_ID_RE.match(entry.name[:-5]):
                            count += 1
            except OSError:
                pass
            return count

    def list_boards(self) -> list[dict[str, Any]]:
        with self._lock:
            items: list[dict[str, Any]] = []
            seen: set[str] = set()
            for p in sorted(self.boards_dir.glob("*.json")):
                bid = p.stem
                if not SAFE_ID_RE.match(bid):
                    continue
                seen.add(bid)
                try:
                    st_ns = p.stat().st_mtime_ns
                    data = self._load_board_cached_unlocked(bid, p, st_ns)
                except Exception:
                    continue
                items.append(
                    {
                        "id": bid,
                        "title": data.get("title") or bid,
                        "subtitle": data.get("subtitle") or "",
                        "workspace_root": data.get("workspace_root") or "",
                        "bubble_count": len(data.get("bubbles") or []),
                        "updated_at": data.get("updated_at") or "",
                    }
                )
            for stale_id in list(self._board_cache.keys()):
                if stale_id not in seen:
                    self._board_cache.pop(stale_id, None)
            return items

    def default_board_id(self) -> str:
        boards = self.list_boards()
        if not boards:
            created = self.create_board("Untitled Board", board_id="default")
            return created["id"]
        return boards[0]["id"]

    def read_board(self, board_id: str) -> dict[str, Any]:
        with self._lock:
            p = self._board_path(board_id)
            if not p.is_file():
                self._board_cache.pop(board_id, None)
                raise FileNotFoundError(board_id)
            return copy.deepcopy(self._load_board_cached_unlocked(board_id, p))

    def write_board(self, board_id: str, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            p = self._board_path(board_id)
            data["id"] = board_id
            data["updated_at"] = now_iso()
            data.setdefault("bubbles", [])
            data.setdefault("links", [])
            data.setdefault("watched_docs", [])
            payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, p)
            try:
                self._board_cache[board_id] = (p.stat().st_mtime_ns, copy.deepcopy(data))
            except OSError:
                self._board_cache.pop(board_id, None)
            return data

    def create_board(
        self,
        title: str,
        *,
        board_id: str | None = None,
        subtitle: str = "",
        workspace_root: str = "",
        watched_docs: list[str] | None = None,
        auto_populate_docs: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            bid = board_id if (board_id and SAFE_ID_RE.match(board_id)) else slugify(title)
            base = bid
            n = 2
            while self._board_path(bid).exists():
                bid = f"{base}-{n}"
                n += 1
            ws_clean = workspace_root.strip()
            ws_path: Path | None = None
            if ws_clean:
                ws_path = Path(ws_clean).expanduser().resolve()
                if not ws_path.is_dir():
                    raise ValueError(f"workspace_root is not an existing directory: {ws_clean}")
                safe_ok, safe_reason = is_safe_workspace_root(ws_path)
                if not safe_ok:
                    raise ValueError(safe_reason)
                ws_clean = str(ws_path)
            if auto_populate_docs and ws_path and ws_path.is_dir():
                auto = build_startup_docs_board(ws_path, board_id=bid)
                auto["title"] = title.strip() or auto["title"]
                if subtitle.strip():
                    auto["subtitle"] = subtitle.strip()
                auto["readonly"] = False
                auto["auto_docs"] = False
                if watched_docs:
                    merged_watch = list(dict.fromkeys([*watched_docs, *auto.get("watched_docs", [])]))
                    auto["watched_docs"] = merged_watch
                return self.write_board(bid, auto)

            data: dict[str, Any] = {
                "id": bid,
                "title": title.strip() or bid,
                "subtitle": subtitle.strip(),
                "workspace_root": ws_clean,
                "watched_docs": watched_docs or [],
                "updated_at": now_iso(),
                "bubbles": [
                    {
                        "id": "center-spark",
                        "title": title.strip() or "New Idea",
                        "subtitle": "Click + note or let your agent pop bubbles here",
                        "category": "thesis",
                        "status": "live",
                        "size": "xl",
                        "summary": "Your fresh SpareMonitor canvas. Drag bubbles around, branch thoughts, or stream live ideas from your AI agent.",
                        "bullets": [],
                        "metrics": [],
                        "doc_path": "",
                        "created_at": now_iso(),
                        "updated_at": now_iso(),
                        "fresh": True,
                    }
                ],
                "links": [],
            }
            return self.write_board(bid, data)

    def mutate_bubble(self, board_id: str, body: dict[str, Any]) -> tuple[dict[str, Any], str]:
        with self._lock:
            board = self.read_board(board_id)
            action = str(body.get("action") or "upsert")
            bubbles: list[dict[str, Any]] = board.setdefault("bubbles", [])
            links: list[dict[str, Any]] = board.setdefault("links", [])
            ts = now_iso()

            if action == "delete":
                bid = str(body.get("id") or "")
                board["bubbles"] = [b for b in bubbles if b.get("id") != bid]
                board["links"] = [
                    l for l in links if l.get("source") != bid and l.get("target") != bid
                ]
                return self.write_board(board_id, board), bid

            if action == "status":
                bid = str(body.get("id") or "")
                status = str(body.get("status") or "live")
                for b in bubbles:
                    if b.get("id") == bid:
                        b["status"] = status
                        b["updated_at"] = ts
                        b["fresh"] = status != "parked"
                        break
                return self.write_board(board_id, board), bid

            if action == "ack_fresh":
                bid = str(body.get("id") or "")
                for b in bubbles:
                    if b.get("id") == bid:
                        b["fresh"] = False
                        break
                return self.write_board(board_id, board), bid

            if action == "upsert":
                item = body.get("bubble") or {}
                raw_id = str(item.get("id") or "").strip()
                bid = raw_id if raw_id else f"spark-{int(time.time() * 1000)}"
                existing = next((b for b in bubbles if b.get("id") == bid), None)
                if existing:
                    for k in (
                        "title",
                        "subtitle",
                        "category",
                        "status",
                        "size",
                        "summary",
                        "quote",
                        "bullets",
                        "metrics",
                        "doc_path",
                        "cluster",
                        "workspace_root",
                        "orbit",
                    ):
                        if k in item:
                            existing[k] = item[k]
                    existing["updated_at"] = ts
                    existing["fresh"] = True
                else:
                    new_bubble = {
                        "id": bid,
                        "title": str(item.get("title") or "Untitled Spark").strip(),
                        "subtitle": str(item.get("subtitle") or "").strip(),
                        "category": str(item.get("category") or "thesis"),
                        "status": str(item.get("status") or "live"),
                        "size": str(item.get("size") or "md"),
                        "summary": str(item.get("summary") or "").strip(),
                        "quote": str(item.get("quote") or "").strip(),
                        "bullets": item.get("bullets") or [],
                        "metrics": item.get("metrics") or [],
                        "doc_path": str(item.get("doc_path") or "").strip(),
                        "created_at": ts,
                        "updated_at": ts,
                        "fresh": True,
                    }
                    for opt_k in ("cluster", "workspace_root", "orbit"):
                        if item.get(opt_k):
                            new_bubble[opt_k] = str(item[opt_k]).strip()
                    bubbles.append(new_bubble)
                    parent_id = str(body.get("parent_id") or "").strip()
                    if parent_id:
                        links.append(
                            {
                                "source": parent_id,
                                "target": bid,
                                "label": str(body.get("link_label") or "spark").strip(),
                            }
                        )
                return self.write_board(board_id, board), bid

            raise ValueError(f"Unknown action: {action!r}")

    def doc_mtimes(self, board: dict[str, Any]) -> dict[str, float]:
        root_str = (board.get("workspace_root") or "").strip()
        if not root_str:
            return {}
        try:
            live_root = Path(root_str).expanduser().resolve()
        except OSError:
            return {}
        root = self._resolved_root_cache.get(root_str)
        if root is None or root != live_root or not root.is_dir():
            root = live_root
            self._resolved_root_cache[root_str] = root
        if not root.is_dir():
            return {}
        out: dict[str, float] = {}
        for rel in board.get("watched_docs") or []:
            ck = (str(root), str(rel))
            target = self._resolved_doc_cache.get(ck)
            if target is None or not target.exists():
                cand = (root / rel).resolve()
                target = cand if (cand.is_relative_to(root) and cand.is_file()) else None
                if target is not None:
                    self._resolved_doc_cache[ck] = target
                else:
                    self._resolved_doc_cache.pop(ck, None)
            if target is not None:
                try:
                    st = target.stat()
                    if os.path.isfile(target):
                        out[rel] = st.st_mtime
                    else:
                        self._resolved_doc_cache.pop(ck, None)
                except OSError:
                    self._resolved_doc_cache.pop(ck, None)
        return out

    def reconcile_with_finder(self, board_id: str | None = None) -> list[dict[str, Any]]:
        """Reconcile saved board workspace roots and `.md` paths with native macOS Finder moves, renames, and deletes.

        - Heals symlinked or Finder-renamed `workspace_root` directories (matching sibling folders by known doc paths).
        - Heals moved `.md` files (unique basename match elsewhere in workspace) and renamed `.md` files (matching `# H1`).
        - Prunes deleted `.md` files from `watched_docs` and removes dead auto-doc (`md-*`) ghost bubbles.
        Returns a list of change events `{board_id, kind, old_path, new_path, workspace_root}`.
        """
        events: list[dict[str, Any]] = []
        with self._lock:
            board_files = (
                [self._board_path(board_id)]
                if board_id
                else sorted(self.boards_dir.glob("*.json"))
            )
            for bp in board_files:
                bid = bp.stem
                if not bp.is_file() or not SAFE_ID_RE.match(bid):
                    continue
                try:
                    board = self.read_board(bid)
                except Exception:
                    continue
                ws_raw = str(board.get("workspace_root") or "").strip()
                if not ws_raw:
                    continue
                changed = False
                raw_path = Path(ws_raw).expanduser()
                try:
                    resolved_ws = raw_path.resolve()
                except OSError:
                    resolved_ws = raw_path

                known_rels: list[str] = []
                for rel_w in board.get("watched_docs") or []:
                    rw = str(rel_w or "").strip()
                    if rw and "::" not in rw and rw not in known_rels:
                        known_rels.append(rw)
                for b_item in board.get("bubbles") or []:
                    dp = str(b_item.get("doc_path") or "").strip()
                    if dp and dp not in known_rels:
                        known_rels.append(dp)

                # 1. Heal workspace_root if symlinked or renamed in Finder under its parent directory
                if resolved_ws.is_dir():
                    if str(resolved_ws) != ws_raw:
                        old_ws = ws_raw
                        board["workspace_root"] = str(resolved_ws)
                        for b_item in board.get("bubbles") or []:
                            if b_item.get("doc_root") == old_ws:
                                b_item["doc_root"] = str(resolved_ws)
                            if b_item.get("workspace_root") == old_ws:
                                b_item["workspace_root"] = str(resolved_ws)
                        changed = True
                        events.append(
                            {
                                "board_id": bid,
                                "kind": "workspace_renamed",
                                "old_path": old_ws,
                                "new_path": str(resolved_ws),
                                "workspace_root": str(resolved_ws),
                            }
                        )
                elif raw_path.parent.is_dir() and known_rels:
                    known_basenames = {Path(kr).name.lower() for kr in known_rels[:12] if Path(kr).name}
                    known_titles = {
                        re.sub(r"[*_`#]+", "", str(b_item.get("full_title") or b_item.get("title") or "")).strip().lower()
                        for b_item in (board.get("bubbles") or [])
                        if b_item.get("doc_path")
                    } - {""}
                    best_sib: Path | None = None
                    best_score = 0
                    try:
                        with os.scandir(raw_path.parent) as it:
                            for entry in it:
                                if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
                                    continue
                                sib_p = Path(entry.path).resolve()
                                exact_hits = sum(1 for kr in known_rels[:12] if (sib_p / kr).is_file())
                                base_hits = 0
                                h1_hits = 0
                                if exact_hits < 2:
                                    def _probe_sib(cur_d: Path, d_lvl: int) -> None:
                                        nonlocal base_hits, h1_hits
                                        try:
                                            with os.scandir(cur_d) as sit:
                                                for se in sit:
                                                    if se.name.startswith(".") or se.name in ("node_modules", ".venv", "venv"):
                                                        continue
                                                    if se.is_dir(follow_symlinks=False) and d_lvl < 2:
                                                        _probe_sib(Path(se.path), d_lvl + 1)
                                                    elif se.name.lower().endswith(".md"):
                                                        if se.name.lower() in known_basenames:
                                                            base_hits += 1
                                                        elif known_titles:
                                                            try:
                                                                with open(se.path, "r", encoding="utf-8", errors="replace") as fh:
                                                                    for _ in range(20):
                                                                        ln = fh.readline()
                                                                        if not ln:
                                                                            break
                                                                        if ln.strip().startswith("# "):
                                                                            h1_t = re.sub(r"[*_`#]+", "", ln.strip()[2:]).strip().lower()
                                                                            if h1_t in known_titles:
                                                                                h1_hits += 1
                                                                            break
                                                            except OSError:
                                                                pass
                                        except OSError:
                                            return
                                    _probe_sib(sib_p, 0)
                                score = (exact_hits * 3) + (base_hits * 2) + (h1_hits * 2)
                                if score > best_score:
                                    best_score = score
                                    best_sib = sib_p
                    except OSError:
                        pass
                    min_score = 2 if len(known_rels) == 1 else 3
                    if best_sib is not None and best_score >= min_score:
                        safe_ok, _ = is_safe_workspace_root(best_sib)
                        if safe_ok:
                            old_ws = ws_raw
                            resolved_ws = best_sib
                            board["workspace_root"] = str(resolved_ws)
                            for b_item in board.get("bubbles") or []:
                                if b_item.get("doc_root") == old_ws:
                                    b_item["doc_root"] = str(resolved_ws)
                                if b_item.get("workspace_root") == old_ws:
                                    b_item["workspace_root"] = str(resolved_ws)
                            changed = True
                            events.append(
                                {
                                    "board_id": bid,
                                    "kind": "workspace_renamed",
                                    "old_path": old_ws,
                                    "new_path": str(resolved_ws),
                                    "workspace_root": str(resolved_ws),
                                }
                            )

                if not resolved_ws.is_dir():
                    if changed:
                        self.write_board(bid, board)
                    continue

                # 2. Check if any watched_docs or bubble doc_paths went missing due to Finder move/rename/delete
                bubbles: list[dict[str, Any]] = board.get("bubbles") or []
                watched: list[str] = [str(x).strip() for x in (board.get("watched_docs") or []) if str(x).strip()]
                missing_rels: set[str] = set()
                for rw in watched:
                    if "::" not in rw and not (resolved_ws / rw).is_file():
                        missing_rels.add(rw)
                for b_item in bubbles:
                    dp = str(b_item.get("doc_path") or "").strip()
                    if dp and not (resolved_ws / dp).is_file():
                        missing_rels.add(dp)

                if not missing_rels:
                    if changed:
                        self.write_board(bid, board)
                    continue

                # Index current workspace .md files lazily to match moves (by basename) and renames (by # H1 heading)
                by_basename: dict[str, list[str]] = {}
                all_rel_mds: list[str] = []
                skip_dirs = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next"}

                def _walk_mds(cur_dir: Path, depth: int) -> None:
                    try:
                        with os.scandir(cur_dir) as it:
                            for entry in it:
                                if entry.name.startswith(".") and entry.name not in _ALLOWED_DOC_DOTDIRS:
                                    continue
                                if entry.name in skip_dirs:
                                    continue
                                try:
                                    if entry.is_dir(follow_symlinks=False):
                                        if depth < 4:
                                            _walk_mds(Path(entry.path), depth + 1)
                                    elif entry.name.lower().endswith(".md"):
                                        fp = Path(entry.path).resolve()
                                        if fp.is_relative_to(resolved_ws) and is_safe_readable_workspace_doc(fp, resolved_ws):
                                            rp_str = fp.relative_to(resolved_ws).as_posix()
                                            all_rel_mds.append(rp_str)
                                            by_basename.setdefault(entry.name.lower(), []).append(rp_str)
                                except OSError:
                                    continue
                    except OSError:
                        return

                _walk_mds(resolved_ws, 0)
                claimed_rels: set[str] = {
                    str(b_item.get("doc_path") or "").strip()
                    for b_item in bubbles
                    if str(b_item.get("doc_path") or "").strip() and (resolved_ws / str(b_item.get("doc_path") or "").strip()).is_file()
                }
                h1_cache: dict[str, str] = {}

                def _doc_h1(rel_candidate: str) -> str:
                    if rel_candidate in h1_cache:
                        return h1_cache[rel_candidate]
                    val = ""
                    try:
                        with (resolved_ws / rel_candidate).open("r", encoding="utf-8", errors="replace") as fh:
                            for _ in range(30):
                                line = fh.readline()
                                if not line:
                                    break
                                s = line.strip()
                                if s.startswith("# "):
                                    val = re.sub(r"[*_`#]+", "", s[2:]).strip().lower()
                                    break
                    except OSError:
                        pass
                    h1_cache[rel_candidate] = val
                    return val

                rel_remap: dict[str, str | None] = {}
                for b_item in bubbles:
                    dp = str(b_item.get("doc_path") or "").strip()
                    if not dp or dp not in missing_rels:
                        continue
                    if dp in rel_remap:
                        continue
                    # (a) Exact filename moved to another folder in Finder
                    base_matches = [c for c in by_basename.get(Path(dp).name.lower(), []) if c not in claimed_rels]
                    if len(base_matches) == 1:
                        rel_remap[dp] = base_matches[0]
                        claimed_rels.add(base_matches[0])
                        continue
                    # (b) Renamed in Finder (prefer same parent directory first, matching # H1 title)
                    want_titles = {
                        re.sub(r"[*_`#]+", "", str(b_item.get("full_title") or "")).strip().lower(),
                        re.sub(r"[*_`#]+", "", str(b_item.get("title") or "")).strip().lower(),
                    } - {""}
                    old_parent = Path(dp).parent.as_posix()
                    same_dir_cands = [
                        c for c in all_rel_mds
                        if c not in claimed_rels and Path(c).parent.as_posix() == old_parent
                    ]
                    other_cands = [c for c in all_rel_mds if c not in claimed_rels and c not in same_dir_cands]
                    matched_rename: str | None = None
                    if want_titles:
                        for cand_rel in [*same_dir_cands, *other_cands]:
                            h1_val = _doc_h1(cand_rel)
                            if h1_val and h1_val in want_titles:
                                matched_rename = cand_rel
                                break
                    rel_remap[dp] = matched_rename
                    if matched_rename:
                        claimed_rels.add(matched_rename)

                # Also remap any standalone missing watched_docs not attached to a bubble
                for mr in missing_rels:
                    if mr not in rel_remap:
                        base_matches = [c for c in by_basename.get(Path(mr).name.lower(), []) if c not in claimed_rels]
                        rel_remap[mr] = base_matches[0] if len(base_matches) == 1 else None

                kept_bubbles: list[dict[str, Any]] = []
                removed_bubble_ids: set[str] = set()
                for b_item in bubbles:
                    dp = str(b_item.get("doc_path") or "").strip()
                    if dp and dp in missing_rels:
                        healed = rel_remap.get(dp)
                        if healed:
                            kind = "moved" if Path(healed).name.lower() == Path(dp).name.lower() else "renamed"
                            b_item["doc_path"] = healed
                            b_item["updated_at"] = now_iso()
                            changed = True
                            events.append(
                                {
                                    "board_id": bid,
                                    "kind": kind,
                                    "old_path": dp,
                                    "new_path": healed,
                                    "workspace_root": str(resolved_ws),
                                }
                            )
                            kept_bubbles.append(b_item)
                        else:
                            # File was deleted/trashed in Finder — prune dead doc bubble so clicking never 404s
                            b_id_str = str(b_item.get("id") or "")
                            if b_id_str and b_item.get("size") != "xl":
                                removed_bubble_ids.add(b_id_str)
                                changed = True
                                events.append(
                                    {
                                        "board_id": bid,
                                        "kind": "deleted",
                                        "old_path": dp,
                                        "new_path": "",
                                        "workspace_root": str(resolved_ws),
                                    }
                                )
                                continue
                            b_item["doc_path"] = ""
                            changed = True
                            kept_bubbles.append(b_item)
                    else:
                        kept_bubbles.append(b_item)

                new_watched: list[str] = []
                for rw in watched:
                    if rw in missing_rels:
                        healed_w = rel_remap.get(rw)
                        changed = True
                        if healed_w and healed_w not in new_watched:
                            new_watched.append(healed_w)
                    elif rw not in new_watched:
                        new_watched.append(rw)

                if changed:
                    self._resolved_doc_cache.clear()
                    board["bubbles"] = kept_bubbles
                    board["watched_docs"] = new_watched
                    if removed_bubble_ids:
                        board["links"] = [
                            lk for lk in (board.get("links") or [])
                            if str(lk.get("source") or "") not in removed_bubble_ids
                            and str(lk.get("target") or "") not in removed_bubble_ids
                        ]
                    self.write_board(bid, board)
        return events

    def read_doc(self, board_id: str, rel_path: str) -> dict[str, Any]:
        board = self.read_board(board_id)
        root_str = (board.get("workspace_root") or "").strip()
        if not root_str:
            raise FileNotFoundError("Board has no workspace_root configured")
        root = Path(root_str).expanduser().resolve()
        target = (root / rel_path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise FileNotFoundError(rel_path)
        if not is_safe_readable_workspace_doc(target, root):
            raise PermissionError(f"Reading non-document or sensitive file is forbidden: {rel_path}")
        return {
            "path": rel_path,
            "abs_path": str(target),
            "mtime": target.stat().st_mtime,
            "content": target.read_text(encoding="utf-8", errors="replace")[:50000],
        }

    def write_doc(self, board_id: str, rel_path: str, content: str) -> dict[str, Any]:
        board = self.read_board(board_id)
        root_str = (board.get("workspace_root") or "").strip()
        if not root_str:
            raise FileNotFoundError("Board has no workspace_root configured")
        return write_workspace_doc(root_str, rel_path, content)

    def sync_workspace_docs(self, board_id: str, *, max_docs: int = 12) -> tuple[dict[str, Any], int]:
        """Scan board.workspace_root and pop any missing important .md files onto the board."""
        with self._lock:
            board = self.read_board(board_id)
            root_str = (board.get("workspace_root") or "").strip()
            if not root_str:
                raise ValueError("Board has no workspace_root configured")
            root = Path(root_str).expanduser().resolve()
            if not root.is_dir():
                raise FileNotFoundError(root_str)

            docs = scan_startup_docs(root, max_docs=max_docs)
            bubbles: list[dict[str, Any]] = board.setdefault("bubbles", [])
            links: list[dict[str, Any]] = board.setdefault("links", [])
            watched: list[str] = list(board.get("watched_docs") or [])

            existing_by_path = {
                str(b.get("doc_path") or "").strip(): b
                for b in bubbles
                if str(b.get("doc_path") or "").strip()
            }
            existing_ids = {str(b.get("id") or "") for b in bubbles}
            anchor_id = next(
                (b["id"] for b in bubbles if b.get("size") == "xl"),
                bubbles[0]["id"] if bubbles else "",
            )

            added = 0
            for d in docs:
                if d.rel_path not in watched:
                    watched.append(d.rel_path)
                if d.rel_path in existing_by_path:
                    # Keep existing curated bubble intact; only refresh auto-generated md-* bubbles
                    eb = existing_by_path[d.rel_path]
                    if str(eb.get("id") or "").startswith("md-"):
                        fresh_b = d.to_bubble()
                        eb["title"] = fresh_b["title"]
                        eb["subtitle"] = fresh_b["subtitle"]
                        eb["summary"] = fresh_b["summary"]
                        eb["bullets"] = fresh_b["bullets"]
                        eb["metrics"] = fresh_b["metrics"]
                        eb["updated_at"] = fresh_b["updated_at"]
                    continue
                new_b = d.to_bubble()
                if new_b["id"] in existing_ids:
                    continue
                bubbles.append(new_b)
                existing_ids.add(new_b["id"])
                existing_by_path[d.rel_path] = new_b
                added += 1
                if anchor_id and anchor_id != new_b["id"]:
                    links.append(
                        {
                            "source": anchor_id,
                            "target": new_b["id"],
                            "label": d.pillar_label,
                        }
                    )

            board["watched_docs"] = watched
            return self.write_board(board_id, board), added

    def snapshot_mtimes(self) -> tuple[dict[str, float], dict[tuple[str, str], float]]:
        board_mtimes: dict[str, float] = {}
        doc_mtimes: dict[tuple[str, str], float] = {}
        with self._lock:
            for p in self.boards_dir.glob("*.json"):
                bid = p.stem
                if not SAFE_ID_RE.match(bid):
                    continue
                try:
                    st = p.stat()
                    board_mtimes[bid] = st.st_mtime
                    board = self._load_board_cached_unlocked(bid, p, st.st_mtime_ns)
                    for rel, mt in self.doc_mtimes(board).items():
                        doc_mtimes[(bid, rel)] = mt
                except Exception:
                    continue
        return board_mtimes, doc_mtimes
