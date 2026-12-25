"""Startup Markdown Auto-Pop Engine.

Scans any product/startup workspace for high-signal Markdown documents
(North Star, Roadmap, Handoff, Marketing/Clips, Specs, Playbooks, Guardrails),
extracts live structure/metadata/cross-links with zero API calls, and turns
them into a real-time Mindboard spatial bubble constellation.
"""
from __future__ import annotations

import copy
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from mindboard.ai_engine import detect_provider, get_cached_constellation_summary

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "dist",
    "build",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
    ".turbo",
    ".cache",
    "upstream",
    "vendor",
    "third_party",
    "site-packages",
    ".agents",
    ".claude",
    ".superpowers",
    "archive",
    "archived",
    "old",
    "tmp",
    "corpus",
    "runs",
    "coach-skills",
    "benchmarks",
    "public",
    "assets",
}

# Skip low-signal generated/reference readmes or deep raw dumps unless explicitly promoted
SKIP_PATH_PATTERNS = (
    re.compile(r"(^|/)data/references/", re.I),
    re.compile(r"(^|/)tests?/", re.I),
    re.compile(r"(^|/)fixtures?/", re.I),
    re.compile(r"(^|/)changelog\.md$", re.I),
    re.compile(r"(^|/)license\.md$", re.I),
    re.compile(r"(^|/)code_of_conduct\.md$", re.I),
    re.compile(r"(^|/)contributing\.md$", re.I),
    re.compile(r"-corpus\.md$", re.I),
    re.compile(r"-prompt\.md$", re.I),
)

SKIP_PATH_COMBINED_RE = re.compile("|".join(f"(?:{p.pattern})" for p in SKIP_PATH_PATTERNS), re.I)

# Exact / suffix high-priority startup filenames: (score_boost, category, size_hint, pillar_label)
ANCHOR_RULES: list[tuple[re.Pattern[str], int, str, str, str, str]] = [
    (re.compile(r"(^|/)agents\.md$", re.I), 95, "thesis", "lg", "brain", "Project rules & north star"),
    (re.compile(r"(^|/)claude\.md$", re.I), 82, "thesis", "md", "brain", "Agent working rules"),
    (re.compile(r"(^|/)design[-_ ]?philosophy\.md$", re.I), 96, "thesis", "lg", "philosophy", "Core UX & product laws"),
    (re.compile(r"(^|/)readme\.md$", re.I), 78, "thesis", "md", "overview", "Repo quickstart & map"),
    (re.compile(r"north[-_ ]?star\.md$", re.I), 98, "growth", "lg", "north star", "Creative thesis & handles"),
    (re.compile(r"(clip|content|campaign)[-_ ]?(pipeline|scoreboard|tracker).*\.md$", re.I), 96, "growth", "lg", "clips", "Live scripts & scoreboard"),
    (re.compile(r"(^|/)roadmap\.md$", re.I), 97, "now", "lg", "roadmap", "Stages, gates & deadlines"),
    (re.compile(r"(^|/)handoff\.md$", re.I), 94, "now", "lg", "handoff", "Active shift baton & next"),
    (re.compile(r"(platform|architecture|system[-_ ]?design).*\.md$", re.I), 92, "platform", "lg", "platform", "System design & rev-share"),
    (re.compile(r"(prd|spec|blueprint|design)\.md$", re.I), 84, "platform", "md", "spec", "Architecture & UX spec"),
    (re.compile(r"(pricing|monetization|economics|market[-_ ]?sizing[-_ ]?summary).*\.md$", re.I), 86, "growth", "md", "econ", "TAM, pricing & margins"),
    (re.compile(r"(voc|copy[-_ ]?bank|positioning|gtm|launch|marketing|growth).*\.md$", re.I), 85, "growth", "md", "growth", "Buyer proof & voice copy"),
    (re.compile(r"(deploy|checklist|scorecard|status|sprint|todo).*\.md$", re.I), 80, "now", "md", "ops", "Ship checklist & QA bar"),
    (re.compile(r"(security|compliance|guardrail|policy|legal|privacy).*\.md$", re.I), 84, "guardrail", "md", "guardrail", "Hard compliance rails"),
    (re.compile(r"(playbook|guide|guidelines|voice|persona|character|audit|roles|brief).*\.md$", re.I), 74, "product", "md", "guide", "Production guide & rules"),
]

CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("growth", ("marketing", "growth", "clip", "tiktok", "reels", "funnel", "conversion", "copy", "pricing", "market", "voc", "brand", "gtm", "launch", "ads", "creator")),
    ("now", ("handoff", "roadmap", "milestone", "sprint", "deploy", "checklist", "scorecard", "blocker", "priority", "next", "stage")),
    ("platform", ("architecture", "platform", "schema", "api", "database", "spec", "blueprint", "pipeline", "infra", "stripe", "webhook")),
    ("guardrail", ("compliance", "policy", "security", "legal", "consent", "safety", "guardrail", "ban", "rules")),
    ("thesis", ("north star", "thesis", "vision", "mission", "manifesto", "principles", "core idea")),
    ("product", ("guide", "playbook", "character", "voice", "persona", "ux", "landing", "onboarding", "feature", "product")),
]

# Book / Manuscript / Philosophy workspace anchor rules
BOOK_ANCHOR_RULES: list[tuple[re.Pattern[str], int, str, str, str, str]] = [
    (re.compile(r"(^|/)(book[-_ ]?map|table[-_ ]?of[-_ ]?contents|toc|manuscript[-_ ]?map)\.md$", re.I), 99, "thesis", "lg", "book map", "Master map, principles & quote bank"),
    (re.compile(r"(^|/)(outline|structure|index|manifesto|introduction|preface|prologue|epilogue)\.md$", re.I), 93, "thesis", "lg", "outline", "Book thesis & overarching frame"),
    (re.compile(r"(^|/)(?:\d+[-_ ]+)?(cornerstone|chapter|part|act|essay|meditation|pillar)[-_ ]?.*\.md$", re.I), 91, "chapter", "md", "chapter", "Core chapter & lived mechanics"),
    (re.compile(r"(^|/)\d{2}[-_ ][a-z0-9].*\.md$", re.I), 88, "chapter", "md", "chapter", "Ordered manuscript chapter"),
    (re.compile(r"(^|/)(quotes?|quote[-_ ]?bank|aphorisms?|principles|themes|glossary|notes)\.md$", re.I), 82, "doc", "md", "notes", "Distilled quotes & working notes"),
]

BOOK_FILENAME_SIGNAL_RE = re.compile(
    r"(^|/)(?:book[-_ ]?map|manuscript|outline|toc|preface|prologue|epilogue|quotes?|quote[-_ ]?bank|"
    r"(?:\d+[-_ ]+)?(?:cornerstone|chapter|part|essay|meditation|pillar)[-_ ]?.*)\.md$",
    re.I,
)
CODE_MARKER_FILES = (
    "package.json",
    "pyproject.toml",
    "Cargo.toml",
    "go.mod",
    "Gemfile",
    "requirements.txt",
    "Makefile",
    "AGENTS.md",
    "CLAUDE.md",
)
BOOK_FOLDER_HINT_RE = re.compile(r"\b(book|books|philosophy|manuscript|novel|essays?|memoir|writing|journal|treatise)\b", re.I)

MD_LINK_RE = re.compile(r"`([A-Za-z0-9_./-]+\.md)`|\(([A-Za-z0-9_./-]+\.md)\)")


def _kw_in_text(kw: str, text: str) -> bool:
    """Match short keywords on word boundaries so e.g. 'ad'/'voc' never match 'academic' or 'reading'."""
    if len(kw) <= 3 and kw.isalpha():
        pat = _KW_REGEX_CACHE.get(kw)
        if pat is None:
            pat = re.compile(rf"\b{re.escape(kw)}\b")
            _KW_REGEX_CACHE[kw] = pat
        return bool(pat.search(text))
    return kw in text


def detect_workspace_kind(root: Path) -> str:
    """Classify a workspace archetype: 'book' (manuscript/philosophy/writing) vs 'startup' (product/code repo)."""
    try:
        resolved = root.expanduser().resolve()
    except OSError:
        return "startup"
    if not resolved.is_dir():
        return "startup"

    has_code_marker = any((resolved / m).exists() for m in CODE_MARKER_FILES)
    if has_code_marker:
        return "startup"

    md_names: list[str] = []
    code_ext_count = 0
    try:
        for entry in resolved.iterdir():
            if entry.name.startswith("."):
                continue
            if entry.is_file():
                low = entry.name.lower()
                if low.endswith(".md"):
                    md_names.append(entry.name)
                elif any(low.endswith(ext) for ext in (".py", ".js", ".ts", ".tsx", ".swift", ".go", ".rs", ".java")):
                    code_ext_count += 1
    except OSError:
        return "startup"

    if code_ext_count >= 2:
        return "startup"

    book_hits = sum(1 for name in md_names if BOOK_FILENAME_SIGNAL_RE.search(name))
    if book_hits >= 1:
        return "book"

    if BOOK_FOLDER_HINT_RE.search(resolved.name) and md_names:
        return "book"

    # Also inspect top 1-2 .md files for explicit book/chapter/cornerstone headers
    for name in md_names[:3]:
        try:
            head = (resolved / name).read_text(encoding="utf-8", errors="replace")[:900].lower()
            if any(tok in head for tok in ("book map", "## cornerstones", "## chapters", "table of contents", "manuscript", "running quote bank")):
                return "book"
        except OSError:
            pass

    return "startup"


@dataclass
class DocSummary:
    rel_path: str
    abs_path: Path
    title: str
    subtitle: str
    category: str
    size: str
    pillar_label: str
    score: float
    mtime: float
    word_count: int
    section_count: int
    summary: str
    quote: str
    full_title: str = ""
    bullets: list[str] = field(default_factory=list)
    headings: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    why_line: str = ""
    ref_reasons: dict[str, str] = field(default_factory=dict)

    @property
    def bubble_id(self) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", self.rel_path.lower()).strip("-")
        return f"md-{slug[:56]}"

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

    @property
    def freshness_status(self) -> str:
        age = max(0.0, time.time() - self.mtime)
        if age < 86400:
            return "live"
        if age < 7 * 86400:
            return "locked"
        return "next"

    def to_bubble(self) -> dict[str, Any]:
        ts = datetime.fromtimestamp(self.mtime).astimezone().isoformat(timespec="seconds")
        age = max(0.0, time.time() - self.mtime)
        return {
            "id": self.bubble_id,
            "title": self.title,
            "full_title": self.full_title or self.title,
            "subtitle": self.subtitle,
            "category": self.category,
            "status": self.freshness_status,
            "size": self.size,
            "summary": self.summary,
            "quote": self.quote,
            "bullets": self.bullets,
            "metrics": [
                {"label": "Updated", "value": self.age_label},
                {"label": "Sections", "value": str(self.section_count)},
                {"label": "Words", "value": str(self.word_count)},
            ],
            "doc_path": self.rel_path,
            "created_at": ts,
            "updated_at": ts,
            "fresh": age < 3600,
        }


_INLINE_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_INLINE_FMT_RE = re.compile(r"[`*_~]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_LIST_NUM_RE = re.compile(r"^\d+\.\s+")
_LIST_PREFIX_RE = re.compile(r"^([-*]|\d+\.)\s+")
_MD_REF_STRIP_RE = re.compile(r"`[^`]+\.md`|\([^)]+\.md\)")
_DATE_PAREN_RE = re.compile(r"\s*\([^)]*202\d[^)]*\)\s*$")
_KW_REGEX_CACHE: dict[str, re.Pattern[str]] = {}

_DOC_CACHE_LOCK = threading.Lock()
_PARSED_DOC_CACHE: dict[str, tuple[int, int, str, str, dict[str, Any] | None]] = {}
_WS_META_CACHE: dict[str, tuple[int, str, str]] = {}  # root_str -> (root_mtime_ns, brand, ws_kind)
_SCAN_RESULT_CACHE: dict[tuple[str, int], tuple[tuple[Any, ...], str, str, int, list[DocSummary]]] = {}


def _strip_md_inline(text: str) -> str:
    s = _INLINE_LINK_RE.sub(r"\1", text)
    s = _INLINE_FMT_RE.sub("", s)
    return _MULTI_SPACE_RE.sub(" ", s).strip()


def _shorten(text: str, max_len: int) -> str:
    s = _strip_md_inline(text)
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip(" .,;:-") + "…"


def _brand_for_workspace(root: Path) -> str:
    """Resolve clean product/project name for a workspace (e.g. 'acme-app', 'SpareMonitor')."""
    for fname in ("AGENTS.md", "README.md"):
        p = root / fname
        if p.is_file():
            try:
                head = p.read_text(encoding="utf-8", errors="replace")[:1500]
                m = re.search(r"public brand name:\*{0,2}\s*`?([a-z0-9._-]+)`?", head, re.I)
                if m:
                    return m.group(1)
            except OSError:
                pass
    for fname in ("BOOK_MAP.md", "BOOK-MAP.md", "OUTLINE.md", "TOC.md"):
        p = root / fname
        if p.is_file():
            try:
                head = p.read_text(encoding="utf-8", errors="replace")[:500]
                m = re.search(r"^#\s+(.+?)\s*(?:[—–:-]\s*(?:book\s*map|outline|table\s*of\s*contents|toc))\s*$", head, re.I | re.M)
                if m:
                    clean_b = _strip_md_inline(m.group(1)).strip()
                    if 2 <= len(clean_b) <= 40:
                        return clean_b
            except OSError:
                pass
    name = root.name
    if name.lower() == "mindboard":
        return "SpareMonitor"
    return name


def _pretty_title(rel_path: str, h1: str, brand: str = "") -> str:
    norm = rel_path.replace("\\", "/").lower()
    prefix = f"{brand} · " if brand else ""

    # Crisp, unmistakable titles for core anchor files (startup & book workspaces!)
    if norm in ("book_map.md", "book-map.md") or norm.endswith(("/book_map.md", "/book-map.md")):
        return "Book Map"
    if norm == "agents.md":
        return f"{prefix}Brain & Rules" if prefix else "Brain & Rules"
    if norm == "readme.md":
        return f"{prefix}Overview" if prefix else "Overview"
    if norm == "design_philosophy.md":
        return f"{prefix}Design Laws" if prefix else "Design Laws"
    if norm.endswith("/launch_story.md") or norm == "launch_story.md":
        return f"{prefix}Launch Story" if prefix else "Launch Story"
    if norm.endswith("/handoff.md"):
        return f"{prefix}Handoff Baton" if prefix else "Handoff Baton"
    if norm.endswith("/roadmap.md"):
        return f"{prefix}Roadmap" if prefix else "Roadmap"
    if "north-star" in norm or "north_star" in norm:
        return f"{prefix}North Star" if prefix else "North Star"
    if "clip-pipeline" in norm or "clip_pipeline" in norm:
        return f"{prefix}Clip Pipeline" if prefix else "Clip Pipeline"

    if h1:
        cleaned = _strip_md_inline(h1)
        cleaned = re.sub(r"\s*\([^)]*202\d[^)]*\)\s*$", "", cleaned).strip()
        # Keep short clear titles intact; strip redundant leading book/brand prefix (apostrophe-insensitive!)
        if brand:
            brand_pat = re.sub(r"['’]", "['’]?", re.escape(brand))
            cleaned = re.sub(rf"^{brand_pat}\s*(?:[·—–:-]\s*|\s+)", "", cleaned, flags=re.I).strip()
            # Also match folder-style stripped apostrophe e.g. "Founders Notes" vs "Founder's Notes"
            plain_brand = re.sub(r"[^a-z0-9]+", "", brand.lower())
            if " — " in cleaned or " - " in cleaned:
                left_part, right_part = re.split(r"\s+[—–-]\s+", cleaned, maxsplit=1)
                if re.sub(r"[^a-z0-9]+", "", left_part.lower()) == plain_brand and right_part.strip():
                    cleaned = right_part.strip()
        # Cleanly shorten numbered book chapter/cornerstone titles (e.g. "Cornerstone I: The Unarmored Face & ..." -> "I · The Unarmored Face")
        cm = re.match(r"^(?:Cornerstone|Chapter|Part|Essay)\s+([IVXLC\d]+)\s*[:—–-]\s*(.+)$", cleaned, re.I)
        if cm:
            num, rest = cm.group(1), cm.group(2).strip()
            rest = re.split(r"\s*[&|—–]\s*", rest, maxsplit=1)[0].strip()
            cleaned = f"{num} · {rest}"
        if len(cleaned) > 28:
            words = cleaned.split()
            acc: list[str] = []
            for w in words:
                if len(" ".join([*acc, w])) > 28 and acc:
                    break
                acc.append(w)
            cleaned = " ".join(acc)
        return cleaned.strip(" ·—:-") or Path(rel_path).stem
    stem = Path(rel_path).stem
    stem = re.sub(r"^\d{4}-\d{2}-\d{2}[-_]", "", stem)
    return _shorten(stem.replace("-", " ").replace("_", " ").title(), 26)


def _classify_doc(rel_path: str, content_head: str, *, workspace_kind: str = "startup") -> tuple[float, str, str, str, str]:
    """Return (importance_score, category, size, pillar_label, why_hint)."""
    norm = rel_path.replace("\\", "/")
    depth = norm.count("/")
    score = 45.0 - depth * 6.0

    if workspace_kind == "book":
        for pat, boost, cat, size, label, why in BOOK_ANCHOR_RULES:
            if pat.search(norm):
                return float(boost) - max(0, depth - 1) * 4.0, cat, size, label, why
        # Default for other .md files inside a book workspace: chapter if numbered/long, else doc
        low = norm.lower()
        if re.match(r"^(?:chapters?|parts?|cornerstones?|essays?)/", low):
            return 84.0, "chapter", "md", "chapter", "Manuscript chapter"
        return 68.0, "doc", "md", "notes", "Book notes & draft"

    # Directory signals
    low = norm.lower()
    if low.startswith("docs/guides/"):
        score += 12
    elif low.startswith("docs/") and depth == 1:
        score += 18
    elif low.startswith("docs/briefs/") or low.startswith("docs/research/"):
        score += 4
    elif low.startswith("docs/superpowers/plans/") or low.startswith("docs/superpowers/reports/"):
        score -= 10
    elif low.startswith("docs/superpowers/specs/"):
        score += 8

    for pat, boost, cat, size, label, why in ANCHOR_RULES:
        if pat.search(norm):
            return float(boost) - max(0, depth - 2) * 5.0, cat, size, label, why

    # Fallback keyword classification from path + heading/intro
    hay = f"{norm.lower()} {content_head[:900].lower()}"
    best_cat = "doc"
    best_hits = 0
    for cat, kws in CATEGORY_KEYWORDS:
        hits = sum(1 for kw in kws if _kw_in_text(kw, hay))
        if hits > best_hits:
            best_hits = hits
            best_cat = cat

    size = "md" if score >= 52 else "sm"
    label = best_cat if best_cat != "doc" else "doc"
    return score + min(best_hits * 3.0, 12.0), best_cat, size, label, ""


def parse_markdown_doc(
    workspace_root: Path,
    file_path: Path,
    *,
    brand: str = "",
    workspace_kind: str = "startup",
    st_result: os.stat_result | None = None,
    rel_path_override: str = "",
) -> DocSummary | None:
    try:
        rel_path = rel_path_override or file_path.relative_to(workspace_root).as_posix()
        st = st_result if st_result is not None else file_path.stat()
    except OSError:
        return None

    cache_key = str(file_path)
    mtime_ns = st.st_mtime_ns
    fsize = st.st_size
    static_rec: dict[str, Any] | None = None
    cache_hit = False
    with _DOC_CACHE_LOCK:
        cached = _PARSED_DOC_CACHE.get(cache_key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == fsize and cached[2] == brand and cached[3] == workspace_kind:
            static_rec = cached[4]
            cache_hit = True

    if not cache_hit:
        try:
            raw = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

        if not raw.strip():
            with _DOC_CACHE_LOCK:
                _PARSED_DOC_CACHE[cache_key] = (mtime_ns, fsize, brand, workspace_kind, None)
            return None

        lines = raw.splitlines()
        h1 = ""
        headings: list[str] = []
        paragraphs: list[str] = []
        bullets: list[str] = []
        quote = ""
        in_code = False
        para_buf: list[str] = []

        def flush_para() -> None:
            if para_buf:
                joined = _strip_md_inline(" ".join(para_buf))
                if len(joined) >= 20:
                    paragraphs.append(joined)
                para_buf.clear()

        for line in lines[:240]:
            s = line.strip()
            if s.startswith("```"):
                flush_para()
                in_code = not in_code
                continue
            if in_code:
                continue
            if not s:
                flush_para()
                continue
            if s.startswith("# ") and not h1:
                flush_para()
                h1 = s[2:].strip()
                continue
            if s.startswith("## "):
                flush_para()
                headings.append(_strip_md_inline(s[3:].strip()))
                continue
            if s.startswith("### "):
                flush_para()
                if len(headings) < 8:
                    headings.append(_strip_md_inline(s[4:].strip()))
                continue
            if s.startswith("> ") and not quote:
                flush_para()
                q = _strip_md_inline(s[2:].strip())
                if len(q) >= 12:
                    quote = _shorten(q, 180)
                continue
            if s.startswith(("- ", "* ")) or _LIST_NUM_RE.match(s):
                flush_para()
                item = _LIST_PREFIX_RE.sub("", s)
                clean_item = _shorten(item, 130)
                if clean_item and len(bullets) < 6:
                    bullets.append(clean_item)
                continue
            if s.startswith("|") or s.startswith("---"):
                flush_para()
                continue
            para_buf.append(s)
        flush_para()

        static_score, category, size, pillar_label, why_hint = _classify_doc(
            rel_path, raw[:1000], workspace_kind=workspace_kind
        )
        words = len(raw.split())
        if words < 25:
            static_score -= 15.0

        refs: list[str] = []
        seen_refs: set[str] = set()
        ref_reasons: dict[str, str] = {}
        if ".md" in raw:
            for line in lines:
                if ".md" not in line:
                    continue
                for m in MD_LINK_RE.finditer(line):
                    ref = (m.group(1) or m.group(2) or "").strip().lstrip("./")
                    if ref and ref != rel_path and ref not in seen_refs:
                        seen_refs.add(ref)
                        refs.append(ref)
                        ctx_clean = _shorten(_MD_REF_STRIP_RE.sub("", line), 95)
                        if len(ctx_clean) >= 12:
                            ref_reasons[ref] = ctx_clean

        title = _pretty_title(rel_path, h1, brand=brand)
        full_title = _strip_md_inline(h1) if h1 else title
        full_title = _DATE_PAREN_RE.sub("", full_title).strip() or title
        fallback_summary = (
            f"Live manuscript document at {rel_path}."
            if workspace_kind == "book"
            else f"Live startup markdown document at {rel_path}."
        )
        summary = _shorten(paragraphs[0], 240) if paragraphs else (quote or fallback_summary)
        if not bullets and headings:
            bullets = [f"Section: {h}" for h in headings[:5]]
        why_line = why_hint or (_shorten(headings[0], 30) if headings else Path(rel_path).name)

        static_rec = {
            "rel_path": rel_path,
            "title": title,
            "full_title": full_title,
            "category": category,
            "size": size,
            "pillar_label": pillar_label,
            "static_score": static_score,
            "word_count": words,
            "section_count": max(1, len(headings)),
            "summary": summary,
            "quote": quote,
            "bullets": bullets,
            "headings": headings,
            "references": refs,
            "why_line": why_line,
            "ref_reasons": ref_reasons,
        }
        with _DOC_CACHE_LOCK:
            if len(_PARSED_DOC_CACHE) > 4096:
                _PARSED_DOC_CACHE.clear()
            _PARSED_DOC_CACHE[cache_key] = (mtime_ns, fsize, brand, workspace_kind, static_rec)

    if static_rec is None:
        return None

    now_ts = time.time()
    age_secs = max(0.0, now_ts - st.st_mtime)
    base_score = float(static_rec["static_score"])
    if age_secs < 3600:
        base_score += 12.0
    elif age_secs < 86400:
        base_score += 7.0
    elif age_secs < 7 * 86400:
        base_score += 3.0

    secs_int = int(age_secs)
    if secs_int < 60:
        age_label = "just now"
    elif secs_int < 3600:
        age_label = f"{secs_int // 60}m ago"
    elif secs_int < 86400:
        age_label = f"{secs_int // 3600}h ago"
    else:
        age_label = f"{secs_int // 86400}d ago"

    why_line = static_rec["why_line"]
    return DocSummary(
        rel_path=static_rec["rel_path"],
        abs_path=file_path,
        title=static_rec["title"],
        subtitle=f"{why_line} · {age_label}",
        category=static_rec["category"],
        size=static_rec["size"],
        pillar_label=static_rec["pillar_label"],
        score=base_score,
        mtime=st.st_mtime,
        word_count=static_rec["word_count"],
        section_count=static_rec["section_count"],
        summary=static_rec["summary"],
        quote=static_rec["quote"],
        full_title=static_rec["full_title"],
        bullets=list(static_rec["bullets"]),
        headings=list(static_rec["headings"]),
        references=list(static_rec["references"]),
        why_line=why_line,
        ref_reasons=dict(static_rec["ref_reasons"]),
    )


def _format_doc_age(mtime: float, now_ts: float) -> str:
    secs_int = max(0, int(now_ts - mtime))
    if secs_int < 60:
        return "just now"
    if secs_int < 3600:
        return f"{secs_int // 60}m ago"
    if secs_int < 86400:
        return f"{secs_int // 3600}h ago"
    return f"{secs_int // 86400}d ago"


def _clone_docs_with_fresh_age(docs: list[DocSummary], max_docs: int, now_ts: float) -> list[DocSummary]:
    out: list[DocSummary] = []
    for idx, d in enumerate(docs[:max_docs]):
        c = copy.copy(d)
        c.subtitle = f"{c.why_line} · {_format_doc_age(c.mtime, now_ts)}"
        if idx < 4 and c.score >= 88:
            c.size = "lg"
        elif idx < 10 and c.score >= 65:
            c.size = "md"
        else:
            c.size = "sm"
        out.append(c)
    return out


# Fast directory-tree mtime gate: maps root_str -> (watched_dirs, dir_mtime_sig, md_mtime_sig, brand, ws_kind, ranked_docs)
_FAST_DIR_GATE_CACHE: dict[str, tuple[list[str], tuple[int, ...], tuple[tuple[str, int, int], ...], str, str, list[DocSummary]]] = {}


def get_workspace_meta_cached(workspace_root: Path) -> tuple[str, str]:
    """Return cached `(brand, workspace_kind)` gated on root directory `st_mtime_ns`."""
    root = workspace_root.expanduser().resolve()
    root_str = str(root)
    try:
        root_mtime_ns = os.stat(root_str).st_mtime_ns
    except OSError:
        return (root.name or "Project", "software")
    with _DOC_CACHE_LOCK:
        ws_meta = _WS_META_CACHE.get(root_str)
    if ws_meta is not None and ws_meta[0] == root_mtime_ns:
        return (ws_meta[1], ws_meta[2])
    brand = _brand_for_workspace(root)
    ws_kind = detect_workspace_kind(root)
    with _DOC_CACHE_LOCK:
        _WS_META_CACHE[root_str] = (root_mtime_ns, brand, ws_kind)
    return (brand, ws_kind)


def scan_startup_docs(workspace_root: Path, *, max_docs: int = 14) -> list[DocSummary]:
    """Discover and rank the most important startup/book .md files in a workspace (dir-mtime gated & zero-fragmentation cached)."""
    root = workspace_root.expanduser().resolve()
    try:
        root_st = os.stat(root)
    except OSError:
        return []
    if not os.path.isdir(root):
        return []

    root_str = str(root)
    now_ts = time.time()

    # Uncommon Win A: Directory-mtime vector fast-gate (<0.3ms, 0 os.scandir calls when zero dirs or tracked .md files changed!)
    with _DOC_CACHE_LOCK:
        fast_hit = _FAST_DIR_GATE_CACHE.get(root_str)
    if fast_hit is not None:
        w_dirs, prev_dir_sig, prev_md_sig, prev_brand, prev_kind, prev_ranked = fast_hit
        try:
            cur_dir_sig = tuple(os.stat(d).st_mtime_ns for d in w_dirs)
            if cur_dir_sig == prev_dir_sig:
                md_ok = True
                for p_str, p_mt, p_sz in prev_md_sig:
                    st_m = os.stat(p_str)
                    if st_m.st_mtime_ns != p_mt or st_m.st_size != p_sz:
                        md_ok = False
                        break
                if md_ok:
                    return _clone_docs_with_fresh_age(prev_ranked, max_docs, now_ts)
        except OSError:
            pass

    with _DOC_CACHE_LOCK:
        ws_meta = _WS_META_CACHE.get(root_str)
    if ws_meta is not None and ws_meta[0] == root_st.st_mtime_ns:
        _, brand, ws_kind = ws_meta
    else:
        brand = _brand_for_workspace(root)
        ws_kind = detect_workspace_kind(root)
        with _DOC_CACHE_LOCK:
            _WS_META_CACHE[root_str] = (root_st.st_mtime_ns, brand, ws_kind)

    md_entries: list[tuple[str, str, os.stat_result]] = []
    watched_dirs: list[str] = []

    def _walk_scandir(dir_str: str, rel_prefix: str, depth: int) -> None:
        watched_dirs.append(dir_str)
        try:
            with os.scandir(dir_str) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth < 4 and name not in SKIP_DIRS:
                                next_rel = f"{rel_prefix}/{name}" if rel_prefix else name
                                _walk_scandir(entry.path, next_rel, depth + 1)
                        elif name.lower().endswith(".md") and entry.is_file(follow_symlinks=True):
                            rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
                            if SKIP_PATH_COMBINED_RE.search(rel_posix):
                                continue
                            st_e = entry.stat(follow_symlinks=True)
                            md_entries.append((entry.path, rel_posix, st_e))
                    except OSError:
                        continue
        except OSError:
            return

    _walk_scandir(root_str, "", 0)

    md_entries.sort(key=lambda item: item[1])
    scan_sig = tuple((p_str, st_e.st_mtime_ns, st_e.st_size) for p_str, _, st_e in md_entries)
    try:
        dir_sig = tuple(os.stat(d).st_mtime_ns for d in watched_dirs)
    except OSError:
        dir_sig = ()

    with _DOC_CACHE_LOCK:
        cached_scan = _SCAN_RESULT_CACHE.get((root_str, 0))
    if (
        cached_scan is not None
        and cached_scan[0] == scan_sig
        and cached_scan[1] == brand
        and cached_scan[2] == ws_kind
    ):
        ranked_cached = cached_scan[4]
        with _DOC_CACHE_LOCK:
            _FAST_DIR_GATE_CACHE[root_str] = (watched_dirs, dir_sig, scan_sig, brand, ws_kind, ranked_cached)
        return _clone_docs_with_fresh_age(ranked_cached, max_docs, now_ts)

    candidates: list[tuple[DocSummary, tuple[int, int]]] = []
    for entry_path, rel_posix, st_e in md_entries:
        parsed = parse_markdown_doc(
            root,
            Path(entry_path),
            brand=brand,
            workspace_kind=ws_kind,
            st_result=st_e,
            rel_path_override=rel_posix,
        )
        if parsed is not None:
            candidates.append((parsed, (st_e.st_dev, st_e.st_ino)))

    # Sort by importance score descending, then recency descending
    candidates.sort(key=lambda pair: (pair[0].score, pair[0].mtime), reverse=True)

    # Deduplicate symlinked / identical-inode docs (e.g. CLAUDE.md -> AGENTS.md) with zero realpath syscalls
    picked: list[DocSummary] = []
    seen_inodes: set[tuple[int, int]] = set()
    for doc, inode_key in candidates:
        if inode_key[1] and inode_key in seen_inodes:
            continue
        seen_inodes.add(inode_key)
        picked.append(doc)
        if len(picked) >= 32:
            break

    with _DOC_CACHE_LOCK:
        _SCAN_RESULT_CACHE[(root_str, 0)] = (scan_sig, brand, ws_kind, 0, [copy.copy(d) for d in picked])
        _FAST_DIR_GATE_CACHE[root_str] = (watched_dirs, dir_sig, scan_sig, brand, ws_kind, [copy.copy(d) for d in picked])

    return _clone_docs_with_fresh_age(picked, max_docs, now_ts)


def _causal_edge_for_doc(doc: DocSummary, *, is_ref: bool = False) -> str:
    """Return a crisp, non-vague 2-4 word causal edge label (never 'doc' or 'refs')."""
    role = doc.pillar_label.lower()
    if is_ref:
        verb_map = {
            "clips": "feeds clip scripts",
            "north star": "grounded in thesis",
            "roadmap": "tracks launch gates",
            "handoff": "active shift baton",
            "brain": "enforces core rules",
            "philosophy": "sets UX philosophy",
            "platform": "specs architecture",
            "spec": "defines tech spec",
            "econ": "backs unit econ",
            "growth": "backs buyer voice",
            "ops": "gates deploy QA",
            "guardrail": "sets red-lines",
            "guide": "guides execution",
            "book map": "maps all cornerstones",
            "outline": "frames the book",
            "chapter": "builds core chapter",
            "notes": "captures quotes & notes",
        }
        return verb_map.get(role, _shorten(doc.why_line, 24).lower())
    return _shorten(doc.why_line, 24).lower()


def build_startup_docs_board(
    workspace_root: Path,
    *,
    board_id: str = "docs",
    max_docs: int = 14,
    enable_ai: bool = False,
    on_ai_ready: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Synthesize a live spatial board of a startup's important Markdown files."""
    root = workspace_root.expanduser().resolve()
    now_str = datetime.now().astimezone().isoformat(timespec="seconds")
    docs = scan_startup_docs(root, max_docs=max_docs)
    repo_label = root.name

    # Try to read product/brand name & workspace archetype
    brand_label = _brand_for_workspace(root)
    ws_kind = detect_workspace_kind(root)
    is_book = ws_kind == "book"

    bubbles: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []

    if not docs:
        return {
            "id": board_id,
            "title": f"Startup MDs · {brand_label}",
            "subtitle": f"No Markdown files found yet in {root}",
            "workspace_root": str(root),
            "watched_docs": [],
            "auto_docs": True,
            "readonly": True,
            "updated_at": now_str,
            "bubbles": [
                {
                    "id": "startup-hub",
                    "title": f"{brand_label} · Docs",
                    "subtitle": "Add a README.md or ROADMAP.md to pop bubbles",
                    "category": "thesis",
                    "status": "live",
                    "size": "xl",
                    "summary": f"Watching {root} for important startup Markdown docs. Create or edit any .md file and it will spring onto this canvas automatically.",
                    "bullets": [],
                    "metrics": [{"label": "Docs", "value": "0"}],
                    "doc_path": "",
                    "created_at": now_str,
                    "updated_at": now_str,
                    "fresh": True,
                }
            ],
            "links": [],
        }

    fresh_count = sum(1 for d in docs if (time.time() - d.mtime) < 86400)
    pillars = sorted({d.category for d in docs})

    const_ai: dict[str, Any] | None = None
    ai_status = "local"
    if enable_ai:
        const_items = [
            {
                "id": d.bubble_id,
                "category": d.category,
                "title": d.title,
                "hint": f"{d.rel_path} — {d.why_line}. {d.summary[:120]}",
            }
            for d in docs[:10]
        ]
        const_ai = get_cached_constellation_summary(
            f"docs:{root.name}",
            brand_label,
            "",
            [],
            [d.rel_path for d in docs if (time.time() - d.mtime) < 86400],
            const_items,
            repo_root=str(root),
            repo_kind=ws_kind,
            trigger_async=True,
            on_ready=on_ai_ready,
        )
        if const_ai:
            ai_status = "ready"
        elif detect_provider(str(root)):
            ai_status = "synthesizing"

    edge_reasons = (const_ai or {}).get("edge_reasons") or {}

    # Center Hub bubble
    bubbles.append(
        {
            "id": "startup-hub",
            "title": f"{brand_label} · Book Map" if is_book else f"{brand_label} · Startup MDs",
            "subtitle": (const_ai or {}).get("headline") or (f"{len(docs)} manuscript files · {fresh_count} updated today" if is_book else f"{len(docs)} core docs · {fresh_count} updated today"),
            "category": "book" if is_book else "thesis",
            "repo_kind": ws_kind,
            "status": "live",
            "size": "xl",
            "summary": (const_ai or {}).get("together") or (
                f"Living manuscript map over {root}. Every cornerstone, chapter, and quote note stays synced live on the canvas."
                if is_book
                else f"Living single source of truth over {root}. Every critical Markdown doc pops onto the canvas, cross-links with explicit causal reasons, and edits live in the peek window."
            ),
            "hub_synthesis": {
                "ai_status": ai_status,
                "provider": (const_ai or {}).get("provider", ""),
                "headline": (const_ai or {}).get("headline", ""),
                "together": (const_ai or {}).get("together", ""),
                "edge_reasons": edge_reasons,
            },
            "bullets": [f"[{d.category}] {d.title} — {d.why_line} ({d.age_label})" for d in docs[:6]],
            "metrics": [
                {"label": "Core MDs", "value": str(len(docs))},
                {"label": "Fresh (<24h)", "value": str(fresh_count)},
                {"label": "Pillars", "value": str(len(pillars))},
            ],
            "doc_path": docs[0].rel_path,
            "created_at": now_str,
            "updated_at": now_str,
            "fresh": fresh_count > 0,
        }
    )

    by_rel: dict[str, DocSummary] = {d.rel_path: d for d in docs}
    by_name: dict[str, DocSummary] = {}
    for d in docs:
        by_name.setdefault(Path(d.rel_path).name.lower(), d)

    # Group non-anchor docs under the top doc of their pillar with explicit causal edge labels
    pillar_anchor: dict[str, str] = {}
    for d in docs:
        bubbles.append(d.to_bubble())
        er = edge_reasons.get(d.bubble_id) or {}
        edge_lbl = er.get("edge") or _causal_edge_for_doc(d, is_ref=False)
        why_txt = er.get("why") or d.why_line
        if d.category not in pillar_anchor:
            pillar_anchor[d.category] = d.bubble_id
            links.append({"source": "startup-hub", "target": d.bubble_id, "label": edge_lbl, "why": why_txt})
        else:
            links.append({"source": pillar_anchor[d.category], "target": d.bubble_id, "label": edge_lbl, "why": why_txt})

    # Add true Markdown cross-reference threads with specific causal labels (never vague "refs"!)
    seen_edges: set[tuple[str, str]] = {(l["source"], l["target"]) for l in links}
    seen_edges |= {(l["target"], l["source"]) for l in links}
    for d in docs:
        for ref in d.references:
            target = by_rel.get(ref) or by_name.get(Path(ref).name.lower())
            if target and target.bubble_id != d.bubble_id:
                pair = (d.bubble_id, target.bubble_id)
                if pair not in seen_edges:
                    seen_edges.add(pair)
                    seen_edges.add((target.bubble_id, d.bubble_id))
                    er = edge_reasons.get(target.bubble_id) or {}
                    ref_lbl = er.get("edge") or _causal_edge_for_doc(target, is_ref=True)
                    ref_why = d.ref_reasons.get(ref) or er.get("why") or f"Cited by {d.title} for {target.why_line.lower()}"
                    links.append({"source": d.bubble_id, "target": target.bubble_id, "label": ref_lbl, "why": ref_why})

    return {
        "id": board_id,
        "title": f"Book · {brand_label}" if is_book else f"Startup MDs · {brand_label}",
        "subtitle": f"Auto-popped from {root} — click any bubble to read & edit live",
        "workspace_root": str(root),
        "repo_kind": ws_kind,
        "watched_docs": [d.rel_path for d in docs],
        "auto_docs": True,
        "readonly": True,
        "updated_at": now_str,
        "bubbles": bubbles,
        "links": links,
    }


def _clean_md_inline(text: str) -> str:
    """Strip Markdown inline formatting, raw job UUIDs, deep file paths, and em dashes into crisp human text."""
    s = (text or "").strip()
    if not s:
        return ""
    s = re.sub(r"!\[([^\]]*)\]\([^)]+\)", "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"__([^_]+)__", r"\1", s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", s)
    # Strip ugly pixel-dim + job UUID plumbing and standalone UUIDs from human-facing cards
    s = re.sub(r"\(\s*\d{3,4}\s*[x×]\s*\d{3,4}\s*,\s*job\s+[0-9a-f-]{8,}\s*\)", "", s, flags=re.IGNORECASE)
    s = re.sub(r",?\s*\bjob\s+[0-9a-f]{8}-[0-9a-f-]{12,}\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "", s, flags=re.IGNORECASE)
    # Turn ugly deep file paths in prose (e.g. assets/images/preview.png or /Users/.../file.png) into clean filenames
    s = re.sub(
        r"(?:(?:/Users/[^\s),;]+)|(?:(?:data|docs|web|landing|companion|scripts|assets|refrences)/[^\s),;]+))/([^\s/),;]+\.[a-z0-9]{2,5})",
        r"\1",
        s,
        flags=re.IGNORECASE,
    )
    # Never emit em dashes in human-facing summaries/trees
    s = re.sub(r"\s*—\s*", ", ", s)
    s = s.replace("—", ", ")
    s = re.sub(r"\(\s*,?\s*\)", "", s)
    s = re.sub(r"\s+([.,;:!?])", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _clip_clean(text: str, limit: int) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if len(s) <= limit:
        return s
    cut = s[: max(1, limit - 1)].rsplit(" ", 1)[0].rstrip(" ,;:-—")
    if len(cut) < int(limit * 0.45):
        cut = s[: max(1, limit - 1)].rstrip()
    return cut + "…"


def _first_sentence(text: str, limit: int = 128) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if not s:
        return ""
    m = re.match(r"^(.{24,}?[.!?])(?:\s|$)", s)
    if m and len(m.group(1)) <= limit:
        return m.group(1)
    return _clip_clean(s, limit)


def _infer_topic_badge_and_tone(title: str, body_text: str) -> tuple[str, str]:
    low = f"{title} {body_text[:280]}".lower()
    t_low = title.lower()
    # Alert / contradiction / blocker gets unmistakable priority styling
    if any(k in t_low for k in ("contradiction", "conflict", "warning", "blocker", "flagged", "bug", "issue", "risk")) or "⚠️" in body_text:
        if any(k in t_low for k in ("contradiction", "conflict", "bug", "issue", "blocker")):
            return ("FIX", "alert")
    # Explicit leading numbering like "01 — Live Proof" or "1. Kill the Dead..."
    m_num = re.match(r"^(?:part\s*)?0?(\d{1,2})\b", t_low.strip())
    if m_num:
        num = m_num.group(1).zfill(2)
        if "part 2" in t_low or "bio door" in t_low:
            return ("BIO", "conversion")
        if "contradiction" in t_low:
            return ("FIX", "alert")
        tone = "default"
        if any(k in t_low for k in ("creator", "scale", "econ", "pricing", "prepaid", "revenue", "monetiz")):
            tone = "business"
        elif any(k in t_low for k in ("hero", "bio", "start", "conversion", "proof", "cta")):
            tone = "conversion"
        elif any(k in t_low for k in ("trust", "compliance", "faq", "privacy", "safety", "guardrail")):
            tone = "trust"
        return (num, tone)
    if "hero" in t_low:
        return ("HERO", "conversion")
    if "nav" in t_low or "meta" in t_low:
        return ("NAV", "default")
    if "bio door" in t_low:
        return ("BIO", "conversion")
    if "start" in t_low or "cta" in t_low or "gate" in t_low:
        return ("CTA", "conversion")
    if "faq" in t_low or "footer" in t_low:
        return ("FAQ", "trust")
    if "overview" in t_low or "two doors" in low:
        return ("MAP", "business")
    if any(k in t_low for k in ("creator", "pricing", "econ", "business", "platform")):
        return ("BIZ", "business")
    if any(k in t_low for k in ("trust", "privacy", "compliance", "rule", "guardrail")):
        return ("SAFE", "trust")
    if "⚠️" in body_text or "flagged" in low:
        return ("FLAG", "alert")
    return ("TOPIC", "default")


def _infer_branch_kind(label: str, text: str = "") -> str:
    lbl = (label or "").lower()
    if any(k in lbl for k in ("contradiction", "flagged", "⚠️", "warning", "pain", "risk", "watch out", "blocker", "vs.")):
        return "warning"
    if any(k in lbl for k in ("easy fix", "fix", "solution", "next move", "decision", "why sparemonitor", "why mindboard", "action")):
        return "fix"
    if any(k in lbl for k in ("drives conversion", "conversion", "hook", "cta", "launch video", "demo shot")):
        return "conversion"
    if any(k in lbl for k in ("establishes the business", "business", "yc", "moat", "unit econ", "monetiz", "scale")):
        return "business"
    if any(k in lbl for k in ("live copy", "copy", "quote", "faq", "spec card", "packs")):
        return "copy"
    if any(k in lbl for k in ("what it does", "overview", "context", "summary")):
        return "info"
    low = f"{lbl} {(text or '')[:120]}".lower()
    if any(k in low for k in ("contradiction", "flagged", "⚠️", "warning")):
        return "warning"
    return "info"


def _parse_topic_branches(lines: list[str], topic_title: str) -> tuple[str, list[dict[str, Any]]]:
    """Convert raw section lines into structured horizontal branches (zero raw Markdown walls)."""
    branches: list[dict[str, Any]] = []
    headline = ""

    quote_items: list[dict[str, str]] = []
    plain_bullets: list[dict[str, Any]] = []
    para_lines: list[str] = []
    table_rows: list[list[str]] = []
    sub_heading: str = ""
    sub_items: list[dict[str, str]] = []

    def flush_sub() -> None:
        nonlocal sub_heading, sub_items
        if sub_heading and sub_items:
            preview = sub_items[0].get("v") or sub_items[0].get("k") or ""
            branches.append(
                {
                    "id": re.sub(r"[^a-z0-9]+", "-", sub_heading.lower()).strip("-")[:32] or "sub",
                    "kind": _infer_branch_kind(sub_heading, preview),
                    "label": sub_heading,
                    "preview": _first_sentence(preview, 118),
                    "detail": "",
                    "items": sub_items,
                }
            )
        sub_heading = ""
        sub_items = []

    def flush_table() -> None:
        nonlocal table_rows
        if len(table_rows) >= 2:
            headers = table_rows[0]
            rows = table_rows[1:]
            items = []
            for r in rows[:20]:
                k = r[0] if r else ""
                rest = [f"{headers[idx]}: {r[idx]}" if idx < len(headers) and headers[idx] else r[idx] for idx in range(1, len(r)) if r[idx]]
                if k or rest:
                    items.append({"k": k, "v": " · ".join(rest)})
            if items:
                branches.append(
                    {
                        "id": "table",
                        "kind": "business",
                        "label": "Breakdown",
                        "preview": f"{len(items)} rows · {items[0]['k']}",
                        "detail": "",
                        "items": items,
                    }
                )
        table_rows = []

    def flush_quotes() -> None:
        nonlocal quote_items, headline
        if not quote_items:
            return
        # Pick the sharpest copy line as the topic's headline
        if not headline:
            for qi in quote_items:
                if qi["k"].lower() in ("h1", "h2", "h3", "title"):
                    headline = qi["v"]
                    break
            if not headline:
                headline = quote_items[0]["v"] or quote_items[0]["k"]
        is_faq = "faq" in topic_title.lower() or all(re.match(r"^\d+\.", qi["k"]) or qi["k"].endswith("?") for qi in quote_items[:3])
        lbl = "FAQ Answers" if is_faq else "Live Copy"
        branches.append(
            {
                "id": "live-copy",
                "kind": "copy",
                "label": lbl,
                "preview": _first_sentence(quote_items[0]["v"] or quote_items[0]["k"], 120),
                "detail": "",
                "items": quote_items,
            }
        )
        quote_items = []

    i = 0
    while i < len(lines):
        raw = lines[i]
        s = raw.strip()
        if not s or re.match(r"^[-*_]{3,}$", s) or re.match(r"^!\[[^\]]*\]\([^)]+\)$", s):
            flush_table()
            i += 1
            continue

        # #### Sub-heading inside a topic
        m_h4 = re.match(r"^#{4,6}\s+(.+)$", s)
        if m_h4:
            flush_quotes()
            flush_table()
            flush_sub()
            sub_heading = _clean_md_inline(m_h4.group(1))
            i += 1
            continue

        # Markdown table row
        if s.startswith("|") and s.endswith("|"):
            cells = [_clean_md_inline(c) for c in s.strip("|").split("|")]
            if not all(re.match(r"^:?-{2,}:?$", c.replace(" ", "")) for c in cells if c):
                table_rows.append(cells)
            i += 1
            continue
        else:
            flush_table()

        # Blockquote line (e.g. Live Copy blocks, packs, FAQ items)
        if s.startswith(">"):
            q = s.lstrip(">").strip()
            if q:
                # Labeled copy line: **H1:** `text`
                m_kv = re.match(r"^\*\*([^*:]+):?\*\*:?\s*(.*)$", q)
                m_qbul = re.match(r"^[-*]\s+(.+)$", q)
                m_qnum = re.match(r"^(\d+)\.\s+(.+)$", q)
                if m_kv:
                    k = _clean_md_inline(m_kv.group(1)).rstrip(":")
                    v = _clean_md_inline(m_kv.group(2))
                    if v:
                        quote_items.append({"k": k, "v": v})
                    else:
                        # Group header inside blockquote (e.g. **Packs:** / **Spec Card:**)
                        quote_items.append({"k": k, "v": ""})
                elif m_qbul:
                    body = _clean_md_inline(m_qbul.group(1))
                    if " — " in body:
                        k, v = body.split(" — ", 1)
                        quote_items.append({"k": k.strip(), "v": v.strip()})
                    elif ": " in body:
                        k, v = body.split(": ", 1)
                        quote_items.append({"k": k.strip(), "v": v.strip()})
                    else:
                        quote_items.append({"k": "•", "v": body})
                elif m_qnum:
                    body = _clean_md_inline(m_qnum.group(2))
                    if " — " in body:
                        k, v = body.split(" — ", 1)
                        quote_items.append({"k": k.strip(), "v": v.strip()})
                    else:
                        quote_items.append({"k": f"#{m_qnum.group(1)}", "v": body})
                else:
                    cleaned = _clean_md_inline(q)
                    if cleaned:
                        quote_items.append({"k": "Quote", "v": cleaned})
            i += 1
            continue
        else:
            flush_quotes()

        # Labeled bullet or numbered item: - **What it does:** ... / 1. **Bio Door:** ...
        m_lbl_bul = re.match(r"^(?:[-*+]|\d+\.)\s+\*\*([^*]+?)\*\*\s*:?\s*(.+)$", s)
        if m_lbl_bul:
            lbl = _clean_md_inline(m_lbl_bul.group(1)).rstrip(":")
            val = _clean_md_inline(m_lbl_bul.group(2))
            if sub_heading:
                sub_items.append({"k": lbl, "v": val})
            else:
                if not headline:
                    headline = _first_sentence(val, 110)
                branches.append(
                    {
                        "id": re.sub(r"[^a-z0-9]+", "-", lbl.lower()).strip("-")[:32] or f"b-{i}",
                        "kind": _infer_branch_kind(lbl, val),
                        "label": lbl,
                        "preview": _first_sentence(val, 122),
                        "detail": val,
                        "items": [],
                    }
                )
            i += 1
            continue

        # Checklist item: - [ ] / - [x]
        m_chk = re.match(r"^[-*+]\s+\[([ xX])\]\s+(.+)$", s)
        if m_chk:
            done = m_chk.group(1).lower() == "x"
            val = _clean_md_inline(m_chk.group(2))
            if sub_heading:
                sub_items.append({"k": "DONE" if done else "TODO", "v": val})
            else:
                plain_bullets.append({"k": "DONE" if done else "TODO", "v": val, "done": done})
            i += 1
            continue

        # Plain bullet / numbered list item
        m_bul = re.match(r"^(?:[-*+]|\d+\.)\s+(.+)$", s)
        if m_bul:
            val = _clean_md_inline(m_bul.group(1))
            if val:
                if " — " in val and len(val.split(" — ", 1)[0]) <= 42:
                    k, v = val.split(" — ", 1)
                    if sub_heading:
                        sub_items.append({"k": k.strip(), "v": v.strip()})
                    else:
                        plain_bullets.append({"k": k.strip(), "v": v.strip()})
                else:
                    if sub_heading:
                        sub_items.append({"k": "•", "v": val})
                    else:
                        plain_bullets.append({"k": "•", "v": val})
            i += 1
            continue

        # Bold lead-in paragraph: **Easy fix:** ...
        m_bold_p = re.match(r"^\*\*([^*:]{2,48}):?\*\*:?\s+(.+)$", s)
        if m_bold_p:
            lbl = _clean_md_inline(m_bold_p.group(1)).rstrip(":")
            val = _clean_md_inline(m_bold_p.group(2))
            if sub_heading:
                sub_items.append({"k": lbl, "v": val})
            else:
                if not headline:
                    headline = _first_sentence(val, 110)
                branches.append(
                    {
                        "id": re.sub(r"[^a-z0-9]+", "-", lbl.lower()).strip("-")[:32] or f"p-{i}",
                        "kind": _infer_branch_kind(lbl, val),
                        "label": lbl,
                        "preview": _first_sentence(val, 122),
                        "detail": val,
                        "items": [],
                    }
                )
            i += 1
            continue

        cleaned = _clean_md_inline(s)
        if cleaned:
            if sub_heading:
                sub_items.append({"k": "", "v": cleaned})
            else:
                para_lines.append(cleaned)
        i += 1

    flush_quotes()
    flush_table()
    flush_sub()

    if plain_bullets:
        is_checklist = any("done" in b for b in plain_bullets)
        lbl = "Checklist" if is_checklist else "Key Points"
        if not headline:
            headline = _first_sentence(plain_bullets[0]["v"], 110)
        branches.append(
            {
                "id": "checklist" if is_checklist else "points",
                "kind": "fix" if is_checklist else "info",
                "label": lbl,
                "preview": _first_sentence(plain_bullets[0]["v"], 118),
                "detail": "",
                "items": [{"k": b["k"], "v": b["v"]} for b in plain_bullets],
            }
        )

    if para_lines:
        joined = " ".join(para_lines)
        if not headline:
            headline = _first_sentence(joined, 110)
        branches.insert(
            0,
            {
                "id": "summary",
                "kind": _infer_branch_kind(topic_title, joined),
                "label": "Overview",
                "preview": _first_sentence(joined, 122),
                "detail": joined,
                "items": [],
            },
        )

    # Filter out empty placeholder items (e.g. header-only quote rows with next item)
    for b in branches:
        if b.get("items"):
            cleaned_items = []
            pending_prefix = ""
            for it in b["items"]:
                k = (it.get("k") or "").strip()
                v = (it.get("v") or "").strip()
                if k and not v:
                    pending_prefix = k
                    continue
                if pending_prefix and k == "•":
                    k = pending_prefix
                cleaned_items.append({"k": k, "v": v})
            b["items"] = cleaned_items

    return (headline, branches)


def parse_markdown_tree(raw_md: str, title: str = "") -> list[dict[str, Any]]:
    """Parse any Markdown file deterministically into a live Horizontal Topic Tree.

    Every real section of the document becomes a big, scannable root topic with
    structured horizontal depth branches (Live Copy, What it does, Drives conversion,
    Business signal, Warnings/Fixes, Tables, Checklists) — zero LLM truncation and
    zero raw Markdown walls.
    """
    if not raw_md or not raw_md.strip():
        return []

    lines = raw_md.splitlines()
    in_code = False
    intro_lines: list[str] = []
    # List of (h2_title, h2_direct_lines, [(h3_title, h3_lines), ...])
    h2_groups: list[tuple[str, list[str], list[tuple[str, list[str]]]]] = []
    cur_h2: str | None = None
    cur_h2_lines: list[str] = []
    cur_h3s: list[tuple[str, list[str]]] = []
    cur_h3: str | None = None
    cur_h3_lines: list[str] = []

    def commit_h3() -> None:
        nonlocal cur_h3, cur_h3_lines
        if cur_h3 is not None:
            cur_h3s.append((cur_h3, cur_h3_lines))
        cur_h3 = None
        cur_h3_lines = []

    def commit_h2() -> None:
        nonlocal cur_h2, cur_h2_lines, cur_h3s
        commit_h3()
        if cur_h2 is not None:
            h2_groups.append((cur_h2, cur_h2_lines, cur_h3s))
        cur_h2 = None
        cur_h2_lines = []
        cur_h3s = []

    for ln in lines:
        if ln.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if re.match(r"^#\s+", ln):
            continue
        m_h2 = re.match(r"^##\s+(.+)$", ln.strip())
        if m_h2:
            commit_h2()
            cur_h2 = _clean_md_inline(m_h2.group(1))
            continue
        m_h3 = re.match(r"^###\s+(.+)$", ln.strip())
        if m_h3:
            if cur_h2 is None:
                cur_h2 = title or "Sections"
            commit_h3()
            cur_h3 = _clean_md_inline(m_h3.group(1))
            continue
        if cur_h3 is not None:
            cur_h3_lines.append(ln)
        elif cur_h2 is not None:
            cur_h2_lines.append(ln)
        else:
            intro_lines.append(ln)

    commit_h2()

    raw_topics: list[tuple[str, str, list[str]]] = []
    # Include meaningful intro block ONLY when the doc has real multi-section structure OR substantial multi-line intro
    # (Never fabricate a redundant 1-topic "Overview & Frame" tree for a tiny 2-line image caption / file-save stub!)
    intro_nonempty = [
        l for l in intro_lines
        if l.strip()
        and not re.match(r"^[-*_]{3,}$", l.strip())
        and not re.match(r"^!\[[^\]]*\]\([^)]+\)$", l.strip())
    ]
    intro_clean = " ".join(_clean_md_inline(l) for l in intro_nonempty)
    if (h2_groups and len(intro_clean) >= 70) or (not h2_groups and len(intro_nonempty) >= 4 and len(intro_clean) >= 180):
        raw_topics.append(("Overview & Frame", "", intro_lines))

    for h2_title, h2_lines, h3_list in h2_groups:
        h2_nonempty = [l for l in h2_lines if l.strip() and not re.match(r"^[-*_]{3,}$", l.strip())]
        if h3_list:
            # If the H2 has its own substantial framing text, include a compact framing node
            if len(" ".join(h2_nonempty)) >= 80:
                raw_topics.append((h2_title, "", h2_lines))
            # Promote each H3 as a first-class scannable root topic tagged with its Part/Group
            for h3_title, h3_lines in h3_list:
                raw_topics.append((h3_title, h2_title, h3_lines))
        else:
            raw_topics.append((h2_title, "", h2_lines))

    topics: list[dict[str, Any]] = []
    for idx, (t_title, group_lbl, t_lines) in enumerate(raw_topics):
        body_joined = "\n".join(t_lines)
        headline, branches = _parse_topic_branches(t_lines, t_title)
        if not branches and not headline:
            continue
        badge, tone = _infer_topic_badge_and_tone(t_title, body_joined)
        if any(b.get("kind") == "warning" for b in branches) and tone == "default":
            tone = "alert"
        # Build 100%-recall search string covering title + group + headline + every branch + every item
        search_chunks = [t_title, group_lbl, headline]
        for b in branches:
            search_chunks.append(b.get("label", ""))
            search_chunks.append(b.get("preview", ""))
            search_chunks.append(b.get("detail", ""))
            for it in b.get("items") or []:
                search_chunks.append(it.get("k", ""))
                search_chunks.append(it.get("v", ""))
        slug = re.sub(r"[^a-z0-9]+", "-", t_title.lower()).strip("-")[:36] or f"topic-{idx}"
        topics.append(
            {
                "id": f"t-{idx}-{slug}",
                "badge": badge,
                "group": group_lbl,
                "title": t_title,
                "headline": _clip_clean(headline or t_title, 128),
                "tone": tone,
                "branch_count": len(branches),
                "branches": branches,
                "search_text": " ".join(c for c in search_chunks if c),
            }
        )

    return topics


def extract_linked_html_pages(
    raw_md: str,
    allowed_roots: list[str],
    doc_root: str = "",
) -> list[dict[str, str]]:
    """Discover local .html/.htm files referenced in a Markdown doc so Mindboard can preview them in 1 click (zero dev server)."""
    if not raw_md:
        return []
    candidates: list[tuple[str, str]] = []  # (label, raw_path)

    # 1. Markdown links: [label](file:///.../foo.html) or [label](path/to/foo.html)
    for m in re.finditer(r"\[([^\]]+)\]\(([^)\s]+\.html?(?:#[^)]*)?)\)", raw_md, re.I):
        lbl = _clean_md_inline(m.group(1))
        href = m.group(2).split("#", 1)[0].strip()
        if href.startswith("http://") or href.startswith("https://"):
            continue
        candidates.append((lbl or Path(href).name, href))

    # 2. Inline code references: `landing/index.html`, `web/index.html`, etc.
    for m in re.finditer(r"`([A-Za-z0-9_./-]+\.html?)`", raw_md, re.I):
        ref = m.group(1).strip()
        if ref.startswith("http://") or ref.startswith("https://"):
            continue
        candidates.append((ref, ref))

    if not candidates:
        return []

    root_paths: list[Path] = []
    if doc_root:
        try:
            dr = Path(doc_root).expanduser().resolve()
            if dr.is_dir():
                root_paths.append(dr)
        except OSError:
            pass
    for r in allowed_roots:
        try:
            rp = Path(r).expanduser().resolve()
            if rp.is_dir() and rp not in root_paths:
                root_paths.append(rp)
        except OSError:
            pass

    out: list[dict[str, str]] = []
    seen_abs: set[str] = set()
    for lbl, raw_ref in candidates:
        ref = raw_ref
        if ref.startswith("file://"):
            ref = ref[7:]
        target: Path | None = None
        owner_root: Path | None = None
        p = Path(ref).expanduser()
        if p.is_absolute():
            try:
                resolved = p.resolve()
                if resolved.is_file():
                    for rp in root_paths:
                        if resolved.is_relative_to(rp):
                            target = resolved
                            owner_root = rp
                            break
            except OSError:
                pass
        else:
            clean_rel = ref.lstrip("./")
            for rp in root_paths:
                try:
                    resolved = (rp / clean_rel).resolve()
                    if resolved.is_file() and resolved.is_relative_to(rp):
                        target = resolved
                        owner_root = rp
                        break
                except OSError:
                    pass

        if not target or not owner_root:
            continue
        abs_key = str(target)
        if abs_key in seen_abs:
            continue
        seen_abs.add(abs_key)
        rel_str = target.relative_to(owner_root).as_posix()
        repo_key = owner_root.name
        out.append(
            {
                "label": lbl if len(lbl) <= 44 else rel_str,
                "rel_path": rel_str,
                "repo": repo_key,
                "root": str(owner_root),
                "abs_path": abs_key,
                "preview_url": f"/preview-file/{repo_key}/{rel_str}",
            }
        )
    return out[:6]


