"""Instant deterministic Voice Command Router for SpareMonitor.

Resolves natural spoken commands ("show me my most recent project",
"show me marketing for my app", "open chapter 3", "where did I leave off")
against the live spatial universe graph in <5ms with zero cloud latency.
"""
from __future__ import annotations

import re
from typing import Any

STOPWORDS = {
    "show", "me", "my", "the", "a", "an", "for", "of", "in", "on", "to", "go",
    "open", "pull", "up", "bring", "switch", "jump", "glide", "find", "look",
    "at", "see", "view", "please", "hey", "mindboard", "mind", "board",
    "sparemonitor", "spare", "monitor", "can",
    "you", "what", "is", "are", "about", "that", "this", "from", "with",
}

CATEGORY_ALIASES: dict[str, tuple[str, ...]] = {
    "growth": ("marketing", "growth", "clip", "clips", "pipeline", "funnel", "ads", "copy", "launch", "content", "gtm", "pricing"),
    "now": ("roadmap", "handoff", "now", "next", "execution", "sprint", "gate", "gates", "checklist", "todo", "todos", "baton"),
    "platform": ("platform", "architecture", "spec", "specs", "system", "schema", "api", "backend", "infra"),
    "guardrail": ("guardrail", "guardrails", "compliance", "safety", "policy", "legal", "redline", "redlines"),
    "thesis": ("thesis", "book map", "map", "north star", "brain", "design laws", "overview", "manifesto", "rules"),
    "chapter": ("chapter", "chapters", "cornerstone", "cornerstones", "part", "essay", "manuscript"),
    "chat": ("chat", "chats", "thread", "threads", "conversation", "talk"),
    "book": ("book", "books", "manuscript", "philosophy"),
}

# Phonetic STT tolerance for common engineering & workspace terms
PROJECT_PHONETIC_ALIASES: dict[str, tuple[str, ...]] = {
    "sparemonitor": ("sparemonitor", "spare monitor", "mindboard", "mind board"),
    "mindboard": ("sparemonitor", "spare monitor", "mindboard", "mind board"),
    "docs": ("docs", "documentation", "readme", "notes"),
    "backend": ("backend", "back end", "api", "server"),
    "frontend": ("frontend", "front end", "web", "ui", "client"),
    "book": ("my book", "the book", "manuscript", "book"),
}

WORD_NUMBERS: dict[str, int] = {
    "zero": 0, "oh": 0, "0": 0,
    "one": 1, "first": 1, "i": 1, "1": 1,
    "two": 2, "second": 2, "ii": 2, "2": 2,
    "three": 3, "third": 3, "iii": 3, "3": 3,
    "four": 4, "fourth": 4, "iv": 4, "4": 4,
    "five": 5, "fifth": 5, "v": 5, "5": 5,
    "six": 6, "sixth": 6, "vi": 6, "6": 6,
    "seven": 7, "seventh": 7, "vii": 7, "7": 7,
    "eight": 8, "eighth": 8, "viii": 8, "8": 8,
    "nine": 9, "ninth": 9, "ix": 9, "9": 9,
    "ten": 10, "tenth": 10, "x": 10, "10": 10,
}
ROMAN_BY_NUM = {0: "0", 1: "i", 2: "ii", 3: "iii", 4: "iv", 5: "v", 6: "vi", 7: "vii", 8: "viii", 9: "ix", 10: "x"}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9'. ]+", " ", (text or "").lower())).strip()


def _extract_chapter_num(norm_text: str) -> int | None:
    m = re.search(
        r"\b(?:cornerstone|chapter|part|essay)\s+(zero|one|two|three|four|five|six|seven|eight|nine|ten|first|second|third|fourth|fifth|iv|vi|vii|viii|ix|ii|iii|[0-9]+|i|v|x)\b",
        norm_text,
    )
    if m:
        tok = m.group(1)
        if tok in WORD_NUMBERS:
            return WORD_NUMBERS[tok]
        if tok.isdigit():
            return int(tok)
    return None


def _match_project_clusters(norm_text: str, board: dict[str, Any]) -> list[tuple[str, str, int]]:
    """Return matched (cluster_id, display_name, score) sorted best-first."""
    clusters = board.get("clusters") or []
    hubs = [b for b in (board.get("bubbles") or []) if b.get("size") == "xl" or b.get("repo_state")]
    matches: list[tuple[str, str, int]] = []
    seen_cid: set[str] = set()

    for c in clusters:
        cid = str(c.get("id") or "")
        if not cid or cid in seen_cid:
            continue
        raw_lbl = str(c.get("label") or "").replace("· BOOK", "").strip()
        clean_lbl = _norm(raw_lbl)
        plain_lbl = re.sub(r"['’]", "", clean_lbl)
        hub = next((h for h in hubs if h.get("cluster") == cid), None)
        hub_title = _norm(str((hub or {}).get("title") or raw_lbl))
        plain_hub = re.sub(r"['’]", "", hub_title)

        aliases = {clean_lbl, plain_lbl, hub_title, plain_hub}
        for key, vals in PROJECT_PHONETIC_ALIASES.items():
            if key in (plain_lbl, plain_hub) or any(v in (plain_lbl, plain_hub) for v in vals):
                aliases.update(vals)

        best = 0
        for al in aliases:
            al_c = al.strip()
            if not al_c or len(al_c) < 2:
                continue
            if re.search(rf"\b{re.escape(al_c)}\b", norm_text):
                best = max(best, 50 + len(al_c))
        # Also allow partial word overlap for multi-word project names
        if best == 0:
            lbl_words = [w for w in plain_lbl.split() if len(w) >= 4]
            hits = sum(1 for w in lbl_words if re.search(rf"\b{re.escape(w)}\b", norm_text))
            if hits:
                best = 35 + hits * 10
        if best > 0:
            seen_cid.add(cid)
            matches.append((cid, (hub or {}).get("title") or raw_lbl, best))

    matches.sort(key=lambda x: x[2], reverse=True)
    return matches


def resolve_voice_command(transcript: str, board: dict[str, Any]) -> dict[str, Any]:
    """Resolve a spoken transcript into an immediate SpareMonitor UI action."""
    raw = (transcript or "").strip()
    if not raw:
        return {"ok": False, "transcript": "", "action": "none", "label": "Heard nothing", "confidence": 0.0}

    norm_t = _norm(raw)
    bubbles: list[dict[str, Any]] = list(board.get("bubbles") or [])
    clusters: list[dict[str, Any]] = list(board.get("clusters") or [])

    # 1. Direct reply dictation ("reply ...", "tell chat ...")
    reply_m = re.match(r"^(?:reply(?:\s+to\s+(?:this\s+)?chat)?|tell\s+(?:the\s+)?chat|say\s+to\s+chat)\s*[:,-]?\s+(.+)$", raw, re.I)
    if reply_m:
        msg = reply_m.group(1).strip()
        if msg:
            return {
                "ok": True,
                "transcript": raw,
                "action": "reply_draft",
                "value": msg,
                "label": f"Drafted reply: {msg[:44]}",
                "reason": "Direct chat reply dictation",
                "confidence": 0.96,
            }

    # 2. Global canvas / panel commands
    is_overnight_cmd = bool(
        re.search(
            r"\b(overnight|over\s+night|where\s+(?:did\s+i\s+)?leave\s+off|where\s+i\s+left\s+off|what\s+do\s+i\s+need\s+to\s+decide|open\s+decisions|resume\s+brief|briefing|(?:morning|daily|evening|weekly)\s+(?:review|brief))\b",
            norm_t,
        )
        or re.match(
            r"^(?:(?:show(?:\s+me)?|open|pull\s+up|bring\s+up|toggle|hide|close|collapse|dismiss)\s+)?(?:the\s+|my\s+)?(?:review|active\s+threads|cross\s*repo\s+threads|threads(?:\s+(?:bar|rail|panel|list))?|left\s+bar)$",
            norm_t,
        )
    )
    if is_overnight_cmd:
        val = "close" if re.search(r"\b(hide|close|collapse|dismiss)\b", norm_t) else "open"
        return {
            "ok": True,
            "transcript": raw,
            "action": "overnight",
            "value": val,
            "label": "Hide Threads" if val == "close" else "Threads",
            "reason": "Closed threads rail" if val == "close" else "Opened Active Threads rail",
            "confidence": 0.96,
        }

    if re.search(r"\b(unlock\s+and\s+next|next\s+queued|go\s+to\s+next\s+(?:update|chat|queued)|next\s+waiting)\b", norm_t):
        return {
            "ok": True,
            "transcript": raw,
            "action": "lock_next",
            "label": "Unlock & Next",
            "reason": "Advanced to next queued spotlight update",
            "confidence": 0.95,
        }

    if re.search(r"\b(unlock|lock)\s+(?:the\s+|this\s+)?(?:right\s+)?(?:pane|panel|sidebar|drawer|doc|screen)\b", norm_t) or norm_t in ("lock pane", "unlock pane", "lock", "unlock"):
        val = "unlock" if re.search(r"\bunlock\b", norm_t) else "lock"
        return {
            "ok": True,
            "transcript": raw,
            "action": "lock_pane",
            "value": val,
            "label": "Unlock Right Pane" if val == "unlock" else "Lock Right Pane",
            "reason": "Toggled right-pane spotlight lock",
            "confidence": 0.94,
        }

    if re.search(r"\b(calendar|deadlines|schedule|my to ?dos|to ?do list)\b", norm_t):
        val = "close" if re.search(r"\b(hide|close|collapse|dismiss)\b", norm_t) else "open"
        return {
            "ok": True,
            "transcript": raw,
            "action": "calendar",
            "value": val,
            "label": "Hide Calendar" if val == "close" else "Open Calendar",
            "reason": "Toggled Calendar dock",
            "confidence": 0.94,
        }

    if re.search(r"\b(pin this tab|pin tab|pin page|pin website|save tab to board)\b", norm_t):
        return {
            "ok": True,
            "transcript": raw,
            "action": "pin_browser_tab",
            "label": "Pinned Tab to Board",
            "reason": "Pinned active Real Browser tab as a reference orb",
            "confidence": 0.95,
        }

    search_web_m = re.match(r"^(?:search\s+(?:the\s+)?web\s+for|google|look\s+up\s+on\s+(?:the\s+)?web)\s+(.+)$", raw, re.I)
    if search_web_m:
        q = search_web_m.group(1).strip()
        if q:
            return {
                "ok": True,
                "transcript": raw,
                "action": "web_browser_open",
                "value": q,
                "label": f"Web Search: {q[:36]}",
                "reason": "Opened search query in Real Browser",
                "confidence": 0.95,
            }

    if re.search(r"\b(phone mode|mobile mode|iphone mode|phone preview|mobile preview)\b", norm_t):
        return {
            "ok": True,
            "transcript": raw,
            "action": "web_browser",
            "value": "phone",
            "label": "Browser · Phone Frame",
            "reason": "Switched unified browser to iPhone 15 Pro viewport",
            "confidence": 0.95,
        }

    if re.search(r"\b(desktop mode|desk mode|desktop browser)\b", norm_t):
        return {
            "ok": True,
            "transcript": raw,
            "action": "web_browser",
            "value": "desktop",
            "label": "Browser · Desktop",
            "reason": "Switched unified browser to Desktop viewport",
            "confidence": 0.94,
        }

    if re.search(r"\b(real browser|web browser|my browser|personal browser|live preview|browser preview|show browser|open browser|hide browser|close browser|close preview|hide preview)\b", norm_t):
        val = "close" if re.search(r"\b(hide|close|dismiss)\b", norm_t) else "open"
        return {
            "ok": True,
            "transcript": raw,
            "action": "web_browser",
            "value": val,
            "label": "Hide Browser" if val == "close" else "Open Browser",
            "reason": "Toggled unified native Browser pane",
            "confidence": 0.95,
        }

    if re.search(r"\b(fit all|fit board|show everything|zoom out|reset view|whole board)\b", norm_t) or norm_t in ("fit", "reset"):
        return {
            "ok": True,
            "transcript": raw,
            "action": "fit",
            "label": "Fit Whole Board",
            "reason": "Framed entire whiteboard",
            "confidence": 0.95,
        }

    if re.search(r"\b(tidy|untangle|clean up board|recluster|reorganize)\b", norm_t):
        return {
            "ok": True,
            "transcript": raw,
            "action": "tidy",
            "label": "Tidy Canvas",
            "reason": "Re-aligned spatial neighborhoods",
            "confidence": 0.94,
        }

    if not bubbles:
        return {"ok": False, "transcript": raw, "action": "none", "label": "Board has no bubbles yet", "confidence": 0.0}

    # 3. Recency shortcuts ("most recent project", "latest chat", "newest doc")
    asks_recent = bool(re.search(r"\b(most recent|latest|newest|last|current|active)\b", norm_t))
    if asks_recent and re.search(r"\b(project|repo|workspace|island|thing)\b", norm_t):
        # Pick the highest active_rank cluster hub (or hub with newest chat/doc mtime)
        hubs = [b for b in bubbles if b.get("size") == "xl" or b.get("repo_state")]
        if hubs:
            rank_by_cluster = {str(c.get("id") or ""): int(c.get("active_rank", -1)) for c in clusters}
            # Also check actual newest activity mtime inside each cluster
            cluster_mtime: dict[str, float] = {}
            for b in bubbles:
                cid = str(b.get("cluster") or "")
                mt = float(b.get("mtime") or 0.0)
                if mt > cluster_mtime.get(cid, 0.0):
                    cluster_mtime[cid] = mt
            best_hub = max(
                hubs,
                key=lambda h: (
                    cluster_mtime.get(str(h.get("cluster") or ""), 0.0),
                    rank_by_cluster.get(str(h.get("cluster") or ""), -1),
                ),
            )
            return {
                "ok": True,
                "transcript": raw,
                "action": "select_bubble",
                "bubble_id": best_hub["id"],
                "cluster_id": best_hub.get("cluster") or "",
                "label": best_hub.get("full_title") or best_hub.get("title") or "Most recent project",
                "reason": "Most recently active project",
                "confidence": 0.96,
            }

    if asks_recent and re.search(r"\b(chat|thread|conversation)\b", norm_t):
        chats = [b for b in bubbles if b.get("category") == "chat"]
        if chats:
            best_chat = max(chats, key=lambda c: float(c.get("mtime") or 0.0))
            return {
                "ok": True,
                "transcript": raw,
                "action": "select_bubble",
                "bubble_id": best_chat["id"],
                "cluster_id": best_chat.get("cluster") or "",
                "label": best_chat.get("title") or "Most recent chat",
                "reason": "Newest active chat thread",
                "confidence": 0.95,
            }

    if asks_recent and re.search(r"\b(doc|document|file|note|chapter|report)\b", norm_t):
        docs = [b for b in bubbles if b.get("doc_path")]
        if docs:
            best_doc = max(docs, key=lambda d: float(d.get("mtime") or 0.0))
            return {
                "ok": True,
                "transcript": raw,
                "action": "select_bubble",
                "bubble_id": best_doc["id"],
                "cluster_id": best_doc.get("cluster") or "",
                "label": best_doc.get("title") or "Most recent doc",
                "reason": "Most recently updated document",
                "confidence": 0.93,
            }

    # 4. Semantic Graph Scoring: project + category + chapter# + title/content tokens
    proj_matches = _match_project_clusters(norm_t, board)
    top_cluster = proj_matches[0][0] if proj_matches else ""
    top_project_name = proj_matches[0][1] if proj_matches else ""

    matched_cats: set[str] = set()
    for cat, aliases in CATEGORY_ALIASES.items():
        for al in aliases:
            if re.search(rf"\b{re.escape(al)}\b", norm_t):
                matched_cats.add(cat)
                break

    chap_num = _extract_chapter_num(norm_t)
    # Remove stopwords & matched project name tokens so remaining words represent the specific topic!
    proj_words = set(_norm(top_project_name).split()) if top_project_name else set()
    query_tokens = [
        w for w in re.findall(r"[a-z0-9]+", norm_t)
        if len(w) >= 2 and w not in STOPWORDS and w not in proj_words
    ]
    # Also remove phonetic alias tokens of the matched project
    if top_cluster:
        for k, vals in PROJECT_PHONETIC_ALIASES.items():
            if k in re.sub(r"['’]", "", _norm(top_project_name)) or any(v in re.sub(r"['’]", "", _norm(top_project_name)) for v in vals):
                for v in vals:
                    for vw in v.split():
                        query_tokens = [t for t in query_tokens if t != vw]

    wants_specific_item = bool(matched_cats - {"book"}) or (chap_num is not None) or bool(query_tokens)

    scored: list[tuple[float, dict[str, Any], str]] = []
    for b in bubbles:
        score = 0.0
        reasons: list[str] = []
        b_cluster = str(b.get("cluster") or "")
        b_cat = str(b.get("category") or "")
        is_hub = b.get("size") == "xl" or bool(b.get("repo_state"))
        title_l = _norm(f"{b.get('title', '')} {b.get('full_title', '')}")
        path_l = _norm(str(b.get("doc_path") or ""))
        body_l = _norm(f"{b.get('subtitle', '')} {b.get('summary', '')}")

        if top_cluster:
            if b_cluster == top_cluster:
                score += 42.0
                reasons.append(f"project {top_project_name}")
            else:
                score -= 18.0

        # Exact chapter / cornerstone number match
        if chap_num is not None:
            roman = ROMAN_BY_NUM.get(chap_num, "")
            num_pad = f"{chap_num:02d}"
            if (
                re.search(rf"(^|\s){num_pad}(\s|$)", path_l)
                or re.search(rf"\b(?:cornerstone|chapter|part)\s+(?:{chap_num}|{roman})\b", title_l)
                or re.match(rf"^(?:{chap_num}|{roman})\b", title_l)
            ):
                score += 55.0
                reasons.append(f"chapter {chap_num}")

        if matched_cats:
            if b_cat in matched_cats:
                score += 28.0
                reasons.append(b_cat)
            elif "growth" in matched_cats and ("marketing" in path_l or "north star" in title_l or "clip" in title_l):
                score += 24.0
                reasons.append("marketing")
            elif "thesis" in matched_cats and "book map" in title_l:
                score += 32.0
                reasons.append("book map")

        # Token matching against title, filename, summary
        tok_hits = 0
        for tok in query_tokens:
            if re.search(rf"\b{re.escape(tok)}\b", title_l):
                score += 18.0
                tok_hits += 1
            elif tok in path_l:
                score += 14.0
                tok_hits += 1
            elif re.search(rf"\b{re.escape(tok)}\b", body_l):
                score += 7.0
                tok_hits += 1
        if tok_hits:
            reasons.append(f"{tok_hits} keyword hit{'s' if tok_hits > 1 else ''}")

        # Hub vs specific doc preference
        if top_cluster and b_cluster == top_cluster:
            if not wants_specific_item and is_hub:
                score += 30.0
            elif wants_specific_item and is_hub:
                score -= 12.0
            elif wants_specific_item and not is_hub and not b.get("is_artifact"):
                # Slightly prefer canonical workspace .md over duplicate chat artifact copy
                score += 5.0

        # Gentle recency tie-breaker (0..4 pts)
        mt = float(b.get("mtime") or 0.0)
        if mt > 0:
            score += min(4.0, mt / 1e10)

        if score >= 22.0:
            scored.append((score, b, ", ".join(reasons) or "best match"))

    if scored:
        scored.sort(key=lambda x: (x[0], float(x[1].get("mtime") or 0.0)), reverse=True)
        best_score, best_b, why = scored[0]
        conf = round(min(0.99, max(0.55, best_score / 95.0)), 2)
        return {
            "ok": True,
            "transcript": raw,
            "action": "select_bubble",
            "bubble_id": best_b["id"],
            "cluster_id": best_b.get("cluster") or "",
            "label": best_b.get("title") or best_b.get("full_title") or best_b["id"],
            "reason": why,
            "confidence": conf,
        }

    return {
        "ok": False,
        "transcript": raw,
        "action": "none",
        "label": f'No match for "{raw[:36]}"',
        "reason": "Try naming a project, pillar, or chapter",
        "confidence": 0.0,
    }
