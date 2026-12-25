"""Unit tests for Mindboard store, REST API, and workspace doc security."""
from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from mindboard.agent_sync import consume_pending_edits, format_agent_notice, record_mindboard_edit
from mindboard.context import build_live_context_board, build_universe_board, get_chat_activity
from mindboard.docs_engine import build_startup_docs_board, scan_startup_docs
from mindboard.server import make_server
from mindboard.store import BoardStore, write_workspace_doc

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


class TestAmbientContext(unittest.TestCase):
    def test_parses_agy_and_claude_and_skips_subagents(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            agy = root / "agy"
            claude = root / "claude" / "proj"
            repo = root / "repos" / "demo"
            (repo / "docs").mkdir(parents=True)
            (repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
            (repo / "docs" / "HANDOFF.md").write_text("# Handoff\n", encoding="utf-8")

            # Active user AGY chat (with user prompt + assistant reply)
            u_log = agy / "conv-user-1" / ".system_generated" / "logs"
            u_log.mkdir(parents=True)
            (u_log / "transcript.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "source": "USER_EXPLICIT",
                                "type": "USER_INPUT",
                                "content": f"<USER_REQUEST>\nBuild a live bubble app in {repo}\n</USER_REQUEST>",
                            }
                        ),
                        json.dumps(
                            {
                                "source": "MODEL",
                                "type": "PLANNER_RESPONSE",
                                "content": "Shipped the live bubble engine.\n- **Auto-pop:** Scans repo MDs live.\n- **Hot-reload:** Refreshes big monitor automatically.",
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            # Internal subagent log (must be ignored)
            s_log = agy / "conv-sub-2" / ".system_generated" / "logs"
            s_log.mkdir(parents=True)
            (s_log / "transcript.jsonl").write_text(
                json.dumps({"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "subagent"}) + "\n",
                encoding="utf-8",
            )

            # Sibling Claude Code chat (slightly older so AGY chat is active)
            claude.mkdir(parents=True)
            claude_file = claude / "sess-claude-1.jsonl"
            claude_file.write_text(
                json.dumps(
                    {
                        "type": "user",
                        "cwd": str(repo),
                        "message": {"content": "Fix staging deploy script"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            import os, time as _t
            old = _t.time() - 60
            os.utime(claude_file, (old, old))

            act = get_chat_activity(agy_brain_dir=agy, claude_projects_dir=root / "claude")
            self.assertTrue(act["active"])
            self.assertEqual(act["repo_name"], "demo")

            live = build_live_context_board(agy_brain_dir=agy, claude_projects_dir=root / "claude")
            ids = {b["id"] for b in live["bubbles"]}
            self.assertIn("active-chat", ids)
            self.assertIn("surrounding-hub", ids)
            self.assertIn("repo-pulse", ids)
            self.assertFalse(any("conv-sub-2" in bid for bid in ids))
            active_b = next(b for b in live["bubbles"] if b["id"] == "active-chat")
            self.assertEqual(active_b["chat_digest"]["exchanges"][0]["outcome"], "Shipped the live bubble engine.")
            self.assertTrue(len(active_b["chat_digest"]["decisions"]) >= 1)

            # Unified canvas must keep BOTH parallel active chats as distinct stable bubbles (never overwrite one!)
            uni = build_universe_board([str(repo)], agy_brain_dir=agy, claude_projects_dir=root / "claude")
            chat_ids = [b["id"] for b in uni["bubbles"] if b["category"] == "chat"]
            self.assertEqual(len(chat_ids), 2)
            self.assertIn("chat-conv-user-", chat_ids)
            self.assertIn("chat-sess-claud", chat_ids)


class TestMindboardStore(unittest.TestCase):
    def test_create_mutate_and_doc_guard(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            boards_dir = root / "boards"
            ws_dir = root / "ws"
            ws_dir.mkdir()
            (ws_dir / "notes.md").write_text("# Hello Mindboard\n", encoding="utf-8")
            (root / "secret.txt").write_text("TOP SECRET", encoding="utf-8")

            store = BoardStore(boards_dir)
            b = store.create_board("Alpha", workspace_root=str(ws_dir), watched_docs=["notes.md"])
            self.assertEqual(b["id"], "alpha")

            updated, bid = store.mutate_bubble(
                "alpha",
                {
                    "action": "upsert",
                    "parent_id": "center-spark",
                    "link_label": "branch",
                    "bubble": {"title": "Second Idea", "category": "growth", "size": "md"},
                },
            )
            self.assertEqual(len(updated["bubbles"]), 2)
            self.assertEqual(len(updated["links"]), 1)

            doc = store.read_doc("alpha", "notes.md")
            self.assertIn("Hello Mindboard", doc["content"])

            with self.assertRaises(FileNotFoundError):
                store.read_doc("alpha", "../secret.txt")

            after_del, _ = store.mutate_bubble("alpha", {"action": "delete", "id": bid})
            self.assertEqual(len(after_del["bubbles"]), 1)
            self.assertEqual(len(after_del["links"]), 0)


class TestStartupDocsEngine(unittest.TestCase):
    def test_scan_classifies_links_and_skips_noise(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "startup"
            (root / "docs" / "guides").mkdir(parents=True)
            (root / "node_modules" / "pkg").mkdir(parents=True)
            (root / "AGENTS.md").write_text(
                "# Brain\n\nPublic brand name: `sparkly`\n\nSee `docs/ROADMAP.md` for milestones.\n",
                encoding="utf-8",
            )
            (root / "docs" / "ROADMAP.md").write_text(
                "# Roadmap\n\nShip beta by Friday.\n- Launch landing page\n",
                encoding="utf-8",
            )
            (root / "docs" / "guides" / "clip-pipeline.md").write_text(
                "# Clip Pipeline\n\n> Keep clips native.\n\nSee `docs/ROADMAP.md`.\n",
                encoding="utf-8",
            )
            (root / "node_modules" / "pkg" / "README.md").write_text("# Ignore me\n", encoding="utf-8")

            docs = scan_startup_docs(root)
            rels = [d.rel_path for d in docs]
            self.assertIn("AGENTS.md", rels)
            self.assertIn("docs/ROADMAP.md", rels)
            self.assertIn("docs/guides/clip-pipeline.md", rels)
            self.assertFalse(any("node_modules" in r for r in rels))

            by_rel = {d.rel_path: d for d in docs}
            self.assertEqual(by_rel["AGENTS.md"].category, "thesis")
            self.assertEqual(by_rel["docs/ROADMAP.md"].category, "now")
            self.assertEqual(by_rel["docs/guides/clip-pipeline.md"].category, "growth")

            board = build_startup_docs_board(root)
            self.assertIn("sparkly", board["title"])
            # Zero vague edge labels: every link carries a specific causal label and why reason
            labels = [l["label"] for l in board["links"]]
            self.assertTrue(len(labels) >= 3)
            self.assertNotIn("refs", labels)
            self.assertNotIn("doc", labels)
            self.assertTrue(all(l.get("why") for l in board["links"]))

    def test_write_workspace_doc_guards_traversal_and_non_md(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "ws"
            root.mkdir()
            saved = write_workspace_doc(str(root), "docs/notes.md", "# Live Edit\n")
            self.assertEqual(saved["path"], "docs/notes.md")
            self.assertEqual((root / "docs" / "notes.md").read_text(encoding="utf-8"), "# Live Edit\n")

            with self.assertRaises(ValueError):
                write_workspace_doc(str(root), "../escape.md", "nope")
            with self.assertRaises(ValueError):
                write_workspace_doc(str(root), ".env", "SECRET=1")

    def test_terminal_agent_sync_delivers_diff_once_per_session(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            inbox = Path(tmp) / "inbox.jsonl"
            cursors = Path(tmp) / "cursors.json"

            ev = record_mindboard_edit(
                str(root),
                "docs/ROADMAP.md",
                "# Roadmap\n- [ ] Ship Stripe\n",
                "# Roadmap\n- [x] Ship Stripe\n",
                source="mindboard_checkbox",
                inbox_path=inbox,
            )
            self.assertIsNotNone(ev)
            self.assertEqual(ev["added"], 1)
            self.assertEqual(ev["removed"], 1)

            # Session A sees the edit with exact diff once, then gets empty on next check
            first = consume_pending_edits(str(root), "claude-sess-A", inbox_path=inbox, cursors_path=cursors)
            self.assertEqual(len(first), 1)
            notice = format_agent_notice(first)
            self.assertIn("docs/ROADMAP.md", notice)
            self.assertIn("- [x] Ship Stripe", notice)

            second = consume_pending_edits(str(root), "claude-sess-A", inbox_path=inbox, cursors_path=cursors)
            self.assertEqual(second, [])

            # Different repo session does NOT get polluted by unrelated repo edits
            other = consume_pending_edits("/tmp/other-repo", "claude-sess-B", inbox_path=inbox, cursors_path=cursors)
            self.assertEqual(other, [])


class TestMindboardServer(unittest.TestCase):
    def test_http_endpoints(self) -> None:
        with TemporaryDirectory() as tmp:
            boards_dir = Path(tmp) / "boards"
            server, store, _, stop_event = make_server(
                "127.0.0.1", 0, boards_dir=boards_dir, web_dir=WEB_DIR
            )
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(f"{base}/api/health") as r:
                    self.assertEqual(r.status, 200)
                    health = json.loads(r.read())
                    self.assertTrue(health["ok"])
                    self.assertTrue(health.get("boot_id"))

                auth_hdrs = {"Content-Type": "application/json", "X-SpareMonitor-Token": server.auth_token}
                req = urllib.request.Request(
                    f"{base}/api/boards",
                    data=json.dumps({"title": "Launch Map"}).encode(),
                    headers=auth_hdrs,
                    method="POST",
                )
                with opener.open(req) as r:
                    self.assertEqual(r.status, 201)
                    created = json.loads(r.read())["board"]
                    self.assertEqual(created["id"], "launch-map")

                req2 = urllib.request.Request(
                    f"{base}/api/bubbles?board=launch-map",
                    data=json.dumps(
                        {
                            "action": "upsert",
                            "bubble": {"id": "b1", "title": "Pop!", "category": "product"},
                        }
                    ).encode(),
                    headers=auth_hdrs,
                    method="POST",
                )
                with opener.open(req2) as r:
                    out = json.loads(r.read())
                    self.assertEqual(out["id"], "b1")

                with opener.open(f"{base}/api/board?id=launch-map") as r:
                    board = json.loads(r.read())
                    self.assertTrue(any(b["id"] == "b1" for b in board["bubbles"]))

                # Create workspace-backed board with auto-populated startup MDs + live POST /api/doc edit
                ws = Path(tmp) / "demo-startup"
                (ws / "docs").mkdir(parents=True)
                (ws / "docs" / "ROADMAP.md").write_text("# Roadmap\n\nInitial plan.\n", encoding="utf-8")

                req3 = urllib.request.Request(
                    f"{base}/api/boards",
                    data=json.dumps(
                        {"title": "Demo Startup", "workspace_root": str(ws), "auto_populate_docs": True}
                    ).encode(),
                    headers=auth_hdrs,
                    method="POST",
                )
                with opener.open(req3) as r:
                    self.assertEqual(r.status, 201)
                    b_demo = json.loads(r.read())["board"]
                    self.assertIn("docs/ROADMAP.md", b_demo["watched_docs"])

                req_edit = urllib.request.Request(
                    f"{base}/api/doc?board=demo-startup",
                    data=json.dumps({"path": "docs/ROADMAP.md", "content": "# Roadmap\n\nUpdated from drawer!\n"}).encode(),
                    headers=auth_hdrs,
                    method="POST",
                )
                with opener.open(req_edit) as r:
                    self.assertEqual(r.status, 200)
                    self.assertTrue(json.loads(r.read())["ok"])
                self.assertIn("Updated from drawer!", (ws / "docs" / "ROADMAP.md").read_text(encoding="utf-8"))

                # New file added on disk -> sync-docs pops it onto board
                (ws / "docs" / "HANDOFF.md").write_text("# Handoff\n\nNext shift notes.\n", encoding="utf-8")
                req_sync = urllib.request.Request(
                    f"{base}/api/sync-docs?board=demo-startup",
                    data=b"{}",
                    headers=auth_hdrs,
                    method="POST",
                )
                with opener.open(req_sync) as r:
                    sync_out = json.loads(r.read())
                    self.assertEqual(sync_out["added"], 1)
                    self.assertIn("docs/HANDOFF.md", sync_out["board"]["watched_docs"])
            finally:
                stop_event.set()
                server.shutdown()
                server.server_close()

    def test_chat_turn_signatures_and_latest_turn_digest(self) -> None:
        import time
        from mindboard.context import ChatExchange, ChatSession, _session_digest_payload
        from mindboard.server import _chat_turn_signatures

        sess = ChatSession(
            session_id="339a3414-bf56-41dc-a038-b48b82997b93",
            source="antigravity",
            path=Path("/tmp/transcript.jsonl"),
            mtime=time.time() - 5.0,
            repo_root="/tmp/demo",
            user_messages=["ok", "fix mobile panel", "A"],
            decisions=[],
            touched_files=[],
            exchanges=[
                ChatExchange(turn=1, ask="ok", outcome="Done.", raw_reply="Done."),
                ChatExchange(
                    turn=2,
                    ask="fix mobile panel",
                    outcome="Fixed panel auto-open on mobile.",
                    raw_reply="Fixed in index.html so the mobile panel no longer locks full-screen on phones, added a Close button at the top of the panel, and verified all 33 JS tests pass cleanly on refresh.",
                ),
                ChatExchange(turn=3, ask="A", outcome="", raw_reply=""),
            ],
        )
        sigs = _chat_turn_signatures([sess])
        self.assertIn(sess.session_id, sigs)
        turn_num, rlen, _mt = sigs[sess.session_id]
        self.assertEqual(turn_num, 2)
        self.assertGreaterEqual(rlen, 160)

        digest, _ai = _session_digest_payload(sess, enable_ai=False)
        self.assertTrue(digest["is_working"])
        self.assertEqual(digest["latest_turn"]["ask"], "A")
        self.assertFalse(digest["latest_turn"]["ready"])

    def test_discover_chat_visuals_prioritizes_newest_deliverable_images(self) -> None:
        import os
        import tempfile
        import time
        import time
        from mindboard.context import ChatSession, discover_chat_visuals

        with tempfile.TemporaryDirectory() as td:
            conv_dir = Path(td) / "conv-abc"
            logs_dir = conv_dir / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            tfile = logs_dir / "transcript.jsonl"
            tfile.write_text("", encoding="utf-8")

            img1 = conv_dir / "alice-era-m1m2m3.jpg"
            img2 = conv_dir / "mobile-framing-ruler.jpg"
            tiny = conv_dir / "tiny-icon.png"
            img1.write_bytes(b"\xff\xd8\xff" + b"a" * 20000)
            img2.write_bytes(b"\xff\xd8\xff" + b"b" * 20000)
            tiny.write_bytes(b"\x89PNG" + b"c" * 500)
            os.utime(img1, (time.time() - 300, time.time() - 300))
            os.utime(img2, (time.time() - 10, time.time() - 10))

            sess = ChatSession(
                session_id="conv-abc",
                source="antigravity",
                path=tfile,
                mtime=time.time(),
                repo_root=td,
                user_messages=["test"],
            )
            visuals = discover_chat_visuals(sess)
            self.assertEqual(len(visuals), 2)
            self.assertEqual(visuals[0]["name"], "mobile-framing-ruler.jpg")
            self.assertEqual(visuals[0]["label"], "Mobile Framing Ruler")
            self.assertEqual(visuals[1]["name"], "alice-era-m1m2m3.jpg")

    def test_strip_generic_doc_prefix_removes_mystery_labels(self) -> None:
        from mindboard.context import _strip_generic_doc_prefix

        self.assertEqual(_strip_generic_doc_prefix("Implementation Note: Instant Interrupt Quips"), "Instant Interrupt Quips")
        self.assertEqual(_strip_generic_doc_prefix("Design Spec — Call Screen Framing"), "Call Screen Framing")
        self.assertEqual(_strip_generic_doc_prefix("Cast Scenery Proof — 4 Distinct Rooms"), "Cast Scenery Proof — 4 Distinct Rooms")

    def test_dispatch_adapters_and_live_preview_discovery(self) -> None:
        import time
        from mindboard.context import ChatExchange, ChatSession, discover_live_previews
        from mindboard.dispatch import _extract_match_tokens, list_available_editors

        editors = {e["id"]: e for e in list_available_editors()}
        for eid in ("claude", "antigravity", "cursor", "windsurf", "vscode", "codex"):
            self.assertIn(eid, editors)

        toks = _extract_match_tokens("Photo refresh + streetwear lock", "Choose different outfits for kaway")
        self.assertIn("kaway", toks)

        sess = ChatSession(
            session_id="339a3414-bf56-41dc-a038-b48b82997b93",
            source="antigravity",
            path=Path("/tmp/transcript.jsonl"),
            mtime=time.time(),
            repo_root="/tmp/demo",
            user_messages=["test mobile"],
            exchanges=[
                ChatExchange(
                    turn=1,
                    ask="test mobile",
                    outcome="Refresh http://127.0.0.1:8791/app?c=alice in mobile view.",
                    raw_reply="Refresh http://127.0.0.1:8791/app?c=alice in mobile view (ignore http://127.0.0.1:8844).",
                )
            ],
        )
        previews = discover_live_previews([sess])
        self.assertEqual(len(previews), 1)
        self.assertEqual(previews[0]["port"], 8791)
        self.assertEqual(previews[0]["url"], "http://127.0.0.1:8791/app?c=alice")
        self.assertTrue(previews[0]["prefer_mobile"])

    def test_build_overnight_briefing_surfaces_decisions_and_threads(self) -> None:
        import time
        from mindboard.context import build_overnight_briefing

        fake_ub = {
            "workspace_root": "/tmp/demo",
            "live_previews": [],
            "bubbles": [
                {
                    "id": "chat-abc",
                    "title": "Streetwear shoot",
                    "full_title": "Streetwear photo shoot locked",
                    "category": "chat",
                    "cluster": "proj-acme",
                    "mtime": time.time() - 120,
                    "has_visuals": True,
                    "chat_digest": {
                        "agent": "antigravity",
                        "is_working": False,
                        "visuals": [],
                        "latest_turn": {
                            "what_happened": "All 4 girls are live on port 8791.",
                            "decision": "Pick A or B for Hero's jersey.",
                        },
                    },
                }
            ],
        }
        brief = build_overnight_briefing([], universe_board=fake_ub, enable_ai=False, sessions=[])
        self.assertTrue(brief["ok"])
        self.assertEqual(len(brief["open_decisions"]), 1)
        self.assertIn("Hero", brief["open_decisions"][0]["text"])
        self.assertEqual(len(brief["unfinished_threads"]), 1)
        self.assertEqual(brief["unfinished_threads"][0]["bubble_id"], "chat-abc")

    def test_build_thread_handoff_prompt_from_transcript(self) -> None:
        import tempfile
        import time
        from mindboard.context import build_thread_handoff_prompt

        with tempfile.TemporaryDirectory() as td:
            brain = Path(td) / "brain"
            conv = brain / "conv-handoff-123"
            logs = conv / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            tfile = logs / "transcript.jsonl"
            tfile.write_text(
                "\n".join(
                    [
                        json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Fix Hero top contrast in /Users/dev/repos/acme-app"}),
                        json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Locked red NYC raglan for Hero and staged live on port 8791. Next: run all 4 girls desktop 16:9 shots."}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            out = build_thread_handoff_prompt("conv-handoff-123", agy_brain_dir=brain, claude_projects_dir=Path(td) / "none")
            self.assertTrue(out["ok"])
            self.assertIn("Fresh Chat Handoff", out["handoff_prompt"])
            self.assertIn("Fix Hero top contrast", out["handoff_prompt"])
            self.assertIn("red NYC raglan", out["handoff_prompt"])

    def test_parse_markdown_tree_and_clean_word_clipping(self) -> None:
        from mindboard.ai_engine import _clip_words
        from mindboard.docs_engine import parse_markdown_tree

        self.assertEqual(_clip_words("Founding copy map & creator monetization", 36), "Founding copy map & creator…")
        self.assertNotIn("monetiza", _clip_words("Founding copy map & creator monetization", 36))

        sample_md = """# acme.example Complete Copy Map

## Part 1 — Flagship Homepage

### Hero (Punch 1 — Callable Media)
> **H1:** `don’t just watch them. call them.`
> **CTAs:** `Call alice · $1 for 3 min`

- **What it does:** Opens with the cultural behavior everyone already recognizes.
- **Drives conversion:** Zero category stigma and $1 impulse entry.
- **Establishes the business:** Tells YC the why now and expansion wedge.

## 1 Contradiction Spotted During Audit
- **FAQ #2 vs. Card 04:** FAQ #2 still says never use a real likeness.
- **Easy fix:** Allow verified creators licensing an official twin.
"""
        tree = parse_markdown_tree(sample_md, title="acme.example Complete Copy Map")
        self.assertEqual(len(tree), 2)
        hero = tree[0]
        self.assertEqual(hero["badge"], "HERO")
        self.assertEqual(hero["tone"], "conversion")
        self.assertIn("don’t just watch them", hero["headline"])
        b_labels = [b["label"] for b in hero["branches"]]
        self.assertIn("Live Copy", b_labels)
        self.assertIn("Drives conversion", b_labels)
        self.assertIn("Establishes the business", b_labels)
        self.assertEqual(tree[1]["tone"], "alert")
        self.assertEqual(tree[1]["badge"], "FIX")

        # Short visual/file-path stub must NOT generate a fake 1-topic "Overview & Frame" tree,
        # and AI/tree prose sanitizers must strip em dashes and job UUIDs cleanly
        from mindboard.ai_engine import _clean_ai_prose

        stub_md = "# Kaway 6-Panel Character Sheet\n\n![Kaway](kaway.png)\n\nSaved to data/characters/sheets/kaway.png (2048×1360, job 18840faf-d871-4153-b1db-cc1133271cde). Identity reference only — never upload multi-panel sheets directly to Vidu.\n"
        self.assertEqual(parse_markdown_tree(stub_md, title="Kaway 6-Panel Character Sheet"), [])
        cleaned = _clean_ai_prose("Identity reference only — never upload (2048×1360, job 18840faf-d871-4153-b1db-cc1133271cde).")
        self.assertNotIn("—", cleaned)
        self.assertNotIn("18840faf", cleaned)

    def test_calendar_extracts_roadmap_and_persists_manual_items(self) -> None:
        import tempfile
        import time
        from datetime import date
        from mindboard.calendar_engine import CalendarStore

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "it."
            (ws / "docs").mkdir(parents=True)
            (ws / "docs" / "ROADMAP.md").write_text(
                """# acme roadmap
**Locked 2026-12-11.**

| # | Stage | Dates | Done when | Owner |
|---|---|---|---|---|
| 2 | **Funnel build** | Fri 12 – Mon 15 | Staging checkout live | Agents |
| 5 | **Organic launch** | Fri 19 → | 2-3 clips/day | Troy |

| By | Paid trials | Packs | Note |
|---|---|---|---|
| Thu 18 Dec | 5 | 0 | friends |
| Fri 19 Dec | 1 stranger | — | first paying customer |
""",
                encoding="utf-8",
            )
            cal = CalendarStore(Path(td) / ".mindboard-calendar.json")
            created = cal.add_item(
                title="Record Screen Studio demo",
                start_date="2026-12-14",
                end_date="2026-12-15",
                kind="todo",
                project="Mindboard",
            )
            self.assertTrue(created["id"].startswith("cal-"))

            payload = cal.build_payload([str(ws)], today=date(2026, 12, 13))
            self.assertTrue(payload["ok"])
            titles = [it["title"] for it in payload["items"]]
            self.assertTrue(any("Funnel build" in t for t in titles))
            self.assertTrue(any("Organic launch" in t for t in titles))
            self.assertIn("Record Screen Studio demo", titles)

            # Toggle done on manual & auto items
            cal.update_item(created["id"], {"done": True})
            auto_id = next(it["id"] for it in payload["items"] if it["id"].startswith("auto-"))
            cal.update_item(auto_id, {"done": True})
            after = cal.build_payload([str(ws)], today=date(2026, 12, 13))
            by_id = {it["id"]: it for it in after["items"]}
            self.assertTrue(by_id[created["id"]]["done"])
            self.assertTrue(by_id[auto_id]["done"])

            # Delete manual item
            self.assertTrue(cal.delete_item(created["id"]))
            after_del = cal.build_payload([str(ws)], today=date(2026, 12, 13))
            self.assertNotIn(created["id"], {it["id"] for it in after_del["items"]})

    def test_extract_linked_html_pages_resolves_file_links(self) -> None:
        import tempfile
        import time
        from mindboard.docs_engine import extract_linked_html_pages

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "it."
            (repo / "landing").mkdir(parents=True)
            html_file = repo / "landing" / "index.html"
            html_file.write_text("<html><head></head><body><h1>acme</h1></body></html>", encoding="utf-8")
            md = f"Live on [landing/index.html](file://{html_file}) and `landing/index.html`."
            pages = extract_linked_html_pages(md, [str(repo)])
            self.assertEqual(len(pages), 1)
            self.assertEqual(pages[0]["rel_path"], "landing/index.html")
            self.assertEqual(pages[0]["preview_url"], "/preview-file/it./landing/index.html")

    def test_preferences_store_and_human_only_owner_classification(self) -> None:
        import tempfile
        import time
        from datetime import date
        from mindboard.calendar_engine import CalendarStore
        from mindboard.prefs import PreferencesStore

        with tempfile.TemporaryDirectory() as td:
            pstore = PreferencesStore(Path(td) / ".mindboard-prefs.json")
            defaults = pstore.get()
            self.assertTrue(defaults["calendar"]["my_todos_only"])
            self.assertFalse(defaults["calendar"]["include_shared_gates"])
            self.assertTrue(defaults["auto_brief_enabled"])
            self.assertEqual(defaults["auto_brief_time"], "09:00")

            updated = pstore.update({
                "panel_side": "left",
                "canvas_motion": "settled",
                "edge_style": "relaxed",
                "focus_pulse": "active",
                "reduce_motion": True,
                "auto_brief_enabled": True,
                "auto_brief_time": "8:30",
                "glass_dark": {"pop": 245, "title_vivid": 220},
                "calendar": {"default_tab": "todos", "show_completed": True},
            })
            self.assertEqual(updated["auto_brief_time"], "08:30")
            # Invalid times sanitize back to default 09:00
            bad_time = pstore.update({"auto_brief_time": "25:99"})
            self.assertEqual(bad_time["auto_brief_time"], "09:00")
            updated = pstore.update({"auto_brief_time": "08:30"})
            self.assertEqual(updated["panel_side"], "left")
            self.assertEqual(updated["canvas_motion"], "settled")
            self.assertEqual(updated["edge_style"], "relaxed")
            self.assertEqual(updated["focus_pulse"], "active")
            self.assertTrue(updated["reduce_motion"])
            self.assertEqual(updated["glass_dark"]["pop"], 245)
            self.assertEqual(updated["glass_dark"]["title_vivid"], 220)
            self.assertEqual(updated["calendar"]["default_tab"], "todos")
            self.assertTrue(updated["calendar"]["show_completed"])
            # Clamp high out-of-range values cleanly at 260 / 240
            clamped = pstore.update({"glass_dark": {"pop": 999, "title_vivid": 999}})
            self.assertEqual(clamped["glass_dark"]["pop"], 260)
            self.assertEqual(clamped["glass_dark"]["title_vivid"], 240)
            # Reload fresh instance from disk to verify persistence
            reloaded = PreferencesStore(Path(td) / ".mindboard-prefs.json").get()
            self.assertEqual(reloaded["panel_side"], "left")
            self.assertEqual(reloaded["glass_dark"]["pop"], 260)
            self.assertEqual(reloaded["calendar"]["default_tab"], "todos")

            ws = Path(td) / "it."
            (ws / "docs").mkdir(parents=True)
            (ws / "docs" / "ROADMAP.md").write_text(
                """# acme roadmap
**Locked 2026-12-11.**

| # | Stage | Dates | Done when | Owner |
|---|---|---|---|---|
| 0 | **Accounts** | Thu 11 – Fri 12 | Stripe applied | Founder |
| 2 | **Funnel build** | Fri 12 – Mon 15 | Staging checkout | Agents overnight |

### 0. Accounts (Founder only; these block everything)
- **Stripe:** apply now.
- **Domain:** acme.example (locked & bought 2026-12-11).
""",
                encoding="utf-8",
            )
            cal = CalendarStore(Path(td) / ".mindboard-calendar.json")
            payload = cal.build_payload([str(ws)], today=date(2026, 12, 13))
            by_title = {it["title"]: it for it in payload["items"]}
            self.assertEqual(by_title["Stage 2 · Funnel build"]["owner"], "agent")
            self.assertFalse(by_title["Stage 2 · Funnel build"]["human_only"])
            self.assertEqual(by_title["Stage 0 · Accounts"]["owner"], "me")
            self.assertTrue(by_title["Stage 0 · Accounts"]["human_only"])
            stripe_item = next(it for it in payload["items"] if it["title"].startswith("Stripe:"))
            self.assertTrue(stripe_item["human_only"])
            self.assertFalse(stripe_item["done"])
            domain_item = next(it for it in payload["items"] if it["title"].startswith("Domain:"))
            self.assertTrue(domain_item["done"])

    def test_calendar_done_writes_back_to_markdown_and_notifies_agent_inbox(self) -> None:
        import tempfile
        import time
        from datetime import date
        from mindboard.agent_sync import consume_pending_edits, format_agent_notice
        from mindboard.calendar_engine import CalendarStore, sync_calendar_completion_to_agents

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "it."
            (ws / "docs").mkdir(parents=True)
            roadmap = ws / "docs" / "ROADMAP.md"
            orig_md = """# acme roadmap
**Locked 2026-12-11.**

| # | Stage | Dates | Done when | Owner |
|---|---|---|---|---|
| 0 | **Accounts** | Thu 11 – Fri 12 | Stripe applied | Founder |

### 0. Accounts (Founder only; these block everything)
- **Stripe:** apply now.
"""
            roadmap.write_text(orig_md, encoding="utf-8")
            cal = CalendarStore(Path(td) / ".mindboard-calendar.json")
            inbox = Path(td) / "inbox.jsonl"
            cursors = Path(td) / "cursors.json"

            payload = cal.build_payload([str(ws)], today=date(2026, 12, 13))
            stripe = next(it for it in payload["items"] if it["title"].startswith("Stripe:"))

            # 1. Mark DONE -> writes [DONE 2026-12-13] to ROADMAP.md + notifies terminal agent inbox
            sync_info = sync_calendar_completion_to_agents(stripe, True, [str(ws)], today=date(2026, 12, 13), inbox_path=inbox)
            self.assertEqual(sync_info["synced_doc"], "docs/ROADMAP.md")
            self.assertTrue(sync_info["agent_notified"])
            updated_md = roadmap.read_text(encoding="utf-8")
            self.assertIn("- **Stripe:** [DONE 2026-12-13] apply now.", updated_md)

            # Re-parsing ROADMAP.md preserves the exact same item ID and sees done=True from disk!
            payload2 = cal.build_payload([str(ws)], today=date(2026, 12, 13))
            stripe2 = next(it for it in payload2["items"] if it["id"] == stripe["id"])
            self.assertTrue(stripe2["done"])

            # Terminal agent hook immediately receives a clear COMPLETED directive
            events = consume_pending_edits(str(ws), "claude-sess-1", inbox_path=inbox, cursors_path=cursors)
            notice = format_agent_notice(events)
            self.assertIn("COMPLETED (2026-12-13)", notice)
            self.assertIn("Stripe: apply now.", notice)

            # 2. Uncheck -> cleanly restores original ROADMAP.md line without leaving artifacts
            sync_calendar_completion_to_agents(stripe2, False, [str(ws)], today=date(2026, 12, 13), inbox_path=inbox)
            restored_md = roadmap.read_text(encoding="utf-8")
            self.assertEqual(restored_md, orig_md)

    def test_book_workspace_archetype_and_zero_cross_project_link_to_acme(self) -> None:
        from mindboard.docs_engine import detect_workspace_kind

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Startup repo (acme)
            acme_repo = root / "repos" / "acme-app"
            acme_repo.mkdir(parents=True)
            (acme_repo / "AGENTS.md").write_text("# acme\n- **Public brand name:** `acme`\n", encoding="utf-8")

            # 2. Book workspace (non-git, spaces in folder name, prose containing 'academic' & 'reading')
            book_dir = root / "Documents" / "Field Notes"
            book_dir.mkdir(parents=True)
            (book_dir / "BOOK_MAP.md").write_text(
                "# Field Notes — Book Map\n\n> Built from lived observation without academic name-dropping.\n\n## Cornerstones\n- [Cornerstone I](./01-cornerstone-first-principles.md)\n",
                encoding="utf-8",
            )
            (book_dir / "01-cornerstone-first-principles.md").write_text(
                "# Field Notes — Cornerstone I: First Principles & Clear Writing\n\n> Core thesis on sharper reading of faces without academic jargon.\n\n## System Map\nMuscular character armor drops away.\n",
                encoding="utf-8",
            )

            self.assertEqual(detect_workspace_kind(acme_repo), "startup")
            self.assertEqual(detect_workspace_kind(book_dir), "book")

            book_docs = scan_startup_docs(book_dir)
            by_rel = {d.rel_path: d for d in book_docs}
            self.assertEqual(by_rel["BOOK_MAP.md"].category, "thesis")
            self.assertEqual(by_rel["BOOK_MAP.md"].title, "Book Map")
            self.assertEqual(by_rel["01-cornerstone-first-principles.md"].category, "chapter")
            self.assertEqual(by_rel["01-cornerstone-first-principles.md"].title, "I · First Principles")

            # 3. Active chats: one for the book, one completely workspace-less orphan chat
            agy = root / "agy"
            book_log = agy / "conv-book-1" / ".system_generated" / "logs"
            book_log.mkdir(parents=True)
            (book_log / "transcript.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "content": "<USER_REQUEST>\nUpdate Cornerstone I in Field Notes\n</USER_REQUEST>",
                        }),
                        json.dumps({
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "content": f"Updated [BOOK_MAP.md](file://{str(book_dir).replace(' ', '%20')}/BOOK_MAP.md) cleanly.",
                        }),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            # Also create a userFacing book artifact with "academic" and "reading" in summary (must NOT classify as growth!)
            art_md = agy / "conv-book-1" / "cornerstone_01_first_principles.md"
            art_md.write_text(
                "# Field Notes — Cornerstone I: First Principles & Clear Writing\n\n" + ("Somatic presence and sharper reading. " * 10),
                encoding="utf-8",
            )
            (agy / "conv-book-1" / "cornerstone_01_first_principles.md.metadata.json").write_text(
                json.dumps({"userFacing": True, "summary": "Updated Cornerstone I with sharper reading and zero academic labels."}),
                encoding="utf-8",
            )

            orphan_log = agy / "conv-orphan-2" / ".system_generated" / "logs"
            orphan_log.mkdir(parents=True)
            (orphan_log / "transcript.jsonl").write_text(
                json.dumps({
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>\nRandom standalone brainstorm with no folder\n</USER_REQUEST>",
                })
                + "\n",
                encoding="utf-8",
            )

            uni = build_universe_board([str(acme_repo), str(book_dir)], agy_brain_dir=agy, claude_projects_dir=root / "no-claude")
            by_id = {b["id"]: b for b in uni["bubbles"]}
            clusters = {c["id"]: c for c in uni["clusters"]}

            # Book gets its own 'book' hub & cluster (never startup repo / never acme!)
            book_hub = next(b for b in uni["bubbles"] if b.get("repo_kind") == "book" and b.get("size") == "xl")
            self.assertEqual(book_hub["category"], "book")
            self.assertEqual(book_hub["repo_state"]["kind"], "book")
            self.assertFalse(book_hub["repo_state"]["has_git"])
            self.assertEqual(clusters[book_hub["cluster"]]["kind"], "book")

            # Book artifact stays in the book cluster with category 'chapter' (NOT 'growth' and NOT 'proj-acme')
            art_b = next(b for b in uni["bubbles"] if b["id"].startswith("art-conv-b"))
            self.assertEqual(art_b["cluster"], book_hub["cluster"])
            self.assertEqual(art_b["category"], "chapter")
            self.assertEqual(art_b["title"], "I · First Principles")

            # Orphan chat stays in 'general-chats' (NEVER dumped into proj-acme!)
            orphan_b = next(b for b in uni["bubbles"] if b["id"].startswith("chat-conv-orpha"))
            self.assertEqual(orphan_b["cluster"], "general-chats")

            # ZERO links between acme and Field Notes!
            acme_ids = {b["id"] for b in uni["bubbles"] if b.get("cluster") == "proj-acme"}
            book_ids = {b["id"] for b in uni["bubbles"] if b.get("cluster") == book_hub["cluster"]}
            cross_links = [
                l for l in uni["links"]
                if (l["source"] in acme_ids and l["target"] in book_ids)
                or (l["target"] in acme_ids and l["source"] in book_ids)
            ]
            self.assertEqual(cross_links, [])

            # Manuscript spine is ordered: Book Map first, then chapters ascending!
            spine = book_hub["repo_state"]["chapters"]
            self.assertEqual(spine[0]["rel_path"], "BOOK_MAP.md")
            self.assertEqual(spine[0]["category"], "thesis")
            self.assertEqual(spine[1]["rel_path"], "01-cornerstone-first-principles.md")
            self.assertEqual(spine[1]["category"], "chapter")

            # Cross-workspace chat: a Mindboard coding chat that also reads Field Notes
            # links directly to the book hub via affinity='cross' (while still ZERO link to acme!)
            mb_repo = root / "repos" / "mindboard"
            mb_repo.mkdir(parents=True)
            (mb_repo / "AGENTS.md").write_text("# Mindboard\n", encoding="utf-8")
            cross_log = agy / "conv-cross-3" / ".system_generated" / "logs"
            cross_log.mkdir(parents=True)
            (cross_log / "transcript.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "content": f"<USER_REQUEST>\nFix Mindboard in {mb_repo} for {book_dir}\n</USER_REQUEST>",
                        }),
                        json.dumps({
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "content": f"Updated {mb_repo}/AGENTS.md and {mb_repo}/AGENTS.md for {book_dir}/BOOK_MAP.md",
                            "tool_calls": [
                                {"name": "edit_file", "arguments": {"Path": str(mb_repo / "AGENTS.md")}},
                                {"name": "edit_file", "arguments": {"Path": str(mb_repo / "AGENTS.md")}},
                                {"name": "read_file", "arguments": {"Path": str(book_dir / "BOOK_MAP.md")}},
                            ],
                        }),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            uni2 = build_universe_board([str(acme_repo), str(mb_repo), str(book_dir)], agy_brain_dir=agy, claude_projects_dir=root / "no-claude")
            cross_chat = next(b for b in uni2["bubbles"] if b["id"].startswith("chat-conv-cross"))
            book_hub2 = next(b for b in uni2["bubbles"] if b.get("repo_kind") == "book" and b.get("size") == "xl")
            chat_to_book = [
                l for l in uni2["links"]
                if l["source"] == cross_chat["id"] and l["target"] == book_hub2["id"] and l.get("affinity") == "cross"
            ]
            self.assertEqual(len(chat_to_book), 1)

    def test_voice_command_router_resolves_recent_marketing_chapters_and_actions(self) -> None:
        from mindboard.voice_engine import resolve_voice_command

        board = {
            "id": "universe",
            "clusters": [
                {"id": "proj-acme", "label": "ACME", "active_rank": 0},
                {"id": "proj-field-notes", "label": "FIELD NOTES · BOOK", "active_rank": 2},
                {"id": "proj-mindboard", "label": "MINDBOARD", "active_rank": 1},
            ],
            "bubbles": [
                {"id": "repo-acme", "title": "acme", "category": "thesis", "size": "xl", "cluster": "proj-acme", "mtime": 100, "repo_state": {"brand": "acme"}},
                {"id": "acme-north-star", "title": "acme · North Star", "category": "growth", "size": "md", "cluster": "proj-acme", "doc_path": "docs/guides/marketing-north-star.md", "mtime": 120},
                {"id": "acme-roadmap", "title": "acme · Roadmap", "category": "now", "size": "md", "cluster": "proj-acme", "doc_path": "docs/ROADMAP.md", "mtime": 110},
                {"id": "repo-field-notes", "title": "Field Notes", "category": "book", "size": "xl", "cluster": "proj-field-notes", "mtime": 500, "repo_state": {"brand": "Field Notes"}},
                {"id": "philo-c3", "title": "III · Timing And Craft", "full_title": "Cornerstone III: Timing And Craft", "category": "chapter", "size": "md", "cluster": "proj-field-notes", "doc_path": "03-cornerstone-timing-and-craft.md", "mtime": 510},
                {"id": "chat-latest", "title": "Design Systems Notes", "category": "chat", "size": "md", "cluster": "proj-field-notes", "mtime": 600},
            ],
        }

        # 1. Most recent project -> Field Notes (highest mtime & rank)
        r1 = resolve_voice_command("show me my most recent project", board)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["action"], "select_bubble")
        self.assertEqual(r1["bubble_id"], "repo-field-notes")

        # 2. Project + category with phonetic STT typo ("acm" -> acme marketing)
        r2 = resolve_voice_command("show me marketing for acm", board)
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["bubble_id"], "acme-north-star")

        # 3. Spoken chapter/cornerstone number ("open cornerstone three")
        r3 = resolve_voice_command("open cornerstone three", board)
        self.assertTrue(r3["ok"])
        self.assertEqual(r3["bubble_id"], "philo-c3")

        # 4. System actions (overnight, calendar, fit, reply dictation)
        self.assertEqual(resolve_voice_command("where did I leave off", board)["action"], "overnight")
        self.assertEqual(resolve_voice_command("hide calendar", board)["value"], "close")
        self.assertEqual(resolve_voice_command("show everything", board)["action"], "fit")
        r_rep = resolve_voice_command("reply lock in the crimson header", board)
        self.assertEqual(r_rep["action"], "reply_draft")
        self.assertEqual(r_rep["value"], "lock in the crimson header")

        # 5. Unified Browser voice triggers (including Phone / Desktop frame toggle)
        self.assertEqual(resolve_voice_command("open my browser", board)["action"], "web_browser")
        self.assertEqual(resolve_voice_command("phone mode", board)["value"], "phone")
        self.assertEqual(resolve_voice_command("desktop mode", board)["value"], "desktop")
        self.assertEqual(resolve_voice_command("live preview", board)["action"], "web_browser")
        self.assertEqual(resolve_voice_command("pin this tab", board)["action"], "pin_browser_tab")
        r_search = resolve_voice_command("search web for apple webkit wkwebview", board)
        self.assertEqual(r_search["action"], "web_browser_open")
        self.assertEqual(r_search["value"], "apple webkit wkwebview")

    def test_dual_browser_bridge_permissions_rpc_pinning_and_turn1_workspace(self) -> None:
        import threading
        import time
        import urllib.error
        import urllib.request
        from mindboard.browser_bridge import BrowserBridge, WebPinStore
        from mindboard.context import _parse_antigravity_transcript

        bridge = BrowserBridge()

        # 1. Unified browser defaults to Co-Pilot ON so agents can act in the user's browser out of the box
        self.assertEqual(bridge.get_status("web")["state"]["mode"], "copilot")
        ok_read, _ = bridge.check_permission("web", "read", {})
        self.assertTrue(ok_read)
        ok_default_click, _ = bridge.check_permission("web", "click", {"ref": "@e1"})
        self.assertTrue(ok_default_click)

        # Users can optionally flip Read-Only ON in-pane: read/snapshot allowed, external click blocked
        bridge.set_web_mode("readonly")
        ok_click, denial = bridge.check_permission("web", "click", {"ref": "@e1"})
        self.assertFalse(ok_click)
        self.assertEqual((denial or {}).get("status"), "readonly_blocked")

        # 2. Automatic Per-Origin Safety: localhost / 127.0.0.1 / /preview-file/ are automatically Agent R/W even while mode == readonly!
        ok_local_nav, _ = bridge.check_permission("web", "navigate", {"url": "http://127.0.0.1:8791/app"})
        self.assertTrue(ok_local_nav)
        bridge.update_channel_state("web", {"url": "http://localhost:5173/"})
        ok_local_click, _ = bridge.check_permission("web", "click", {"ref": "@e1"})
        self.assertTrue(ok_local_click)
        # External origin stays Read-Only until Co-Pilot is flipped ON
        bridge.update_channel_state("web", {"url": "https://github.com/sparemonitor/sparemonitor"})
        ok_ext_click, ext_denial = bridge.check_permission("web", "click", {"ref": "@e1"})
        self.assertFalse(ok_ext_click)
        self.assertEqual((ext_denial or {}).get("status"), "readonly_blocked")

        # Legacy `dev` channel alias stays autonomous on localhost/empty state
        bridge.update_channel_state("web", {"url": ""})
        ok_dev_click, _ = bridge.check_permission("dev", "click", {"ref": "@e1"})
        self.assertTrue(ok_dev_click)

        # 3. Switching `web` to `copilot` unlocks navigation/clicks, while CAPTCHA & payment card fields still yield to human
        bridge.set_web_mode("copilot")
        ok_web_click, _ = bridge.check_permission("web", "click", {"ref": "@e2"})
        self.assertTrue(ok_web_click)
        ok_cap, cap_denial = bridge.check_permission("web", "click", {"text": "Verify you are human Cloudflare Turnstile"})
        self.assertFalse(ok_cap)
        self.assertEqual((cap_denial or {}).get("status"), "yield_to_human")
        ok_pay, pay_denial = bridge.check_permission("web", "fill", {"selector": "input[name='cc-number']"})
        self.assertFalse(ok_pay)
        self.assertEqual((pay_denial or {}).get("gate"), "payment_field")

        # 3b. Switching `web` to `auto` disables confirm_destructive while keeping CAPTCHA & payment field guardrails locked
        st_auto = bridge.set_web_mode("auto")
        self.assertEqual(st_auto["mode"], "auto")
        self.assertFalse(st_auto["confirm_destructive"])
        ok_cap_auto, cap_auto_denial = bridge.check_permission("web", "click", {"text": "Verify you are human Cloudflare Turnstile"})
        self.assertFalse(ok_cap_auto)
        self.assertEqual((cap_auto_denial or {}).get("status"), "yield_to_human")
        ok_pay_auto, pay_auto_denial = bridge.check_permission("web", "fill", {"selector": "input[name='cc-number']"})
        self.assertFalse(ok_pay_auto)
        self.assertEqual((pay_auto_denial or {}).get("gate"), "payment_field")

        # Toggling confirm_destructive couples cleanly with copilot <-> auto without unlocking readonly
        st_back_co = bridge.set_web_mode(None, confirm_destructive=True)
        self.assertEqual(st_back_co["mode"], "copilot")
        self.assertTrue(st_back_co["confirm_destructive"])
        st_to_auto = bridge.set_web_mode(None, confirm_destructive=False)
        self.assertEqual(st_to_auto["mode"], "auto")
        self.assertFalse(st_to_auto["confirm_destructive"])
        st_ro_safe = bridge.set_web_mode("readonly")
        self.assertEqual(st_ro_safe["mode"], "readonly")
        self.assertTrue(st_ro_safe["confirm_destructive"])
        st_ro_cd = bridge.set_web_mode(None, confirm_destructive=False)
        self.assertEqual(st_ro_cd["mode"], "readonly")
        self.assertFalse(st_ro_cd["confirm_destructive"])
        bridge.set_web_mode("copilot")

        # 4. Sub-15ms event-driven RPC round-trip (execute_command <-> complete_command)
        def fake_broadcast(event: str, payload: dict) -> None:
            self.assertEqual(event, "browser_cmd")
            cid = payload["cmd_id"]
            threading.Timer(
                0.005,
                lambda: bridge.complete_command(
                    cid,
                    {
                        "ok": True,
                        "url": "https://github.com/sparemonitor/sparemonitor",
                        "title": "sparemonitor/sparemonitor",
                        "elements": [{"ref": "@e1", "tag": "button", "label": "Star"}],
                    },
                ),
            ).start()

        t0 = time.perf_counter()
        rpc_res = bridge.execute_command("web", "snapshot", {"limit": 20}, fake_broadcast, timeout=1.0)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(rpc_res["ok"])
        self.assertTrue(rpc_res["live_client"])
        self.assertLess(elapsed_ms, 150.0)
        self.assertEqual(rpc_res["elements"][0]["ref"], "@e1")

        # 5. Live HTTP `/api/browser/*` + `/preview-file/` agent script injection + WebPinStore
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "demo-ws"
            ws.mkdir()
            (ws / "index.html").write_text("<html><head><title>Demo</title></head><body><button>Go</button></body></html>", encoding="utf-8")
            boards_dir = root / "boards"
            boards_dir.mkdir()
            (boards_dir / "main.json").write_text(
                json.dumps({"id": "main", "title": "Main", "workspace_root": str(ws), "bubbles": [], "links": []}),
                encoding="utf-8",
            )
            web_dir = root / "web"
            web_dir.mkdir()
            for f in ("index.html", "styles.css", "app.js"):
                (web_dir / f).write_text("/* ok */", encoding="utf-8")

            srv, _, _, stop_ev = make_server("127.0.0.1", 0, boards_dir=boards_dir, web_dir=web_dir, enable_live_context=False)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                # Preview file injects `__mbAgent`
                with opener.open(f"http://127.0.0.1:{port}/preview-file/demo-ws/index.html", timeout=3) as r:
                    html_out = r.read().decode("utf-8")
                self.assertIn("window.__mbAgent", html_out)

                # Status endpoint shows dev=autonomous and web=copilot by default
                with opener.open(f"http://127.0.0.1:{port}/api/browser/status", timeout=3) as r:
                    st_out = json.loads(r.read().decode("utf-8"))
                self.assertEqual(st_out["dev"]["mode"], "autonomous")
                self.assertEqual(st_out["web"]["mode"], "copilot")

                # Opening a relative workspace HTML path ('index.html') resolves straight to /preview-file/<repo>/index.html
                auth_hdrs = {"Content-Type": "application/json", "X-SpareMonitor-Token": srv.auth_token}
                req_open_html = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/browser/act",
                    data=json.dumps({"channel": "web", "action": "open", "url": "index.html", "timeout": 0.2}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                )
                with opener.open(req_open_html, timeout=3) as r:
                    open_html_out = json.loads(r.read().decode("utf-8"))
                self.assertTrue(open_html_out["ok"])
                self.assertEqual(open_html_out["url"], f"http://127.0.0.1:{port}/preview-file/demo-ws/index.html")

                # Explicitly switching `web` to `readonly` and mutating an external site returns HTTP 403
                req_ro = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/browser/mode",
                    data=json.dumps({"mode": "readonly"}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                )
                opener.open(req_ro, timeout=3).read()
                req_sync_ext = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/browser/sync",
                    data=json.dumps({"channel": "web", "url": "https://example.com"}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                )
                opener.open(req_sync_ext, timeout=3).read()
                req_block = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/browser/act",
                    data=json.dumps({"channel": "web", "action": "click", "ref": "@e1"}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(req_block, timeout=3)
                self.assertEqual(ctx.exception.code, 403)

                # Pinning a web URL creates a `webpin-*` reference orb
                req_pin = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/browser/pin",
                    data=json.dumps({
                        "channel": "web",
                        "url": "https://developer.apple.com/documentation/webkit",
                        "title": "Apple WebKit Docs",
                        "summary": "Native WKWebView reference.",
                        "board_id": "main",
                    }).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                )
                with opener.open(req_pin, timeout=3) as r:
                    pin_out = json.loads(r.read().decode("utf-8"))
                self.assertTrue(pin_out["ok"])
                self.assertTrue(pin_out["pin"]["id"].startswith("webpin-"))
            finally:
                stop_ev.set()
                srv.shutdown()
                srv.server_close()

            # 6. Turn-1 chat workspace resolution before any absolute path appears in transcript
            fake_conv = root / "brain" / "2a4c8028-test" / ".system_generated" / "logs"
            fake_conv.mkdir(parents=True)
            t_path = fake_conv / "transcript.jsonl"
            t_path.write_text(
                json.dumps({
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>this is the first official chat in the mindboard repo yayy</USER_REQUEST>",
                }) + "\n",
                encoding="utf-8",
            )
            parsed_s = _parse_antigravity_transcript(t_path)
            self.assertIsNotNone(parsed_s)
            if (Path.home() / "repos" / "mindboard").is_dir():
                self.assertEqual(parsed_s.repo_root, str(Path.home() / "repos" / "mindboard"))


class TestProgressReviewRail(unittest.TestCase):
    def test_briefing_progress_focus_check_and_checkoff_persistence(self) -> None:
        from mindboard.context import build_overnight_briefing
        from mindboard.prefs import DailyProgressStore, PreferencesStore

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pstore = DailyProgressStore(root / ".mindboard-progress.json")
            prefs_store = PreferencesStore(root / ".mindboard-prefs.json")

            # Preferences persist brief_rail state & clamp width/height/scale cleanly
            updated_prefs = prefs_store.update({"brief_rail": {"open": True, "mode": "wrapup", "width": 1400, "height": 740, "scale": 2.8}})
            self.assertTrue(updated_prefs["brief_rail"]["open"])
            self.assertEqual(updated_prefs["brief_rail"]["mode"], "wrapup")
            self.assertEqual(updated_prefs["brief_rail"]["width"], 920)
            self.assertEqual(updated_prefs["brief_rail"]["height"], 740)
            self.assertAlmostEqual(updated_prefs["brief_rail"]["scale"], 1.9, places=3)

            now_ts = __import__("time").time()
            fake_uni = {
                "workspace_root": str(root),
                "bubbles": [
                    {
                        "id": "chat-launch",
                        "title": "Launch Copy Map",
                        "full_title": "Launch Copy Map & Pricing",
                        "category": "chat",
                        "cluster": "proj-acme",
                        "mtime": now_ts - 120,
                        "summary": "Reviewing launch copy and pricing page FAQ wording.",
                        "chat_digest": {
                            "session_id": "sess-launch-1",
                            "agent": "antigravity",
                            "is_working": False,
                            "locked": ["Locked homepage hero headline"],
                            "latest_turn": {
                                "what_happened": "Updated launch copy map for founder review.",
                                "decision": "Approve FAQ #2 wording before publishing pricing page",
                            },
                        },
                    },
                    {
                        "id": "chat-sidequest",
                        "title": "Sidebar Animation Experiment",
                        "full_title": "Sidebar Animation Experiment",
                        "category": "chat",
                        "cluster": "proj-mindboard",
                        "mtime": now_ts - 600,
                        "summary": "Testing spring curves for sidebar transition.",
                        "chat_digest": {
                            "session_id": "sess-side-2",
                            "agent": "claude",
                            "is_working": False,
                            "latest_turn": {"what_happened": "Tested spring curves."},
                        },
                    },
                ],
                "live_previews": [],
            }
            today_iso = __import__("datetime").date.today().isoformat()
            fake_cal = {
                "ok": True,
                "today": today_iso,
                "items": [
                    {
                        "id": "todo-1",
                        "title": "Record 45s launch demo clip",
                        "project": "acme",
                        "kind": "todo",
                        "owner": "me",
                        "human_only": True,
                        "owner_label": "Only you",
                        "start_date": today_iso,
                        "end_date": today_iso,
                        "done": False,
                    },
                    {
                        "id": "todo-done-1",
                        "title": "Ship dual browser architecture",
                        "project": "MindboarD",
                        "kind": "todo",
                        "owner": "me",
                        "human_only": True,
                        "owner_label": "Only you",
                        "start_date": today_iso,
                        "end_date": today_iso,
                        "done": True,
                    },
                ],
            }

            # 1. Working on aligned bubble -> status == "aligned"
            b_aligned = build_overnight_briefing(
                [str(root)],
                universe_board=fake_uni,
                calendar_payload=fake_cal,
                checked_decisions=pstore.get_checked(),
                active_bubble_id="chat-launch",
                enable_ai=False,
                sessions=[],
            )
            self.assertTrue(b_aligned["ok"])
            self.assertEqual(b_aligned["focus_check"]["status"], "aligned")
            self.assertEqual(b_aligned["unfinished_threads"][0]["cue_kind"], "next")
            self.assertLessEqual(len(b_aligned["unfinished_threads"][0]["glance"]), 58)
            self.assertTrue(b_aligned["unfinished_threads"][0]["glance"].startswith("Approve FAQ"))
            self.assertEqual(b_aligned["progress"]["total_count"], 3)  # 1 decision + 2 todos
            self.assertEqual(b_aligned["progress"]["done_count"], 1)   # todo-done-1
            self.assertEqual(b_aligned["progress"]["open_count"], 2)
            self.assertTrue(len(b_aligned["shipped_today"]) >= 2)
            dec_id = b_aligned["open_decisions"][0]["id"]
            self.assertTrue(dec_id.startswith("dec-"))

            # 2. Working on unrelated bubble -> status == "drift"
            b_drift = build_overnight_briefing(
                [str(root)],
                universe_board=fake_uni,
                calendar_payload=fake_cal,
                checked_decisions=pstore.get_checked(),
                active_bubble_id="chat-sidequest",
                enable_ai=False,
                sessions=[],
            )
            self.assertEqual(b_drift["focus_check"]["status"], "drift")

            # 3. Checking off the decision persists & increments progress count
            checked = pstore.set_checked(dec_id, True, text=b_aligned["open_decisions"][0]["text"], project="acme", bubble_id="chat-launch")
            b_after = build_overnight_briefing(
                [str(root)],
                universe_board=fake_uni,
                calendar_payload=fake_cal,
                checked_decisions=checked,
                active_bubble_id="chat-sidequest",
                enable_ai=False,
                sessions=[],
            )
            self.assertTrue(b_after["open_decisions"][0]["done"])
            self.assertEqual(b_after["progress"]["done_count"], 2)
            self.assertEqual(b_after["progress"]["open_count"], 1)

            # 3b. Even with >6 unchecked decisions, resolved decisions today are NEVER sliced out!
            extra_checked = pstore.set_checked(
                "dec-extra-done",
                True,
                text="Finalized launch checklist earlier today",
                project="acme",
                bubble_id="chat-launch",
            )
            many_artifacts = [
                {
                    "id": f"art-{i}",
                    "title": f"Report {i}",
                    "full_title": f"Visual Report {i}",
                    "category": "growth",
                    "cluster": "proj-acme",
                    "is_artifact": True,
                    "mtime": now_ts - i * 10,
                    "pop_in": {"decision": f"Review report milestone number {i} before deploy"},
                }
                for i in range(4)
            ]
            many_chats = [
                {
                    "id": f"chat-many-{i}",
                    "title": f"Thread {i}",
                    "full_title": f"Active Thread {i}",
                    "category": "chat",
                    "cluster": "proj-acme",
                    "mtime": now_ts - i * 15,
                    "chat_digest": {
                        "session_id": f"sess-m-{i}",
                        "agent": "antigravity",
                        "latest_turn": {"decision": f"Approve chat deliverable number {i} today"},
                    },
                }
                for i in range(4)
            ]
            b_many = build_overnight_briefing(
                [str(root)],
                universe_board={"workspace_root": str(root), "bubbles": many_artifacts + many_chats, "live_previews": []},
                calendar_payload={"items": []},
                checked_decisions=extra_checked,
                enable_ai=False,
                sessions=[],
            )
            done_ids = {d["id"] for d in b_many["open_decisions"] if d.get("done")}
            self.assertIn("dec-extra-done", done_ids)
            self.assertEqual(b_many["progress"]["done_count"], 2)

            # 4. REST endpoint POST /api/briefing/check round-trip
            boards_dir = root / "boards"
            srv, _store, _hub, stop_ev = make_server("127.0.0.1", 0, boards_dir=boards_dir, web_dir=WEB_DIR, enable_live_context=False)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/briefing/check",
                    data=json.dumps({"id": "dec-test123", "done": True, "text": "Approve pricing", "project": "acme"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-SpareMonitor-Token": srv.auth_token},
                    method="POST",
                )
                with opener.open(req, timeout=3) as resp:
                    out = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(out["ok"])
                self.assertIn("progress", out["briefing"])
                self.assertIn("focus_check", out["briefing"])
            finally:
                stop_ev.set()
                srv.shutdown()
                srv.server_close()

    def test_right_pane_lock_and_spotlight_queue_contract(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

        # Required lock button and floating popup notification hooks (inline Next-ready bar removed)
        for marker in (
            'id="btn-lock-drawer"',
            'aria-pressed="false"',
            'id="cold-chat-popup"',
        ):
            self.assertIn(marker, html)
        self.assertNotIn('id="drawer-lock-queue"', html)
        self.assertNotIn(".drawer-lock-queue", css)

        # Reduced-motion accessibility coverage for lock transitions
        self.assertIn(".drawer-lock-btn.locked", css)
        self.assertIn("prefers-reduced-motion: reduce", css)

        # Spotlight gating & queue stepping hooks in app.js (queues pop up as floating notifications)
        for marker in (
            "function setDrawerLocked(",
            "function enqueueLockedSpotlight(",
            "function advanceLockedQueue(",
            "function clearLockedQueue(",
            "DRAWER_LOCK_STORE_KEY",
            "function showReadyCorridorNotification(",
        ):
            self.assertIn(marker, js)

        # Empty-state dark search bar stays visible in the same header position
        self.assertIn("#drawer.peek-window.is-empty-state .doc-search-bar {", css)
        self.assertNotIn("#drawer.peek-window.is-empty-state .doc-search-bar {\n  display: none", css)
        self.assertIn("function collectEmptyStateSearchResults(", js)
        self.assertIn("function renderEmptyStateSearchResults(", js)

        # Right-drawer SSE spotlight handlers must check lock/hold guards before switching away
        # (preview_spotlight targets the separate Browser pane so right-drawer lock intentionally does not block it)
        for ev_name, guard_tokens in (
            ("'chat_spotlight'", ("drawerLocked", "shouldHoldChatSpotlight")),
            ("'doc_spotlight'", ("drawerLocked", "shouldHoldDocSpotlight")),
        ):
            pos = js.find(f"es.addEventListener({ev_name}")
            self.assertGreater(pos, 0, f"Missing SSE listener for {ev_name}")
            next_ev = js.find("es.addEventListener(", pos + 20)
            window = js[pos : (next_ev if next_ev > pos else pos + 12000)]
            self.assertTrue(
                any(tok in window for tok in guard_tokens),
                f"{ev_name} must respect pane lock guards ({guard_tokens})",
            )
        prev_pos = js.find("es.addEventListener('preview_spotlight'")
        self.assertGreater(prev_pos, 0, "Missing SSE listener for 'preview_spotlight'")
        self.assertIn("openPreview(", js[prev_pos : prev_pos + 1200])

    def test_voice_command_overnight_review_and_lock_variants(self):
        from mindboard.voice_engine import resolve_voice_command

        board = {
            "bubbles": [
                {"id": "chat-threads", "title": "Mindboard Left Bar & Threads", "category": "chat", "mtime": 100.0},
                {"id": "doc-code-rev", "title": "Code Review Checklist", "category": "guardrail", "mtime": 90.0},
            ],
            "clusters": [],
        }
        for phrase in (
            "show me overnight review",
            "show me over night review",
            "open review",
            "show me review",
            "show me active threads",
            "open threads",
            "morning review",
            "where did I leave off",
        ):
            res = resolve_voice_command(phrase, board)
            self.assertTrue(res["ok"], f"Expected match for {phrase!r}")
            self.assertEqual(res["action"], "overnight", f"Wrong action for {phrase!r}: {res}")
            self.assertEqual(res["value"], "open", f"Expected open for {phrase!r}")

        for close_phrase in ("hide overnight review", "close review", "collapse threads"):
            res = resolve_voice_command(close_phrase, board)
            self.assertTrue(res["ok"], f"Expected match for {close_phrase!r}")
            self.assertEqual(res["action"], "overnight")
            self.assertEqual(res["value"], "close")

        # Specific doc like "code review" must still route to the doc, NOT hijack into Overnight Review
        code_rev = resolve_voice_command("open code review", board)
        self.assertEqual(code_rev["action"], "select_bubble")
        self.assertEqual(code_rev["bubble_id"], "doc-code-rev")

        # Lock / unlock / next voice commands
        self.assertEqual(resolve_voice_command("lock right pane", board)["action"], "lock_pane")
        self.assertEqual(resolve_voice_command("lock right pane", board)["value"], "lock")
        self.assertEqual(resolve_voice_command("unlock pane", board)["value"], "unlock")
        self.assertEqual(resolve_voice_command("unlock and next", board)["action"], "lock_next")

        # Live HTTP POST /api/voice-command (dry_run=False) must return 200 and broadcast cleanly
        with TemporaryDirectory() as td:
            boards_dir = Path(td) / "boards"
            srv, _store, _hub, stop_ev = make_server("127.0.0.1", 0, boards_dir=boards_dir, web_dir=WEB_DIR, enable_live_context=False)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/voice-command",
                    data=json.dumps({"transcript": "show me overnight review", "board_id": "universe"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-SpareMonitor-Token": srv.auth_token},
                    method="POST",
                )
                with opener.open(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    out = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(out["ok"])
                self.assertEqual(out["action"], "overnight")
                self.assertEqual(out["value"], "open")
            finally:
                stop_ev.set()
                srv.shutdown()
                srv.server_close()


class TestChatExpiry(unittest.TestCase):
    def test_one_hour_chat_expiry_excludes_stale_chats_from_canvas_and_active_threads(self) -> None:
        import os
        import time
        from mindboard.context import CHAT_ACTIVE_TTL_SECONDS, build_overnight_briefing, build_universe_board

        self.assertEqual(CHAT_ACTIVE_TTL_SECONDS, 3600)
        now_ts = time.time()

        with TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repos" / "demo"
            repo.mkdir(parents=True)
            (repo / "README.md").write_text("# Demo\n\nActive project.\n", encoding="utf-8")

            agy_dir = root / "brain"
            claude_dir = root / "claude"
            claude_dir.mkdir(parents=True)

            # 1) Fresh chat: 15 minutes old (MUST appear as active)
            fresh_dir = agy_dir / "conv-fresh-1111" / ".system_generated" / "logs"
            fresh_dir.mkdir(parents=True)
            fresh_log = fresh_dir / "transcript.jsonl"
            fresh_log.write_text(
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"<USER_REQUEST>Work on {repo}/README.md</USER_REQUEST>"}) + "\n"
                + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Updated README.md cleanly."}) + "\n",
                encoding="utf-8",
            )
            os.utime(fresh_log, (now_ts - 900, now_ts - 900))

            # 2) Dead chat: 21 hours old (MUST NOT appear on canvas or in active threads)
            dead_dir = agy_dir / "conv-dead21h-2222" / ".system_generated" / "logs"
            dead_dir.mkdir(parents=True)
            dead_log = dead_dir / "transcript.jsonl"
            dead_log.write_text(
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"<USER_REQUEST>Old task in {repo}/README.md</USER_REQUEST>"}) + "\n"
                + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Finished yesterday."}) + "\n",
                encoding="utf-8",
            )
            os.utime(dead_log, (now_ts - 21 * 3600, now_ts - 21 * 3600))

            uni = build_universe_board(
                [str(repo)],
                agy_brain_dir=agy_dir,
                claude_projects_dir=claude_dir,
                enable_ai=False,
            )
            chat_ids = [b["id"] for b in uni["bubbles"] if b.get("category") == "chat"]
            self.assertIn("chat-conv-fresh", chat_ids)
            self.assertNotIn("chat-conv-dead2", chat_ids)

            # Even when ONLY the 21h-old chat exists, zero dead chat orbs may appear on canvas
            os.utime(fresh_log, (now_ts - 2 * 3600, now_ts - 2 * 3600))
            uni_empty = build_universe_board(
                [str(repo)],
                agy_brain_dir=agy_dir,
                claude_projects_dir=claude_dir,
                enable_ai=False,
            )
            chat_ids_empty = [b["id"] for b in uni_empty["bubbles"] if b.get("category") == "chat"]
            self.assertEqual(chat_ids_empty, [])

            # Briefing separates active (<=1h), recently expired (1h..1h+3m), and fully aged-out (>1h+3m)
            synthetic_board = {
                "bubbles": [
                    {
                        "id": "chat-fresh-1",
                        "title": "Fresh Thread",
                        "category": "chat",
                        "cluster": "proj-demo",
                        "mtime": now_ts - 600,
                        "chat_digest": {"session_id": "fresh-1", "agent": "antigravity", "is_working": False, "latest_turn": {}},
                    },
                    {
                        "id": "chat-just-expired",
                        "title": "Just Expired 61m Thread",
                        "category": "chat",
                        "cluster": "proj-demo",
                        "mtime": now_ts - 3660,
                        "chat_digest": {"session_id": "expired-61m", "agent": "antigravity", "is_working": False, "latest_turn": {}},
                    },
                    {
                        "id": "chat-old-21h",
                        "title": "Stale 21h Thread",
                        "category": "chat",
                        "cluster": "proj-demo",
                        "mtime": now_ts - 21 * 3600,
                        "chat_digest": {"session_id": "old-21h", "agent": "antigravity", "is_working": False, "latest_turn": {}},
                    },
                ],
                "clusters": [{"id": "proj-demo", "label": "demo"}],
                "workspace_roots": [str(repo)],
            }
            from unittest.mock import patch
            with patch("mindboard.context.discover_recent_chats", return_value=[]):
                brief = build_overnight_briefing([str(repo)], synthetic_board, enable_ai=False, sessions=[])
            active_ids = [t["bubble_id"] for t in brief["unfinished_threads"]]
            expired_ids = [t["bubble_id"] for t in brief["expired_threads"]]
            self.assertIn("chat-fresh-1", active_ids)
            self.assertNotIn("chat-just-expired", active_ids)
            self.assertIn("chat-just-expired", expired_ids)
            self.assertNotIn("chat-old-21h", active_ids)
            self.assertNotIn("chat-old-21h", expired_ids)
            self.assertEqual(brief["active_ttl_seconds"], 3600)


class TestNextPromptPicksEnvironmentGuard(unittest.TestCase):
    def test_bans_dev_server_chrome_and_human_todo_prompts(self) -> None:
        from mindboard.ai_engine import (
            _clean_decision_environment_noise,
            _fallback_thread_future,
            _is_banned_dev_or_human_todo_prompt,
        )

        # Must reject dev-server, Chrome, and human-check to-dos
        self.assertTrue(_is_banned_dev_or_human_todo_prompt("Restart dev server and check if Alice is faster now."))
        self.assertTrue(_is_banned_dev_or_human_todo_prompt("Stop it with Ctrl+C and re-run dev_call.sh."))
        self.assertTrue(_is_banned_dev_or_human_todo_prompt("Start the local server and run npm run dev."))
        self.assertTrue(_is_banned_dev_or_human_todo_prompt("Open Chrome and visit http://127.0.0.1:8791/app?c=alice."))
        self.assertTrue(_is_banned_dev_or_human_todo_prompt("Check if Alice is faster now."))
        self.assertTrue(_is_banned_dev_or_human_todo_prompt("Try calling Alice live right now."))
        # Must reject direct duplicate of "What You Need To Decide / Do Next"
        self.assertTrue(
            _is_banned_dev_or_human_todo_prompt(
                "Compare Alice on Claude Opus against cheaper Claude Sonnet.",
                decision="Compare Alice on Claude Opus against cheaper Claude Sonnet right now.",
            )
        )

        # Must ALLOW real post-test replies and steering prompts to send back to the AI
        self.assertFalse(_is_banned_dev_or_human_todo_prompt("Alice feels much faster now on Claude Opus. What should we improve next?"))
        self.assertFalse(_is_banned_dev_or_human_todo_prompt("I just tried the live test and something still glitched. Check the latest logs from my test and fix what blocked it."))
        self.assertFalse(_is_banned_dev_or_human_todo_prompt("Speed is good on Opus, let's switch Alice to cheaper Claude Sonnet."))

        # Decision cleaner strips Chrome / dev-server restart boilerplate cleanly
        cleaned_dev = _clean_decision_environment_noise(
            "Restart your dev server by stopping it and re-running dev_call.sh to ensure Alice is using claude-opus-5-5."
        )
        self.assertNotIn("dev server", cleaned_dev.lower())
        self.assertNotIn("dev_call.sh", cleaned_dev.lower())
        self.assertIn("claude-opus-5-5", cleaned_dev)

        cleaned_chrome = _clean_decision_environment_noise(
            "Open Chrome and test Alice's call page in Chrome now."
        )
        self.assertNotIn("chrome", cleaned_chrome.lower())
        self.assertIn("SpareMonitor", cleaned_chrome)

        # Fallback NEVER copies a dev-server decision straight into Prompt #1
        fb = _fallback_thread_future(
            "Fix Alice speed",
            "alright its good",
            "Reverted to claude-opus-5-5. Restart your dev server.",
            "Restart your dev server by stopping it and re-running dev_call.sh.",
            ["scripts/dev_call.sh"],
            [],
        )
        for p in fb["prompts"]:
            self.assertNotIn("dev server", p["prompt"].lower())
            self.assertNotIn("dev_call", p["prompt"].lower())

    def test_thread_future_filters_llm_dev_server_pick_and_topic(self) -> None:
        from unittest.mock import patch
        from mindboard.ai_engine import get_cached_thread_future

        buggy_llm_out = {
            "plain_title": "Fix Alice's call speed and model",
            "current_topic": "Restart dev server",
            "topic_trail": ["Model choice", "Cost vs speed", "Restart dev server"],
            "plain_where": "Restart your dev server to test Alice's new model",
            "is_done": False,
            "prompts": [
                {"label": "Worked, next", "prompt": "Restart dev server and check if Alice is faster now."},
                {"label": "Fix test issue", "prompt": "I just tried the live test and something still glitched, check the latest logs from my test and fix what blocked it."},
                {"label": "Tweak feel", "prompt": "It worked on the call, can we switch Alice to cheaper Claude Sonnet next?"},
            ],
        }
        exchanges = [(
            "alright its good",
            "Reverted the local qwen3:8b override in dev_call.sh — Alice is back on claude-opus-5-5.\n"
            "- Restart your dev server: Hit Ctrl+C and re-run ./scripts/dev_call.sh.\n"
            "- Prefer cheaper? Run COMPANION_CLAUDE_MODEL=claude-sonnet-5-5 ./scripts/dev_call.sh.",
        )]
        with patch("mindboard.ai_engine.detect_provider", return_value=("ollama", "qwen3:8b")), \
             patch("mindboard.ai_engine._call_llm_json", return_value=buggy_llm_out), \
             patch("mindboard.ai_engine._load_cache", return_value={}), \
             patch("mindboard.ai_engine._save_cache_entry"):
            out = get_cached_thread_future(
                "test-alice-devserver-guard",
                exchanges,
                ["scripts/dev_call.sh"],
                all_asks=["alright its good"],
                raw_title="Alice back to Claude Opus",
                decision="Try calling Alice live to see if she feels faster on claude-opus-5-5.",
                repo_name="acme-voice",
                force_sync=True,
            )

        self.assertEqual(len(out["prompts"]), 4)
        for p in out["prompts"]:
            self.assertNotIn("dev server", p["prompt"].lower())
            self.assertNotIn("restart dev", p["prompt"].lower())
            self.assertNotIn("dev_call", p["prompt"].lower())
        self.assertNotEqual(out["current_topic"].lower(), "restart dev server")
        self.assertNotIn("restart dev server", [t.lower() for t in out["topic_trail"]])
        self.assertNotIn("dev server", out["plain_where"].lower())

    def test_cross_repo_alice_bleed_blocked_in_mindboard_chat_and_prompt_examples_neutral(self) -> None:
        from unittest.mock import patch
        from mindboard.ai_engine import (
            THREAD_FUTURE_SYSTEM_PROMPT,
            TURN_BRIEF_SYSTEM_PROMPT,
            _prompt_has_ungrounded_bleed,
            get_cached_thread_future,
        )

        # System prompt examples must NEVER contain real project names like Alice (prevents 8B models from parroting!)
        self.assertNotIn("alice", THREAD_FUTURE_SYSTEM_PROMPT.lower())
        self.assertNotIn("alice", TURN_BRIEF_SYSTEM_PROMPT.lower())

        # Quoting "Alice" as a bug example in a mindboard chat must NEVER allow Alice-call prompts in Next Prompt Picks
        self.assertTrue(
            _prompt_has_ungrounded_bleed(
                "Alice feels much faster now, let's move to the next improvement.",
                "mindboard alice alice ai_engine.py",
                repo_name="mindboard",
                touched=["mindboard/ai_engine.py", "mindboard/context.py"],
            )
        )
        # Meanwhile inside the actual `it.` repo, Alice prompts remain valid!
        self.assertFalse(
            _prompt_has_ungrounded_bleed(
                "Alice feels much faster now, let's move to the next improvement.",
                "acme-voice alice dev_call.sh",
                repo_name="acme-voice",
                touched=["scripts/dev_call.sh"],
            )
        )

        bleed_llm_out = {
            "plain_title": "MindboarD prompt picks guard",
            "current_topic": "Alice call test",
            "topic_trail": ["Dev server fix", "Alice call test"],
            "plain_where": "Test Alice call live now",
            "is_done": False,
            "prompts": [
                {"label": "Worked, next", "prompt": "Alice feels much faster now, let's move to the next improvement."},
                {"label": "Fix test issue", "prompt": "I just checked MindboarD picks and something still glitched, inspect the filter logic."},
                {"label": "Tweak feel", "prompt": "Alice feels good, let's try a different model to see if it feels better."},
            ],
        }
        exchanges = [(
            "I went to the call with Alice and next prompt picks says restart dev server.",
            "MindboarD now blocks dev-server commands and human checks in Next Prompt Picks in mindboard/ai_engine.py.",
        )]
        with patch("mindboard.ai_engine.detect_provider", return_value=("ollama", "qwen3:8b")), \
             patch("mindboard.ai_engine._call_llm_json", return_value=bleed_llm_out), \
             patch("mindboard.ai_engine._load_cache", return_value={}), \
             patch("mindboard.ai_engine._save_cache_entry"):
            out = get_cached_thread_future(
                "test-mindboard-no-alice-bleed",
                exchanges,
                ["mindboard/ai_engine.py", "mindboard/context.py"],
                all_asks=[exchanges[0][0]],
                raw_title="MindboarD prompt picks guard",
                decision="Verify the updated Next Prompt Picks in MindboarD.",
                repo_name="mindboard",
                force_sync=True,
            )

        for p in out["prompts"]:
            self.assertNotIn("alice", p["prompt"].lower())
        self.assertNotIn("alice", out["current_topic"].lower())
        self.assertNotIn("alice", out["plain_where"].lower())

    def test_just_happened_always_top_header_clean_and_zero_stale_picks(self) -> None:
        from unittest.mock import patch
        from mindboard.ai_engine import get_cached_thread_future

        root = Path(__file__).resolve().parents[1]
        app_js = (root / "web" / "app.js").read_text(encoding="utf-8")
        index_html = (root / "web" / "index.html").read_text(encoding="utf-8")
        styles_css = (root / "web" / "styles.css").read_text(encoding="utf-8")

        # 1. Header meta ("Antigravity · repo · N turns") & topic trail pills must be gone from the right pane
        self.assertNotIn('id="d-topic-trail"', index_html)
        self.assertNotIn("· ${b.chat_digest.turns} turns", app_js)

        # 2. STABLE SPATIAL ORDER: JUST HAPPENED above Next Prompt Picks above Already Done (zero card-jumping)
        marker = "// STABLE SPATIAL ORDER"
        idx = app_js.index(marker)
        block = app_js[idx : idx + 1500]
        p_main = block.split("} else {")[1]
        self.assertLess(p_main.index("parts.push(justHappenedHtml)"), p_main.index("parts.push(picksHtml)"))
        self.assertLess(p_main.index("parts.push(picksHtml)"), p_main.index("parts.push(doneHtml)"))
        self.assertNotIn("decisionHtml", p_main)
        self.assertIn("function syncChatDrawerHeader(", app_js)
        self.assertIn("const sendExpPromptPick = (idx) =>", app_js)
        self.assertIn("const rollbackOptimisticSend = () =>", app_js)
        self.assertIn(".drawer-head.is-action-header", styles_css)
        self.assertIn(".rp-group.rp-picks.is-waiting", styles_css)
        self.assertIn(".rp-group.rp-picks.is-just-arrived", styles_css)
        self.assertIn("function isExpFutureFreshForBubble(", app_js)

        # 3. Advancing a chat turn MUST clear stale prompts immediately (never serve old turn's prompts!)
        fake_cache: dict[str, dict] = {}
        turn1 = [("Fix header clutter", "Removed header subtitle and topic trail from the drawer cleanly.")]
        turn2 = turn1 + [("Also lock Just Happened at top", "Locked Just Happened at top and kept Next Prompt Picks below it.")]
        llm_turn1 = {
            "plain_title": "Clean right pane header",
            "current_topic": "Header cleanup",
            "topic_trail": ["Header cleanup"],
            "plain_where": "Check the cleaner header in MindboarD",
            "is_done": False,
            "prompts": [
                {"label": "Worked, next", "prompt": "Header looks much cleaner now, let's tackle the next layout tweak."},
                {"label": "Fix test issue", "prompt": "Something still shows in the header, inspect the drawer template."},
                {"label": "Tweak feel", "prompt": "Tighten the spacing around the title in the drawer header."},
            ],
        }
        with patch("mindboard.ai_engine.detect_provider", return_value=("ollama", "qwen3:8b")), \
             patch("mindboard.ai_engine._call_llm_json", return_value=llm_turn1), \
             patch("mindboard.ai_engine._load_cache", return_value=fake_cache), \
             patch("mindboard.ai_engine._save_cache_entry", side_effect=lambda k, v: fake_cache.__setitem__(k, v)):
            out1 = get_cached_thread_future(
                "sess-freshness-check-0001",
                turn1,
                ["web/app.js"],
                all_asks=[turn1[0][0]],
                source_turns=1,
                source_mtime=1000.0,
                repo_name="mindboard",
                force_sync=True,
            )
            self.assertTrue(out1["ready"])
            self.assertEqual(len(out1["prompts"]), 4)
            self.assertEqual(out1["source_turns"], 1)

            # Now chat advances to Turn 2: non-blocking read MUST return is_stale=True, ready=False, prompts=[]!
            out2_stale = get_cached_thread_future(
                "sess-freshness-check-0001",
                turn2,
                ["web/app.js"],
                all_asks=[turn1[0][0], turn2[1][0]],
                source_turns=2,
                source_mtime=1050.0,
                repo_name="mindboard",
                trigger_async=False,
            )
            self.assertTrue(out2_stale["is_stale"])
            self.assertFalse(out2_stale["ready"])
            self.assertEqual(out2_stale["prompts"], [])
            self.assertNotEqual(out2_stale["turn_sig"], out1["turn_sig"])

    def test_chat_spotlight_prioritizes_ready_replies_and_finished_working_transitions(self) -> None:
        import time
        from mindboard.context import ChatExchange, ChatSession
        from mindboard.server import _chat_working_session_ids, _pick_chat_spotlight_update

        now_ts = time.time()
        s_fractals = ChatSession(
            session_id="fractal-1111",
            source="antigravity",
            path=Path("/tmp/fractal.jsonl"),
            mtime=now_ts - 5,
            repo_root="/tmp/mindboard",
            user_messages=["try fractal circles"],
            decisions=[],
            touched_files=[],
            exchanges=[ChatExchange(turn=1, ask="try fractal circles", outcome="", raw_reply="")],
            engine_running=True,
        )
        s_alice = ChatSession(
            session_id="alice-2222",
            source="antigravity",
            path=Path("/tmp/alice.jsonl"),
            mtime=now_ts - 2,
            repo_root="/tmp/it",
            user_messages=["compare models"],
            decisions=[],
            touched_files=[],
            exchanges=[
                ChatExchange(
                    turn=1,
                    ask="compare models",
                    outcome="Alice is ready to test on Opus vs Sonnet.",
                    raw_reply="Alice is ready to test on Claude Opus vs Claude Sonnet with full latency telemetry enabled.",
                )
            ],
            engine_running=False,
        )
        working = _chat_working_session_ids([s_fractals, s_alice], now_ts=now_ts)
        self.assertEqual(working, {"fractal-1111"})

        # 1. If a ready reply lands in the same tick as a new prompt in a working chat, the READY reply wins!
        picked = _pick_chat_spotlight_update(
            cur_turn_sigs={"alice-2222": (1, 120, now_ts - 2)},
            last_turn_sigs={},
            cur_user_counts={"fractal-1111": (2, now_ts - 1), "alice-2222": (1, now_ts - 2)},
            last_user_counts={"fractal-1111": (1, now_ts - 30), "alice-2222": (1, now_ts - 30)},
            cur_working_sids={"fractal-1111"},
            last_working_sids=set(),
        )
        self.assertIsNotNone(picked)
        self.assertEqual(picked["session_id"], "alice-2222")
        self.assertFalse(picked["is_working"])
        self.assertFalse(picked["is_user_prompt"])

        # 2. When a working chat finishes (engine_running True -> False) even without new reply_len delta,
        #    it emits a ready finished_working spotlight immediately!
        picked_finish = _pick_chat_spotlight_update(
            cur_turn_sigs={"fractal-1111": (2, 180, now_ts)},
            last_turn_sigs={"fractal-1111": (2, 180, now_ts - 2)},
            cur_user_counts={"fractal-1111": (2, now_ts)},
            last_user_counts={"fractal-1111": (2, now_ts - 2)},
            cur_working_sids=set(),
            last_working_sids={"fractal-1111"},
        )
        self.assertIsNotNone(picked_finish)
        self.assertEqual(picked_finish["session_id"], "fractal-1111")
        self.assertFalse(picked_finish["is_working"])
        self.assertTrue(picked_finish["finished_working"])

        # 3. When only a working user prompt happens, it exposes is_working=True so UI won't yank away from ready work!
        picked_prompt = _pick_chat_spotlight_update(
            cur_turn_sigs={},
            last_turn_sigs={},
            cur_user_counts={"fractal-1111": (2, now_ts)},
            last_user_counts={"fractal-1111": (1, now_ts - 20)},
            cur_working_sids={"fractal-1111"},
            last_working_sids=set(),
        )
        self.assertIsNotNone(picked_prompt)
        self.assertEqual(picked_prompt["session_id"], "fractal-1111")
        self.assertTrue(picked_prompt["is_user_prompt"])
        self.assertTrue(picked_prompt["is_working"])

    def test_zero_wait_auto_switch_ui_contract(self) -> None:
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        for marker in (
            "function isBubbleWaitingForAgent(",
            "function isChatReadyForUser(",
            "function findNextReadyChatBubble(",
            "function openChatBubbleById(",
            "function advanceAfterChatSend(",
            "function maybeAutoSwitchFromWaitingPane(",
            "function syncVirtualThreadBubbles(",
            "userPinnedWaitingByBubble",
            "activeTypedSendByBubble",
        ):
            self.assertIn(marker, js)

    def test_spiderweb_and_fractal_formation_contract(self) -> None:
        from mindboard.prefs import PreferencesStore

        with TemporaryDirectory() as tmp:
            store = PreferencesStore(Path(tmp) / ".mindboard-prefs.json")
            self.assertEqual(store.get()["layout_mode"], "spiderweb")
            self.assertEqual(store.update({"layout_mode": "fractal"})["layout_mode"], "fractal")
            self.assertEqual(store.update({"layout_mode": "organic"})["layout_mode"], "organic")
            self.assertEqual(store.update({"layout_mode": "invalid-mode"})["layout_mode"], "spiderweb")

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        for marker in ('id="topbar-layout-switch"', 'data-layout-mode="spiderweb"', 'data-layout-mode="fractal"', 'data-layout-mode="organic"'):
            self.assertIn(marker, html)
        for marker in (".web-lattice-spoke", ".web-lattice-ring", ".link-path.web-strand", ".link-path.web-hidden-shortcut", ".link-path.fractal-d1", ".link-path.fractal-cross"):
            self.assertIn(marker, css)
        for marker in (
            "function computeFormationLayout(",
            "function buildLooseStringPath(",
            "function updateWebLatticeSVG(",
            "function buildFractalBranchPath(",
            "function applyLayoutModeTransition(",
            "button[data-layout-mode]",
            "button[data-focus-pulse]",
        ):
            self.assertIn(marker, js)

    def test_real_browser_new_tab_omnibox_and_chrome_session_import_contract(self) -> None:
        from mindboard.browser_bridge import list_local_chrome_profiles

        with TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            chrome_root = fake_home / "Library/Application Support/Google/Chrome"
            (chrome_root / "Default").mkdir(parents=True)
            (chrome_root / "Default/Cookies").write_bytes(b"sqlite")
            (chrome_root / "Profile 2/Network").mkdir(parents=True)
            (chrome_root / "Profile 2/Network/Cookies").write_bytes(b"sqlite")
            (chrome_root / "Local State").write_text(
                json.dumps(
                    {
                        "profile": {
                            "info_cache": {
                                "Default": {
                                    "name": "Person 1",
                                    "gaia_name": "Troy Personal",
                                    "user_name": "dev@example.com",
                                    "active_time": 100.0,
                                },
                                "Profile 2": {
                                    "name": "Work",
                                    "user_name": "work@example.com",
                                    "active_time": 200.0,
                                },
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            profs = list_local_chrome_profiles(home=fake_home)
            self.assertEqual(len(profs), 2)
            # Sorted by most recently active within Google Chrome
            self.assertEqual(profs[0]["id"], "chrome::Profile 2")
            self.assertEqual(profs[0]["email"], "work@example.com")
            self.assertEqual(profs[1]["id"], "chrome::Default")
            self.assertEqual(profs[1]["name"], "Troy Personal")

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        swift = (WEB_DIR.parent / "macos/MindboardApp.swift").read_text(encoding="utf-8")

        for marker in (
            'id="btn-web-chrome"',
            'id="web-chrome-sheet"',
            'id="btn-web-chrome-import"',
            'id="chk-web-chrome-autosync"',
            'id="btn-web-phone"',
            'id="btn-web-shot"',
            'id="btn-web-auto"',
            'id="web-device-stage"',
            'id="web-device-shell"',
            'class="web-drag-grip"',
            'data-w-resize="n"',
            'data-w-resize="nw"',
            'data-w-resize="se"',
        ):
            self.assertIn(marker, html)
        # Separate `#preview-popout` Dev Browser & `Dev | Web | Split` switcher are merged away cleanly
        self.assertNotIn('id="preview-popout"', html)
        self.assertNotIn('data-switch-browser=', html)
        for marker in (
            "#web-url-input.omnibox-armed",
            "@keyframes omnibox-arm-pulse",
            ".web-chrome-sheet",
            ".web-chrome-btn.synced",
            ".web-chrome-btn.no-profile",
            ".web-drag-grip",
            ".web-browser-popout.phone-mode",
            ".web-agent-pill.copilot",
            ".web-agent-pill.auto",
            ".web-agent-seg-btn",
        ):
            self.assertIn(marker, css)
        for marker in (
            "function focusWebOmnibox(",
            "function setWebPhoneMode(",
            "function isLocalDevUrl(",
            "window.mindboardFocusWebOmnibox",
            "window.mindboardChromeProfilesResult",
            "window.mindboardChromeImportResult",
            "action: auto ? 'autoSyncChromeCookies' : 'importChromeCookies'",
            "localStorage.getItem('mindboard_chrome_autosync') !== '0'",
            "action: 'newTab', url: ''",
            "focusAddressBar: true",
            "e.code === 'KeyT'",
            "function clampWebBrowserIntoViewport(",
            "function restoreWebPreFullBounds(",
            "wStartedInFull",
            "const lastPromptExpanded =",
            "rp-you-asked-line is-expanded",
            "async function setThreadDismissedState(",
            "data-dismiss-bid=",
            "data-restore-bid=",
            "/api/threads/dismiss",
        ):
            self.assertIn(marker, js)
        for marker in (
            "final class ChromeSessionImporter",
            "case \"importChromeCookies\":",
            "case \"autoSyncChromeCookies\":",
            "top_frame_site_key = ''",
            "func reloadExternalTabs(",
            "private func newTabHTML(",
            "t.webView.isHidden = !isTarget",
            "runJavaScriptAlertPanelWithMessage",
            "if !agentScriptSource.isEmpty && isLocalURL(webView.url)",
            "case \"listChromeProfiles\":",
            "case \"focusOmnibox\":",
            "CCKeyDerivationPBKDF",
            "CC_SHA256",
            "targetStore.httpCookieStore",
            "WKWebsiteDataStore(forIdentifier:",
        ):
            self.assertIn(marker, swift)

    def test_dismiss_and_restore_active_threads_persistence_and_resurface(self) -> None:
        from mindboard.prefs import PreferencesStore
        from mindboard.server import (
            filter_board_dismissed_threads,
            filter_briefing_dismissed_threads,
            is_thread_dismissed,
        )

        with TemporaryDirectory() as tmp:
            pstore = PreferencesStore(Path(tmp) / ".mindboard-prefs.json")
            dt = pstore.set_thread_dismissed(["chat-abc123", "sess-abc123"], True, mtime=1000.0)
            self.assertIn("chat-abc123", dt)
            self.assertIn("sess-abc123", dt)
            # Dismissed at stamp >= 1000 -> hidden within the 15s grace window
            self.assertTrue(is_thread_dismissed(dt, bubble_id="chat-abc123", session_id="sess-abc123", mtime=1000.0))
            self.assertTrue(is_thread_dismissed(dt, bubble_id="chat-abc123", session_id="sess-abc123", mtime=dt["chat-abc123"] + 10.0))
            # Brand-new message later (>15s grace window) -> automatically resurfaces!
            self.assertFalse(is_thread_dismissed(dt, bubble_id="chat-abc123", session_id="sess-abc123", mtime=dt["chat-abc123"] + 20.0))

            board = {
                "id": "universe",
                "bubbles": [
                    {"id": "proj-1", "category": "repo"},
                    {"id": "chat-abc123", "category": "chat", "mtime": 1000.0, "chat_digest": {"session_id": "sess-abc123"}},
                    {"id": "chat-keep", "category": "chat", "mtime": 1000.0, "chat_digest": {"session_id": "sess-keep"}},
                ],
                "links": [
                    {"source": "proj-1", "target": "chat-abc123"},
                    {"source": "proj-1", "target": "chat-keep"},
                ],
            }
            filtered_board = filter_board_dismissed_threads(board, dt)
            self.assertEqual([b["id"] for b in filtered_board["bubbles"]], ["proj-1", "chat-keep"])
            self.assertEqual(len(filtered_board["links"]), 1)

            brief = {
                "unfinished_threads": [
                    {"bubble_id": "chat-abc123", "session_id": "sess-abc123", "mtime": 1000.0, "title": "Quick question"},
                    {"bubble_id": "chat-keep", "session_id": "sess-keep", "mtime": 1000.0, "title": "Main build"},
                ],
                "expired_threads": [],
                "open_decisions": [
                    {"bubble_id": "chat-abc123", "text": "Old ask"},
                    {"bubble_id": "chat-keep", "text": "Ship it"},
                ],
            }
            filtered_brief = filter_briefing_dismissed_threads(brief, dt)
            self.assertEqual([t["bubble_id"] for t in filtered_brief["unfinished_threads"]], ["chat-keep"])
            self.assertEqual([t["bubble_id"] for t in filtered_brief["cleared_threads"]], ["chat-abc123"])
            self.assertEqual([d["bubble_id"] for d in filtered_brief["open_decisions"]], ["chat-keep"])

            # Restoring removes keys cleanly from disk
            dt2 = pstore.set_thread_dismissed(["chat-abc123", "sess-abc123"], False)
            self.assertNotIn("chat-abc123", dt2)
            self.assertNotIn("sess-abc123", dt2)
            self.assertFalse(is_thread_dismissed(pstore.get()["dismissed_threads"], bubble_id="chat-abc123", mtime=1000.0))

    def test_thread_temperature_scale_and_stable_rail_order_contract(self) -> None:
        from mindboard.context import compute_thread_temperature

        # 1–2 msg quick/one-shot chats use exact base cadence (default 2·3·8): Warm <3m, Cooling 3–8m, Cold 8m+
        self.assertEqual(compute_thread_temperature(1, 179), "warm")
        self.assertEqual(compute_thread_temperature(1, 180), "cooling")
        self.assertEqual(compute_thread_temperature(1, 479), "cooling")
        self.assertEqual(compute_thread_temperature(1, 480), "cold")
        self.assertEqual(compute_thread_temperature(2, 120), "warm")
        self.assertEqual(compute_thread_temperature(2, 480), "cold")

        # 3–4 msg developing threads hold warmth longer (3 msgs -> 2×, 4 msgs -> 3×)
        self.assertEqual(compute_thread_temperature(3, 359), "warm")
        self.assertEqual(compute_thread_temperature(3, 360), "cooling")
        self.assertEqual(compute_thread_temperature(3, 959), "cooling")
        self.assertEqual(compute_thread_temperature(3, 960), "cold")
        self.assertEqual(compute_thread_temperature(4, 539), "warm")
        self.assertEqual(compute_thread_temperature(4, 540), "cooling")
        self.assertEqual(compute_thread_temperature(4, 1439), "cooling")
        self.assertEqual(compute_thread_temperature(4, 1440), "cold")

        # 5+ msg long threads carry thermal mass: hold Hot & Warm proportionally longer and NEVER go Cold while active
        self.assertEqual(compute_thread_temperature(5, 239), "hot")
        self.assertEqual(compute_thread_temperature(5, 240), "warm")
        self.assertEqual(compute_thread_temperature(5, 480), "warm")
        self.assertEqual(compute_thread_temperature(5, 719), "warm")
        self.assertEqual(compute_thread_temperature(5, 720), "cooling")
        self.assertEqual(compute_thread_temperature(5, 3500), "cooling")
        self.assertEqual(compute_thread_temperature(10, 539), "hot")
        self.assertEqual(compute_thread_temperature(10, 540), "warm")
        self.assertEqual(compute_thread_temperature(14, 599), "hot")
        self.assertEqual(compute_thread_temperature(14, 600), "warm")
        self.assertEqual(compute_thread_temperature(14, 1439), "warm")
        self.assertEqual(compute_thread_temperature(14, 1440), "cooling")
        self.assertEqual(compute_thread_temperature(14, 3599), "cooling")

        # Working and expired overrides
        self.assertEqual(compute_thread_temperature(3, 600, is_working=True), "hot")
        self.assertEqual(compute_thread_temperature(2, 600, is_working=True), "warm")
        self.assertEqual(compute_thread_temperature(12, 60, expired=True), "cold")

        # Custom adjustable cooling sequence (e.g. Fast Fibonacci 1·2·5 & Relaxed 3·5·13)
        fast = {"hot_max_min": 1, "cooling_min": 2, "cold_min": 5}
        self.assertEqual(compute_thread_temperature(1, 119, cadence=fast), "warm")
        self.assertEqual(compute_thread_temperature(1, 120, cadence=fast), "cooling")
        self.assertEqual(compute_thread_temperature(1, 300, cadence=fast), "cold")
        self.assertEqual(compute_thread_temperature(6, 149, cadence=fast), "hot")
        self.assertEqual(compute_thread_temperature(6, 150, cadence=fast), "warm")
        self.assertEqual(compute_thread_temperature(6, 524, cadence=fast), "warm")
        self.assertEqual(compute_thread_temperature(6, 525, cadence=fast), "cooling")
        self.assertEqual(compute_thread_temperature(6, 3500, cadence=fast), "cooling")

        # Verify JS computeThreadTemperatureInfo stays 100% mathematically identical to Python compute_thread_temperature
        import subprocess

        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        fn_start = js.index("function computeThreadTemperatureInfo(")
        fn_end = js.index("\n  function renderThreadTempBadge(", fn_start)
        fn_src = js[fn_start:fn_end]
        parity_cases = [
            (1, 179, False, False, None),
            (1, 180, False, False, None),
            (1, 480, False, False, None),
            (3, 359, False, False, None),
            (3, 959, False, False, None),
            (3, 960, False, False, None),
            (4, 539, False, False, None),
            (4, 1440, False, False, None),
            (5, 239, False, False, None),
            (5, 480, False, False, None),
            (5, 720, False, False, None),
            (5, 3500, False, False, None),
            (14, 599, False, False, None),
            (14, 1439, False, False, None),
            (14, 1440, False, False, None),
            (14, 3599, False, False, None),
            (12, 60, False, True, None),
            (3, 600, True, False, None),
            (2, 600, True, False, None),
            (6, 149, False, False, fast),
            (6, 525, False, False, fast),
            (6, 3500, False, False, fast),
        ]
        node_script = (
            "const DEFAULT_TEMP_CADENCE = { hot_max_min: 2, cooling_min: 3, cold_min: 8 };\n"
            "function _cleanTempCadence(c) { return Object.assign({}, DEFAULT_TEMP_CADENCE, c || {}); }\n"
            "let tempCadencePref = DEFAULT_TEMP_CADENCE;\n"
            "function resolveThreadTurnStatus(t, opts) {\n"
            "  if (opts && opts.isExpired) return { kind: 'expired' };\n"
            "  return { kind: t._working ? 'waiting' : 'ready' };\n"
            "}\n"
            + fn_src
            + "\nconst cases = "
            + json.dumps(parity_cases)
            + ";\n"
            "const out = cases.map(([turns, age, working, expired, cad]) => {\n"
            "  tempCadencePref = cad || DEFAULT_TEMP_CADENCE;\n"
            "  return computeThreadTemperatureInfo({ turns, age_seconds: age, _working: working, expired }, { isExpired: expired }).key;\n"
            "});\n"
            "console.log(JSON.stringify(out));\n"
        )
        proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True)
        js_results = json.loads(proc.stdout)
        py_results = [
            compute_thread_temperature(turns, age, is_working=working, expired=expired, cadence=cad)
            for turns, age, working, expired, cad in parity_cases
        ]
        self.assertEqual(js_results, py_results)

        from mindboard.prefs import PreferencesStore
        with TemporaryDirectory() as td:
            ps = PreferencesStore(Path(td) / ".mindboard-prefs.json")
            self.assertEqual(ps.get()["temp_cadence"], {"hot_max_min": 2, "cooling_min": 3, "cold_min": 8})
            # Out-of-order inputs normalize monotonically (cooling >= hot_max, cold > cooling)
            ps.update({"temp_cadence": {"hot_max_min": 5, "cooling_min": 2, "cold_min": 4}})
            self.assertEqual(ps.get()["temp_cadence"], {"hot_max_min": 5, "cooling_min": 5, "cold_min": 6})
            ps.update({"temp_cadence": {"hot_max_min": 3, "cooling_min": 5, "cold_min": 13}})
            self.assertEqual(ps.get()["temp_cadence"], {"hot_max_min": 3, "cooling_min": 5, "cold_min": 13})

        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        for marker in (
            "const briefFolderOrder = [];",
            "const briefThreadOrder = [];",
            "function computeThreadTemperatureInfo(",
            "function renderThreadTempBadge(",
            "function stableSortThreads(",
            "function findColdestReadyActiveThread(",
        ):
            self.assertIn(marker, js)
        for marker in (
            ".rail-temp-badge.temp-hot",
            ".rail-temp-badge.temp-warm",
            ".rail-temp-badge.temp-cooling",
            ".rail-temp-badge.temp-cold",
            "--rail-temp-hot-pulse",
            "--rail-temp-warm-pulse",
            "--rail-temp-cooling-pulse",
            "--rail-temp-cold-pulse",
            ".rail-thread-row.is-temp-cooling::before",
            "backdrop-filter: blur(var(--rail-cooling-blur",
            "@keyframes railActiveTempWave",
            ".rail-thread-row.is-temp-cooling.is-active::after",
        ):
            self.assertIn(marker, css)
        for marker in (
            "--rail-cooling-blur",
            "--rail-temp-${tk}-pulse",
            "--rail-temp-${tk}-pulse-outer",
            "--rail-temp-${tk}-pulse-deep",
        ):
            self.assertIn(marker, js)
        # Active card heartbeat uses temperature-matched pulse tokens, never hardcoded crimson
        active_after_start = css.index(".rail-thread-row.is-active::after {")
        active_after_end = css.index("}", active_after_start)
        active_after_block = css[active_after_start:active_after_end]
        self.assertIn("var(--rail-pulse-core)", active_after_block)
        self.assertIn("var(--rail-pulse-outer)", active_after_block)
        self.assertNotIn("--presence-fill", active_after_block)
        self.assertNotIn("--presence-title-bg", active_after_block)

    def test_active_threads_turn_state_search_and_filter_contract(self) -> None:
        import time
        from unittest.mock import patch
        from mindboard.context import build_overnight_briefing
        from mindboard.dispatch import DispatchJob, _record_job, get_running_dispatch_session_ids

        # Dispatch running-session helper surfaces active Claude/headless jobs
        job = DispatchJob(
            job_id="test-job-turn-state",
            agent="claude",
            session_id="sess-running-xyz",
            chat_title="Running Claude Thread",
            status="running",
            mode="cli_resume",
            started_at=time.time(),
        )
        _record_job(job)
        self.assertIn("sess-running-xyz", get_running_dispatch_session_ids())
        job.status = "done"
        self.assertNotIn("sess-running-xyz", get_running_dispatch_session_ids())

        now = time.time()
        fake_ub = {
            "workspace_root": "/tmp/demo",
            "live_previews": [],
            "clusters": [{"id": "proj-mindboard", "label": "MINDBOARD"}],
            "bubbles": [
                {
                    "id": "chat-wait",
                    "title": "Agent still running",
                    "full_title": "Agent still running",
                    "category": "chat",
                    "cluster": "proj-mindboard",
                    "mtime": now - 15,
                    "chat_digest": {
                        "session_id": "sess-wait",
                        "agent": "antigravity",
                        "is_working": True,
                        "latest_ask": "Fix search filter",
                        "visuals": [],
                        "latest_turn": {"what_happened": "Working on it", "decision": ""},
                    },
                },
                {
                    "id": "chat-ready",
                    "title": "Ready for response",
                    "full_title": "Ready for response",
                    "category": "chat",
                    "cluster": "proj-mindboard",
                    "mtime": now - 45,
                    "chat_digest": {
                        "session_id": "sess-ready",
                        "agent": "claude",
                        "is_working": False,
                        "latest_ask": "Review PR",
                        "visuals": [],
                        "latest_turn": {"what_happened": "PR reviewed.", "decision": "Approve or request changes?"},
                    },
                },
            ],
        }
        with patch("mindboard.context.discover_recent_chats", return_value=[]):
            brief = build_overnight_briefing([], universe_board=fake_ub, enable_ai=False, sessions=[])

        self.assertEqual(brief["ready_thread_count"], 1)
        self.assertEqual(brief["waiting_thread_count"], 1)
        by_id = {t["bubble_id"]: t for t in brief["unfinished_threads"]}
        self.assertEqual(by_id["chat-wait"]["turn_state"], "waiting_agent")
        self.assertEqual(by_id["chat-ready"]["turn_state"], "ready_for_user")
        self.assertEqual(by_id["chat-wait"]["latest_ask"], "Fix search filter")

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        for marker in (
            'id="brief-status-filter"',
            'data-brief-filter="you"',
            'data-brief-filter="waiting"',
        ):
            self.assertIn(marker, html)
        for marker in (
            "function resolveThreadTurnStatus(",
            "function renderThreadTurnPill(",
            "data-turn-state=",
        ):
            self.assertIn(marker, js)
        for marker in (
            ".rail-turn-pill.is-ready",
            ".rail-turn-pill.is-waiting",
            ".rail-wait-bar",
            ".brief-status-filter",
        ):
            self.assertIn(marker, css)

    def test_client_reply_detection_clears_prompt_packs_across_antigravity_and_claude(self) -> None:
        import os
        import sqlite3
        import tempfile
        import time
        import time
        from datetime import datetime, timezone
        from mindboard.context import (
            _is_session_working,
            _parse_antigravity_transcript,
            _parse_claude_transcript,
            _session_digest_payload,
            discover_recent_chats,
        )
        from mindboard.server import _pick_chat_spotlight_update

        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            brain = td_path / "brain"
            claude_root = td_path / "claude"
            db_path = td_path / "conversation_summaries.db"

            # 1. Antigravity chat whose transcript is 25 minutes old (>900s) with a completed turn,
            #    then the user replies inside the Antigravity client BEFORE transcript.jsonl flushes!
            conv_active = "conv-client-reply-001"
            logs_active = brain / conv_active / ".system_generated" / "logs"
            logs_active.mkdir(parents=True)
            t_active = logs_active / "transcript.jsonl"
            t_active.write_text(
                "\n".join(
                    [
                        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\nBuild dark glass cards\n</USER_REQUEST>"}),
                        json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done — built dark glass cards across the drawer and verified contrast on desktop and mobile."}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(t_active, (now - 1500, now - 1500))

            # Zombie RUNNING row from 2 hours ago should NOT falsely stay working
            conv_zombie = "conv-zombie-002"
            logs_zombie = brain / conv_zombie / ".system_generated" / "logs"
            logs_zombie.mkdir(parents=True)
            t_zombie = logs_zombie / "transcript.jsonl"
            t_zombie.write_text(
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Old task"}) + "\n"
                + json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Finished old task cleanly with full test verification."}) + "\n",
                encoding="utf-8",
            )
            os.utime(t_zombie, (now - 7200, now - 7200))

            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id text PRIMARY KEY,
                    status text NOT NULL DEFAULT '',
                    not_fully_idle numeric NOT NULL DEFAULT 0,
                    step_count integer NOT NULL DEFAULT 0,
                    last_user_input_step_index integer NOT NULL DEFAULT -1,
                    last_user_input_time datetime NOT NULL,
                    last_modified_time datetime NOT NULL
                )
                """
            )
            now_iso_utc = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f+00:00")
            old_iso_utc = datetime.fromtimestamp(now - 7200, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f+00:00")
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
                (conv_active, "CASCADE_RUN_STATUS_RUNNING", 1, 3, 2, now_iso_utc, now_iso_utc),
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
                (conv_zombie, "CASCADE_RUN_STATUS_RUNNING", 1, 2, 0, old_iso_utc, old_iso_utc),
            )
            conn.commit()
            conn.close()

            sessions = discover_recent_chats(
                agy_brain_dir=brain,
                claude_projects_dir=claude_root,
                agy_db_path=db_path,
                limit=8,
            )
            by_sid = {s.session_id: s for s in sessions}
            self.assertIn(conv_active, by_sid)
            s_act = by_sid[conv_active]
            self.assertTrue(s_act.engine_running)
            self.assertTrue(s_act.client_reply_pending)
            self.assertTrue(_is_session_working(s_act, now_ts=now))
            digest, _ = _session_digest_payload(s_act, enable_ai=True, trigger_ai_async=False)
            self.assertTrue(digest["is_working"])
            self.assertTrue(digest["client_reply_pending"])
            self.assertTrue(digest["exp_future"]["agent_responding"])
            self.assertEqual(digest["exp_future"]["prompts"], [])
            self.assertFalse(digest["exp_future"]["ready"])

            s_zmb = by_sid[conv_zombie]
            self.assertFalse(s_zmb.engine_running)
            self.assertFalse(_is_session_working(s_zmb, now_ts=now))

            # 2. Antigravity mid-turn continuation: MODEL/GENERIC or tool_calls clears premature raw_reply,
            #    and attachment-only USER_INPUT still marks the turn unanswered!
            t_mid = logs_active / "mid_transcript.jsonl"
            t_mid.write_text(
                "\n".join(
                    [
                        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Fix layout"}),
                        json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Let me inspect the stylesheet right now."}),
                        json.dumps({"step_index": 2, "source": "MODEL", "type": "GENERIC", "content": "Read file web/styles.css"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            s_mid = _parse_antigravity_transcript(t_mid)
            self.assertIsNotNone(s_mid)
            self.assertTrue(_is_session_working(s_mid, now_ts=now))
            self.assertEqual(s_mid.exchanges[-1].raw_reply, "")

            # 3. Claude Code client reply + mid-turn tool_use / tool_result clears premature reply
            c_proj = claude_root / "-tmp-demo"
            c_proj.mkdir(parents=True)
            c_file = c_proj / "claude-client-reply.jsonl"
            c_file.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "user", "message": {"role": "user", "content": "Check server tests"}}),
                        json.dumps({"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "All server tests pass and coverage looks healthy."}]}}),
                        json.dumps({"type": "user", "message": {"role": "user", "content": "Now update the watcher"}}),
                        json.dumps({"type": "assistant", "message": {"role": "assistant", "stop_reason": None, "content": [{"type": "text", "text": "Sure, updating watcher now."}]}}),
                        json.dumps({"type": "assistant", "message": {"role": "assistant", "stop_reason": "tool_use", "content": [{"type": "tool_use", "name": "Edit", "input": {}}]}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            s_claude = _parse_claude_transcript(c_file)
            self.assertIsNotNone(s_claude)
            self.assertEqual(len(s_claude.user_messages), 2)
            self.assertTrue(_is_session_working(s_claude, now_ts=now))
            self.assertEqual(s_claude.exchanges[-1].raw_reply, "")

        # 4. Server spotlight immediately emits working event when idle -> working (even before turn count increments)
        picked = _pick_chat_spotlight_update(
            cur_turn_sigs={"s1": (2, 180, now)},
            last_turn_sigs={"s1": (2, 180, now - 30)},
            cur_user_counts={"s1": (2, now)},
            last_user_counts={"s1": (2, now - 30)},
            cur_working_sids={"s1"},
            last_working_sids=set(),
        )
        self.assertIsNotNone(picked)
        self.assertEqual(picked["session_id"], "s1")
        self.assertTrue(picked["is_working"])
        self.assertTrue(picked["is_user_prompt"])

        # 5. Frontend contract markers for immediate prompt-pack clearing on external client reply
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        for marker in (
            "function markChatBubbleWorkingLive(",
            "markChatBubbleWorkingLive(bid,",
            "function syncChatStateOnWindowReturn(",
            "client_reply_pending",
        ):
            self.assertIn(marker, js)

    def test_chat_visuals_priority_and_repo_media_discovery(self) -> None:
        import os
        import tempfile
        import time
        import time
        from mindboard.context import _parse_antigravity_transcript, discover_chat_visuals

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_repo = root / "repos" / "demo-visuals"
            (fake_repo / "data").mkdir(parents=True)
            conv_dir = root / "brain" / "vis-conv-001"
            logs_dir = conv_dir / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)

            # 1. Deliverable photo in conv_dir + newly generated repo photo + old untouched reference photo + backup/tmp noise
            brain_img = conv_dir / "before-after.jpg"
            brain_img.write_bytes(b"\xff\xd8\xff" + b"a" * 16_000)

            new_repo_img = fake_repo / "data" / "hero-updated.jpg"
            new_repo_img.write_bytes(b"\xff\xd8\xff" + b"b" * 16_000)

            old_ref_img = fake_repo / "data" / "old-sheet.png"
            old_ref_img.write_bytes(b"\x89PNG" + b"c" * 16_000)
            old_ts = time.time() - 7200
            os.utime(old_ref_img, (old_ts, old_ts))

            backup_img = fake_repo / "data" / "backup-old-hero.jpg"
            backup_img.write_bytes(b"\xff\xd8\xff" + b"d" * 16_000)

            embed_img = fake_repo / "data" / "explicit-embed.svg"
            embed_img.write_text("<svg xmlns='http://www.w3.org/2000/svg'>" + ("<rect/>" * 200) + "</svg>", encoding="utf-8")
            os.utime(embed_img, (old_ts, old_ts))

            transcript = logs_dir / "transcript.jsonl"
            transcript.write_text(
                "\n".join(
                    [
                        json.dumps({
                            "step_index": 1,
                            "source": "USER",
                            "type": "USER_INPUT",
                            "content": f"<USER_REQUEST>Update the hero photo in {fake_repo}</USER_REQUEST>",
                        }),
                        json.dumps({
                            "step_index": 2,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "content": (
                                f"Updated {new_repo_img} (reference {old_ref_img}, backup {backup_img}) "
                                f"and saved comparison to {brain_img}.\n\n![Diagram](data/explicit-embed.svg)"
                            ),
                        }),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            sess = _parse_antigravity_transcript(transcript)
            self.assertIsNotNone(sess)
            sess.repo_root = str(fake_repo)
            # Add relative repo paths directly so test works under /tmp and /var/folders (scratch paths are intentionally filtered)
            sess.touched_files.extend([
                "data/hero-updated.jpg",
                "data/old-sheet.png",
                "data/backup-old-hero.jpg",
            ])
            visuals = discover_chat_visuals(sess, max_items=8)
            names = [v["name"] for v in visuals]
            self.assertIn("before-after.jpg", names)
            self.assertIn("hero-updated.jpg", names)
            self.assertIn("explicit-embed.svg", names)
            self.assertNotIn("old-sheet.png", names)
            self.assertNotIn("backup-old-hero.jpg", names)

        # 2. Frontend contract: visual-priority-stage MUST be pushed BEFORE justHappenedHtml in renderChatLens!
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        lens_start = js.index("function renderChatLens(b, bodyEl)")
        lens_end = js.index("function renderRepoLens(b, bodyEl)")
        lens_src = js[lens_start:lens_end]
        vis_pos = lens_src.index('<div class="visual-priority-stage')
        jh_push_pos = lens_src.index("parts.push(justHappenedHtml);")
        self.assertLess(vis_pos, jh_push_pos, "Visual stage must render ABOVE JUST HAPPENED in renderChatLens")

    def test_active_threads_diagonal_proportional_scale_contract(self):
        """Diagonal corner pull on Active Threads must scale content + unlock width > 560 and persist cleanly."""
        from mindboard.prefs import PreferencesStore
        with TemporaryDirectory() as tmp:
            prefs_store = PreferencesStore(Path(tmp) / ".mindboard-prefs.json")
            # Default brief_rail includes width, height, and scale=1.0
            base = prefs_store.get()["brief_rail"]
            self.assertEqual(base["width"], 368)
            self.assertEqual(base["height"], 0)
            self.assertAlmostEqual(base["scale"], 1.0, places=3)

            # Diagonal resize saves wider widths (>560 up to 920), explicit height, and scale (0.75..1.90)
            res = prefs_store.update({"brief_rail": {"width": 780, "height": 720, "scale": 1.48}})["brief_rail"]
            self.assertEqual(res["width"], 780)
            self.assertEqual(res["height"], 720)
            self.assertAlmostEqual(res["scale"], 1.48, places=3)

            # Bounds clamp high/low safely
            hi = prefs_store.update({"brief_rail": {"width": 2000, "scale": 4.2}})["brief_rail"]
            self.assertEqual(hi["width"], 920)
            self.assertAlmostEqual(hi["scale"], 1.9, places=3)
            lo = prefs_store.update({"brief_rail": {"width": 80, "height": 0, "scale": 0.2}})["brief_rail"]
            self.assertEqual(lo["width"], 210)
            self.assertEqual(lo["height"], 0)
            self.assertAlmostEqual(lo["scale"], 0.65, places=3)

        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("--rs: var(--rail-scale, 1);", css)
        self.assertIn("max-width: min(920px, 68vw);", css)
        self.assertIn("calc(13.5px * var(--rs))", css)
        self.assertIn("calc(16px * var(--rs))", css)
        self.assertIn("resizeScale: true", js)
        self.assertIn("briefRail.style.setProperty('--rail-scale'", js)
        self.assertIn("mindboard_brief_scale", js)

    def test_docs_engine_skip_dirs_and_dir_gate_cache(self):
        """scan_startup_docs skips corpus/runs trees and caches via directory-mtime gate while invalidating on edits."""
        import time
        from mindboard.docs_engine import SKIP_DIRS, scan_startup_docs

        self.assertIn("corpus", SKIP_DIRS)
        self.assertIn("runs", SKIP_DIRS)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("# Core Thesis\n\nPrimary vision doc.\n", encoding="utf-8")
            (root / "corpus").mkdir()
            (root / "corpus" / "noise.md").write_text("# Noise\n\nShould be skipped.\n", encoding="utf-8")
            (root / "runs").mkdir()
            (root / "runs" / "trace.md").write_text("# Run Trace\n\nShould be skipped.\n", encoding="utf-8")

            first = scan_startup_docs(root, max_docs=10)
            rels = [d.rel_path for d in first]
            self.assertEqual(rels, ["README.md"])

            # Warm hit returns same cached doc without losing slice semantics
            warm = scan_startup_docs(root, max_docs=1)
            self.assertEqual([d.rel_path for d in warm], ["README.md"])

            # Adding a new doc updates root dir mtime and immediately invalidates the dir-gate cache
            time.sleep(0.02)
            (root / "PLAN.md").write_text("# Execution Plan\n\nNext milestone.\n", encoding="utf-8")
            refreshed = scan_startup_docs(root, max_docs=10)
            self.assertEqual(sorted(d.rel_path for d in refreshed), ["PLAN.md", "README.md"])

    def test_antigravity_incremental_jsonl_append_cursor(self):
        """_parse_antigravity_transcript seeks directly to last byte offset on append and resets on truncation."""
        import time
        from mindboard.context import _parse_antigravity_transcript

        with TemporaryDirectory() as tmp:
            conv = Path(tmp) / "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            logs = conv / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            tpath = logs / "transcript.jsonl"

            line1 = json.dumps({
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "First prompt about MindboarD speed",
            }) + "\n"
            line2 = json.dumps({
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "First reply with concrete benchmark metrics and zero-lag results.",
            }) + "\n"
            tpath.write_text(line1 + line2, encoding="utf-8")

            s1 = _parse_antigravity_transcript(tpath)
            self.assertIsNotNone(s1)
            self.assertEqual(len(s1.exchanges), 1)
            self.assertIn("First prompt", s1.exchanges[0].ask)

            # Append a second turn -> incremental cursor reads only new bytes
            time.sleep(0.02)
            line3 = json.dumps({
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "Second prompt checking incremental cursor",
            }) + "\n"
            line4 = json.dumps({
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "Second reply verified via incremental append cursor without full re-parse.",
            }) + "\n"
            with tpath.open("a", encoding="utf-8") as fh:
                fh.write(line3 + line4)

            s2 = _parse_antigravity_transcript(tpath)
            self.assertIsNotNone(s2)
            self.assertEqual(len(s2.exchanges), 2)
            self.assertIn("Second prompt", s2.exchanges[1].ask)
            self.assertIn("Second reply", s2.exchanges[1].raw_reply)

            # Truncation / rewrite resets cursor cleanly
            time.sleep(0.02)
            tpath.write_text(line1 + line2, encoding="utf-8")
            s3 = _parse_antigravity_transcript(tpath)
            self.assertIsNotNone(s3)
            self.assertEqual(len(s3.exchanges), 1)

    def test_server_zero_rtt_bootstrap_gzip_etag_and_fonts(self):
        """HTTP server serves Zero-RTT inline bootstrap HTML, gzip+ETag/304 static assets, immutable WOFF2 fonts, and delta board_patch."""
        import gzip
        import http.client
        import re
        from mindboard.server import EventHub, _broadcast_board_or_patch, make_server

        # 1. Verify _broadcast_board_or_patch emits lightweight delta vs full board
        hub = EventHub()
        q = hub.subscribe()
        base_bubbles = [{"id": f"b{i}", "title": f"Node {i}", "status": "live"} for i in range(10)]
        prev_b = {"id": "universe", "bubbles": base_bubbles, "links": [{"source": "b0", "target": "b1"}]}
        next_b = {
            "id": "universe",
            "bubbles": [dict(b, title="Updated Node 0") if b["id"] == "b0" else dict(b) for b in base_bubbles],
            "links": [{"source": "b0", "target": "b1"}],
        }
        _broadcast_board_or_patch(hub, prev_b, next_b)
        msg = q.get_nowait()
        self.assertTrue(msg.startswith("event: board_patch\n"))
        self.assertIn("Updated Node 0", msg)
        self.assertNotIn("Node 5", msg)

        # 2. Verify live HTTP handler features on ephemeral port
        with TemporaryDirectory() as tmp:
            boards_dir = Path(tmp) / "boards"
            boards_dir.mkdir()
            sample = {
                "id": "demo",
                "title": "Demo Board",
                "bubbles": [{"id": "n1", "title": "Start", "category": "thesis"}],
                "links": [],
            }
            (boards_dir / "demo.json").write_text(json.dumps(sample), encoding="utf-8")
            server, _store, _hub, stop_ev = make_server(
                "127.0.0.1",
                0,
                boards_dir=boards_dir,
                web_dir=WEB_DIR,
                enable_live_context=False,
            )
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                # Zero-RTT bootstrap HTML + gzip
                conn.request("GET", "/", headers={"Accept-Encoding": "gzip"})
                resp = conn.getresponse()
                raw = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Content-Encoding"), "gzip")
                html = gzip.decompress(raw).decode("utf-8")
                self.assertIn('id="mb-bootstrap"', html)
                m = re.search(r'<script id="mb-bootstrap" type="application/json">(.*?)</script>', html, re.S)
                self.assertIsNotNone(m)
                boot_data = json.loads(m.group(1).replace("<\\/", "</"))
                self.assertEqual(boot_data["initial_board"]["id"], "demo")

                # app.js gzip + ETag + 304 Not Modified
                conn.request("GET", "/app.js", headers={"Accept-Encoding": "gzip"})
                r_js = conn.getresponse()
                js_gz = r_js.read()
                self.assertEqual(r_js.status, 200)
                self.assertEqual(r_js.getheader("Content-Encoding"), "gzip")
                etag = r_js.getheader("ETag")
                self.assertTrue(etag)
                self.assertGreater(len(gzip.decompress(js_gz)), 100000)

                conn.request("GET", "/app.js", headers={"If-None-Match": etag})
                r_304 = conn.getresponse()
                r_304.read()
                self.assertEqual(r_304.status, 304)

                # Local self-hosted font WOFF2 with immutable caching
                conn.request("GET", "/fonts/inter-latin-400.woff2")
                r_f = conn.getresponse()
                f_bytes = r_f.read()
                self.assertEqual(r_f.status, 200)
                self.assertEqual(r_f.getheader("Content-Type"), "font/woff2")
                self.assertIn("immutable", r_f.getheader("Cache-Control") or "")
                self.assertGreater(len(f_bytes), 5000)
                conn.close()
            finally:
                stop_ev.set()
                server.shutdown()
                server.server_close()

    def test_zero_lag_frontend_contracts(self):
        """Zero-lag architecture contracts: local fonts, Canvas 2D edge layer, SoA physics, CSS.highlights, compositor heartbeat."""
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        srv = (WEB_DIR.parent / "mindboard" / "server.py").read_text(encoding="utf-8")

        self.assertNotIn("fonts.googleapis.com", html)
        self.assertIn('id="links-canvas"', html)
        self.assertIn("@keyframes cardiacBodySwell", css)
        self.assertIn("::highlight(mb-doc-search)", css)
        self.assertIn("function renderLinksCanvas()", js)
        self.assertIn("new Float64Array(", js)
        self.assertIn("CSS.highlights.set('mb-doc-search'", js)
        self.assertNotIn("filter_dismissed_universe_board", srv)

    def test_human_handoff_and_multi_choice_prompt_picks(self):
        """#91 human-only handoff detection ('Done — I bought it') + closing 'and/or' multi-choice extraction without fake A/B."""
        from mindboard import ai_engine

        buy_reply = (
            "`sparemonitor.com` is open in the browser on Namecheap and confirmed **available**:\n"
            "- **Price:** $11.38/yr\n"
            "- **Ready to buy:** Click **Add to cart** in the browser pane to check out whenever you're ready "
            "(and don't forget to snag `@sparemonitor` on X too!)."
        )
        handoff = ai_engine._detect_human_handoff_turn(buy_reply)
        self.assertIsNotNone(handoff)
        self.assertEqual(handoff["kind"], "purchase")
        self.assertEqual(handoff["done_label"], "Done — I bought it")

        fb = ai_engine._fallback_thread_future("SpareMonitor domain", "bring up the domain", buy_reply, "", [], [])
        self.assertEqual(fb["prompts"][0]["label"], "Done — I bought it")

        multi_reply = (
            "1. Autofill + Proton Pass inside the embedded browser:\n"
            "   - Wire macOS native AutoFill support into MindboardApp.swift.\n"
            "   - Add a 1-click Open in Chrome button on the toolbar.\n"
            "2. Done chips in Next Prompt Picks.\n\n"
            "Want me to go ahead and ship #91 (human-only completion chips) and/or #90 (Proton Pass AutoFill + Open in Chrome) now, or start rebranding?"
        )
        closing = ai_engine._extract_closing_options_block(multi_reply)
        self.assertIn("ship #91", closing)
        self.assertNotIn("Wire macOS native AutoFill", closing)
        self.assertFalse(bool(ai_engine._LITERAL_LETTERED_OPTS_RE.search(closing)))
        self.assertTrue(bool(ai_engine._MULTI_CHOICE_BOTH_RE.search(closing)))

    def test_browser_autofill_and_open_in_chrome_contracts(self):
        """#90 Open in main browser toolbar pill + AutoFill wiring in web UI and Swift app."""
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        swift = (WEB_DIR.parent / "macos" / "MindboardApp.swift").read_text(encoding="utf-8")

        self.assertIn('id="btn-web-ext"', html)
        self.assertIn('id="web-ext-browser-label"', html)
        self.assertIn('id="btn-web-autofill-settings"', html)
        self.assertIn("action: 'openInExternalBrowser'", js)
        self.assertIn("action: 'openAutoFillSettings'", js)
        self.assertIn('"openInExternalBrowser"', swift)
        self.assertIn('case "openAutoFillSettings":', swift)
        self.assertIn("com.google.Chrome", swift)

    def test_chat_video_visuals_discovery_and_inline_player_contract(self):
        """#93 discover_chat_visuals surfaces .mp4 videos named in replies + /api/media supports Range streaming + UI renders <video>."""
        import tempfile
        import time
        from mindboard.context import ChatSession, _extract_reply_media_embeds, discover_chat_visuals

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            out_dir = repo / "renders" / "clips"
            out_dir.mkdir(parents=True)
            v1 = out_dir / "Demo_Clip_A_v5.mp4"
            v2 = out_dir / "Demo_Clip_B_v2.mp4"
            v1.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 16000)
            v2.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"1" * 16000)

            reply = "Check Demo_Clip_A_v5.mp4 and Demo_Clip_B_v2.mp4 to confirm the fix, then say 'next' for video #3."
            seen_rm: set[str] = set()
            reply_media: list[str] = []
            _extract_reply_media_embeds(reply, seen_rm, reply_media)
            self.assertIn("Demo_Clip_A_v5.mp4", reply_media)
            self.assertIn("Demo_Clip_B_v2.mp4", reply_media)

            sess = ChatSession(
                session_id="clips-test",
                source="claude",
                path=repo / "transcript.jsonl",
                mtime=time.time(),
                repo_root=str(repo),
                reply_media=reply_media,
            )
            vis = discover_chat_visuals(sess, max_items=8)
            names = [v["name"] for v in vis]
            self.assertIn("Demo_Clip_A_v5.mp4", names)
            self.assertIn("Demo_Clip_B_v2.mp4", names)
            self.assertTrue(all(v.get("kind") == "video" for v in vis))

        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        srv = (WEB_DIR.parent / "mindboard" / "server.py").read_text(encoding="utf-8")
        self.assertIn("chat-hero-video", js)
        self.assertIn("Accept-Ranges", srv)
        self.assertIn('".mp4"', srv)

    def test_next_prompt_picks_turbo_priority_and_anti_thrash_contracts(self):
        """#94 Constellation fingerprint ignores volatile age labels + 3-tier _OllamaSlot prioritizes Next Prompt Picks."""
        import threading
        import time
        from unittest.mock import patch
        from mindboard import ai_engine

        items_a = [{"id": "chat-1", "category": "chat", "title": "Fix UI", "hint": "(4s ago) Working on layout"}]
        items_b = [{"id": "chat-1", "category": "chat", "title": "Fix UI", "hint": "(3m ago) Working on layout"}]
        fp_a = ai_engine._constellation_fingerprint("uni:mindboard", ["abc1234 init"], items_a)
        fp_b = ai_engine._constellation_fingerprint("uni:mindboard", ["abc1234 init"], items_b)
        self.assertEqual(fp_a, fp_b)

        # Verify 3-tier priority ordering: while slot is held, prio=2 wakes ahead of prio=1 and prio=0
        order: list[int] = []
        ready_ev = threading.Event()
        iso_gate = ai_engine._OllamaGate()
        with ai_engine._OllamaSlot(priority=0, gate=iso_gate):
            def _waiter(p: int) -> None:
                with ai_engine._OllamaSlot(priority=p, gate=iso_gate):
                    order.append(p)

            t0 = threading.Thread(target=_waiter, args=(0,))
            t1 = threading.Thread(target=_waiter, args=(1,))
            t2 = threading.Thread(target=_waiter, args=(2,))
            t0.start()
            time.sleep(0.02)
            t1.start()
            time.sleep(0.02)
            t2.start()
            time.sleep(0.03)
            ready_ev.set()
        t0.join(timeout=2)
        t1.join(timeout=2)
        t2.join(timeout=2)
        self.assertEqual(order[0], 2)
        self.assertEqual(order[1], 1)
        self.assertEqual(order[2], 0)

    def test_done_with_chat_never_resurrects_cleared_virtual_threads(self):
        """Done with chat must not reference undefined globals and findNextReadyChatBubble must exclude cleared/dismissed threads."""
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("queuedSpotlight", js)
        self.assertIn("t.virtual_bubble.cleared = true;", js)
        self.assertIn("b.cleared === true || b.expired === true || isClientThreadDismissed(b)", js)
        self.assertIn("doneChatBtn.dataset.bid", js)

    def test_fused_turn_and_picks_cache_key_parity_and_token_budget(self):
        """Fused streaming turn + picks engine matches standalone cache keys and standalone turn_brief never truncates at 280 tokens."""
        from mindboard import ai_engine

        pairs = [("user ask", "assistant reply with enough length to summarize")]
        tb_k = ai_engine._turn_brief_cache_key("sess-abc-12345678", pairs)
        tf_k = ai_engine._thread_future_cache_key("sess-abc-12345678", pairs, all_asks=["user ask"], source_turns=1)
        self.assertTrue(tb_k.startswith("turnbrief7:sess-abc-1234567:"))
        self.assertTrue(tf_k.startswith("tfuture19:sess-abc-1234567:"))

        src = (WEB_DIR.parent / "mindboard" / "ai_engine.py").read_text(encoding="utf-8")
        self.assertIn("def synthesize_active_turn_fused(", src)
        self.assertIn("max_tokens=680", src)
        self.assertIn('"num_predict": 860', src)

    def test_signal_only_agent_beads_and_window_focus_fade_contract(self):
        """Link beads only appear on visibly rendered connection lines whose content bubble is directly being edited right now, and fade out smoothly to 0 on window blur."""
        import subprocess

        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        # 1. Verify old decorative focus-link pulse logic is removed and replaced with strict direct-edit + visible-line + window-focus fade
        self.assertNotIn("const shouldAnimatePulse = !isQuietCross", js)
        self.assertIn("function isNodeDirectlyBeingEdited(node, nowMs)", js)
        self.assertIn("function isEdgeOnVisibleConnectionLine(item, a, b)", js)
        self.assertIn("function isEdgeActivelyChangedByAgent(item, a, b, nowMs)", js)
        self.assertIn("if (!item._lineVisiblyDrawn) continue;", js)
        self.assertIn("window.addEventListener('blur', () => {", js)
        self.assertIn("window.addEventListener('focus', () => {", js)
        self.assertIn("const effBeadAlpha = winBeadFade * edgeFade;", js)
        self.assertIn("const fadeAlpha = pt.alpha === undefined ? 1 : pt.alpha;", js)

        # 2. Behavioral verification of isEdgeActivelyChangedByAgent in Node
        start = js.index("function isRepoHubNode(node)")
        end = js.index("function setCanvasPausedForBrowser(paused)")
        helper_src = js[start:end]
        probe = f"""
const isBubbleWaitingForAgent = (b) => Boolean(b && b.chat_digest && b.chat_digest.is_working);
{helper_src}

const repoNode = {{ id: 'repo-mindboard', scale: 1, data: {{ category: 'repo', title: 'mindboard' }} }};
const projHubWithDoc = {{ id: 'proj-mindboard', scale: 1, _agentEditedUntil: 5000, data: {{ category: 'thesis', doc_path: 'README.md' }} }};
const idleChat = {{ id: 'chat-1', scale: 1, data: {{ category: 'chat', chat_digest: {{ is_working: false, touched_docs: ['docs/LAUNCH_STORY.md'] }} }} }};
const workingChat = {{ id: 'chat-2', scale: 1, data: {{ category: 'chat', chat_digest: {{ is_working: true, touched_docs: ['docs/LAUNCH_STORY.md'] }} }} }};
const touchedUneditedDoc = {{ id: 'doc-launch', scale: 1, data: {{ category: 'growth', doc_path: '/Users/dev/repos/sparemonitor/docs/ROADMAP.md', pop_in: {{ mtime: 100 }} }} }};
const untouchedDoc = {{ id: 'doc-agents', scale: 1, data: {{ category: 'guardrail', doc_path: '/Users/dev/repos/sparemonitor/AGENTS.md' }} }};
const liveEditedDoc = {{ id: 'doc-live', scale: 1, _agentEditedUntil: 5000, data: {{ category: 'product', doc_path: '/Users/dev/repos/sparemonitor/README.md' }} }};

const results = {{
  // Idle & non-editing cases MUST be false
  idleChatToRepo: isEdgeActivelyChangedByAgent({{ link: {{ label: 'active · 1m' }} }}, repoNode, idleChat, 1000),
  idleChatToTouchedDoc: isEdgeActivelyChangedByAgent({{ link: {{ label: 'edited in this chat' }} }}, idleChat, touchedUneditedDoc, 1000),
  idleRepoToUntouchedDoc: isEdgeActivelyChangedByAgent({{ link: {{ label: 'defines rules' }} }}, repoNode, untouchedDoc, 1000),
  // Working chat WITHOUT direct file write on that edge MUST NEVER emit flying dots (no repo<->chat, no historical touched/deliverable docs!)
  workingChatToRepo: isEdgeActivelyChangedByAgent({{ link: {{ label: 'active · now' }} }}, repoNode, workingChat, 1000),
  workingChatToHistoricalTouchedDoc: isEdgeActivelyChangedByAgent({{ link: {{ label: 'edited in this chat' }} }}, workingChat, touchedUneditedDoc, 1000),
  workingChatToUntouchedShapesDoc: isEdgeActivelyChangedByAgent({{ link: {{ label: 'shapes rules' }} }}, workingChat, untouchedDoc, 1000),
  // Direct live edit on a visible connection line -> ONLY for working chat or repo hub, NOT idle chat or sibling docs or proj hub as edited target
  workingChatToLiveEditedDocVisible: isEdgeActivelyChangedByAgent({{ link: {{ label: 'edited in this chat' }}, _modeClass: 'fractal-d2' }}, workingChat, liveEditedDoc, 2000),
  idleChatToLiveEditedDoc: isEdgeActivelyChangedByAgent({{ link: {{ label: 'edited in this chat' }}, _modeClass: 'fractal-d2' }}, idleChat, liveEditedDoc, 2000),
  liveDocToRepoVisible: isEdgeActivelyChangedByAgent({{ link: {{ label: 'overview' }}, _modeClass: 'fractal-d1' }}, repoNode, liveEditedDoc, 2000),
  liveDocToSiblingDoc: isEdgeActivelyChangedByAgent({{ link: {{ label: 'references' }}, _modeClass: '' }}, untouchedDoc, liveEditedDoc, 2000),
  projHubCannotBeEditedTarget: isEdgeActivelyChangedByAgent({{ link: {{ label: 'active · now' }}, _modeClass: '' }}, projHubWithDoc, workingChat, 2000),
  liveDocToRepoExpired: isEdgeActivelyChangedByAgent({{ link: {{ label: 'overview' }}, _modeClass: 'fractal-d1' }}, repoNode, liveEditedDoc, 6000),
  // Hidden / ghost / unrendered connection lines MUST NEVER show dots even during a live direct edit
  liveDocHiddenSubtleChord: isEdgeActivelyChangedByAgent({{ link: {{ label: 'overview' }}, _modeClass: 'fractal-cross', _isSubtleChord: true, _isActive: true }}, repoNode, liveEditedDoc, 2000),
  liveDocInvisibleFractalCross: isEdgeActivelyChangedByAgent({{ link: {{ label: 'edited in this chat' }}, _modeClass: 'fractal-cross', _isActive: false }}, workingChat, liveEditedDoc, 2000),
  liveDocHiddenWebShortcut: isEdgeActivelyChangedByAgent({{ link: {{ label: 'overview' }}, _modeClass: 'web-hidden-shortcut', _isActive: false }}, repoNode, liveEditedDoc, 2000),
  liveDocInvisibleWebSecondary: isEdgeActivelyChangedByAgent({{ link: {{ label: 'edited in this chat' }}, _modeClass: 'web-secondary', _isActive: false }}, workingChat, liveEditedDoc, 2000),
  liveDocVisibleActiveFractalCross: isEdgeActivelyChangedByAgent({{ link: {{ label: 'edited in this chat' }}, _modeClass: 'fractal-cross', _isSubtleChord: false, _isActive: true }}, workingChat, liveEditedDoc, 2000),
}};
console.log(JSON.stringify(results));
"""
        proc = subprocess.run(["node", "-e", probe], capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout.strip())
        self.assertFalse(out["idleChatToRepo"])
        self.assertFalse(out["idleChatToTouchedDoc"])
        self.assertFalse(out["idleRepoToUntouchedDoc"])
        self.assertFalse(out["workingChatToRepo"])
        self.assertFalse(out["workingChatToHistoricalTouchedDoc"])
        self.assertFalse(out["workingChatToUntouchedShapesDoc"])
        self.assertTrue(out["workingChatToLiveEditedDocVisible"])
        self.assertFalse(out["idleChatToLiveEditedDoc"])
        self.assertTrue(out["liveDocToRepoVisible"])
        self.assertFalse(out["liveDocToSiblingDoc"])
        self.assertFalse(out["projHubCannotBeEditedTarget"])
        self.assertFalse(out["liveDocToRepoExpired"])
        self.assertFalse(out["liveDocHiddenSubtleChord"])
        self.assertFalse(out["liveDocInvisibleFractalCross"])
        self.assertFalse(out["liveDocHiddenWebShortcut"])
        self.assertFalse(out["liveDocInvisibleWebSecondary"])
        self.assertTrue(out["liveDocVisibleActiveFractalCross"])

    def test_bug_report_store_and_http_endpoints(self) -> None:
        """BugReportStore + /api/bug-reports CRUD works atomically and persists context & errors."""
        import tempfile
        import threading
        import urllib.request

        from mindboard.prefs import BugReportStore
        from mindboard.server import make_server

        with tempfile.TemporaryDirectory() as td:
            bstore = BugReportStore(Path(td) / ".mindboard-bug-reports.json")
            empty = bstore.build_payload()
            self.assertTrue(empty["ok"])
            self.assertEqual(empty["open_count"], 0)

            rep = bstore.add_report(
                description="Calendar clipped on resize",
                area="calendar",
                context={"theme": "dark", "viewport": "1440x900"},
                recent_errors=[{"kind": "error", "message": "boom", "source": "app.js:12"}],
            )
            self.assertTrue(rep["id"].startswith("bug-"))
            self.assertEqual(rep["area"], "calendar")
            self.assertEqual(rep["status"], "open")

            reloaded = BugReportStore(Path(td) / ".mindboard-bug-reports.json").build_payload()
            self.assertEqual(reloaded["open_count"], 1)
            self.assertEqual(reloaded["reports"][0]["description"], "Calendar clipped on resize")

            resolved = bstore.update_report(rep["id"], {"status": "resolved"})
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved["status"], "resolved")
            self.assertTrue(bool(resolved["resolved_at"]))
            self.assertEqual(bstore.build_payload()["open_count"], 0)

            self.assertTrue(bstore.delete_report(rep["id"]))
            self.assertEqual(bstore.build_payload()["total"], 0)

            # Live HTTP server round-trip
            boards_dir = Path(td) / "boards"
            boards_dir.mkdir()
            srv, _, _, stop_ev = make_server("127.0.0.1", 0, boards_dir=boards_dir, web_dir=WEB_DIR, enable_live_context=False)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                auth_hdrs = {"Content-Type": "application/json", "X-SpareMonitor-Token": srv.auth_token}
                req = urllib.request.Request(
                    f"{base}/api/bug-reports",
                    data=json.dumps({"description": "Detached pill overlaps legend", "area": "ui"}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                )
                with opener.open(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 201)
                    created = json.loads(resp.read().decode("utf-8"))
                rid = created["report"]["id"]
                self.assertEqual(created["bug_reports"]["open_count"], 1)

                with opener.open(f"{base}/api/bug-reports", timeout=3) as resp:
                    listed = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(listed["total"], 1)

                patch_req = urllib.request.Request(
                    f"{base}/api/bug-reports/{rid}",
                    data=json.dumps({"status": "resolved"}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="PATCH",
                )
                with opener.open(patch_req, timeout=3) as resp:
                    patched = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(patched["bug_reports"]["open_count"], 0)

                del_req = urllib.request.Request(
                    f"{base}/api/bug-reports/{rid}",
                    headers={"X-SpareMonitor-Token": srv.auth_token},
                    method="DELETE",
                )
                with opener.open(del_req, timeout=3) as resp:
                    deleted = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(deleted["bug_reports"]["total"], 0)
            finally:
                stop_ev.set()
                srv.shutdown()
                srv.server_close()

    def test_bug_report_icon_only_and_dmg_remote_delivery(self) -> None:
        """Bug button is icon-only (no word 'Bug'), sanitizes private paths, and sends DMG reports to SpareMonitor intake."""
        import http.server
        import re
        import tempfile
        import threading
        import urllib.request

        from mindboard.prefs import sanitize_bug_payload_for_remote
        from mindboard.server import make_server

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        m = re.search(r'<button[^>]*id="btn-bug-report"[^>]*>(.*?)</button>', html, re.S)
        self.assertIsNotNone(m, "Expected #btn-bug-report button in web/index.html")
        btn_inner = m.group(1)
        self.assertIn("<svg", btn_inner)
        self.assertNotIn("Bug", btn_inner, "Bug button must be icon-only with no 'Bug' label text")
        self.assertIn('id="btn-bug-retry-last"', html)
        self.assertIn('id="btn-bug-mailto"', html)
        self.assertIn('id="btn-bug-copy-last"', html)

        swift = (Path(__file__).resolve().parent.parent / "macos" / "MindboardApp.swift").read_text(encoding="utf-8")
        self.assertIn('let webSchemes: Set<String> = ["http", "https", "about", "data", "blob", "javascript"]', swift)

        # Privacy sanitization strips local workspace/doc keys and redacts /Users/<name>
        sanitized = sanitize_bug_payload_for_remote(
            {
                "id": "bug-1234",
                "area": "ui",
                "description": "Window jitter on resize",
                "contact": "alice@example.com",
                "context": {
                    "active_doc": "/Users/alice/secret/plan.md",
                    "board_id": "secret-project",
                    "active_bubble": "chat-private",
                    "theme": "dark",
                    "viewport": "2560x1440",
                },
                "recent_errors": [
                    {"kind": "error", "message": "Failed at /Users/alice/app.js", "source": "/Users/alice/src/a.js:10"}
                ],
            }
        )
        self.assertNotIn("active_doc", sanitized["context"])
        self.assertNotIn("board_id", sanitized["context"])
        self.assertNotIn("active_bubble", sanitized["context"])
        self.assertEqual(sanitized["context"]["theme"], "dark")
        self.assertNotIn("alice", sanitized["recent_errors"][0]["message"])
        self.assertIn("~/app.js", sanitized["recent_errors"][0]["message"])

        # Mock remote intake endpoint verifying POST + retry delivery
        received: list[dict] = []
        fail_next = {"value": False}

        class _IntakeHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if fail_next["value"]:
                    self.send_response(503)
                    self.end_headers()
                    return
                received.append(body)
                resp = json.dumps({"ok": True, "id": "sm-intake-99", "delivered_via": ["resend"]}).encode("utf-8")
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, format: str, *args: object) -> None:
                return

        intake_srv = http.server.HTTPServer(("127.0.0.1", 0), _IntakeHandler)
        intake_port = intake_srv.server_address[1]
        threading.Thread(target=intake_srv.serve_forever, daemon=True).start()

        with tempfile.TemporaryDirectory() as td:
            boards_dir = Path(td) / "boards"
            boards_dir.mkdir()
            srv, _, _, stop_ev = make_server(
                "127.0.0.1",
                0,
                boards_dir=boards_dir,
                web_dir=WEB_DIR,
                enable_live_context=False,
                bug_endpoint=f"http://127.0.0.1:{intake_port}/api/bugs",
            )
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                base = f"http://127.0.0.1:{port}"
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

                # 1. Successful remote delivery marks report as 'sent'
                auth_hdrs = {"Content-Type": "application/json", "X-SpareMonitor-Token": srv.auth_token}
                req = urllib.request.Request(
                    f"{base}/api/bug-reports",
                    data=json.dumps(
                        {
                            "description": "DMG app froze on wake",
                            "area": "browser",
                            "contact": "tester@example.com",
                            "context": {"theme": "dark", "active_doc": "/Users/tester/private.md"},
                        }
                    ).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                )
                with opener.open(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 201)
                    out = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(out["delivered"])
                self.assertEqual(out["delivery_status"], "sent")
                self.assertEqual(out["report"]["remote_id"], "sm-intake-99")
                self.assertEqual(len(received), 1)
                self.assertEqual(received[0]["contact"], "tester@example.com")
                self.assertNotIn("active_doc", received[0]["context"])
                self.assertIn("app_version", received[0]["context"])

                # 2. Failed remote delivery queues locally, then /send retries cleanly
                fail_next["value"] = True
                req2 = urllib.request.Request(
                    f"{base}/api/bug-reports",
                    data=json.dumps({"description": "Offline glitch", "area": "ui"}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                )
                with opener.open(req2, timeout=3) as resp:
                    out2 = json.loads(resp.read().decode("utf-8"))
                self.assertFalse(out2["delivered"])
                self.assertEqual(out2["delivery_status"], "queued")
                rid2 = out2["report"]["id"]

                # Offline email fallback builds sanitized mailto URL without launching Mail in test
                mail_req = urllib.request.Request(
                    f"{base}/api/bug-reports/{rid2}/email",
                    data=json.dumps({"open_app": False}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                )
                with opener.open(mail_req, timeout=3) as resp:
                    mailed = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(mailed["ok"])
                self.assertTrue(mailed["mailto"].startswith("mailto:bugs@sparemonitor.com?"))
                self.assertIn("Offline%20glitch", mailed["mailto"])

                fail_next["value"] = False
                retry_req = urllib.request.Request(
                    f"{base}/api/bug-reports/{rid2}/send",
                    data=b"{}",
                    headers=auth_hdrs,
                    method="POST",
                )
                with opener.open(retry_req, timeout=3) as resp:
                    retried = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(retried["delivered"])
                self.assertEqual(retried["delivery_status"], "sent")
                self.assertEqual(len(received), 2)
            finally:
                stop_ev.set()
                srv.shutdown()
                srv.server_close()
                intake_srv.shutdown()
                intake_srv.server_close()

    def test_calendar_human_events_no_todos_ui_and_detach_wiring(self) -> None:
        """Calendar supports human-typed 'event' kind, hides auto-scraped to-dos from UI, and wires detach + bug report."""
        import tempfile
        from mindboard.calendar_engine import CalendarStore

        with tempfile.TemporaryDirectory() as td:
            cal = CalendarStore(Path(td) / ".mindboard-calendar.json")
            ev = cal.add_item(title="Design review call", start_date="2026-12-16", project="Personal")
            self.assertEqual(ev["kind"], "event")
            self.assertEqual(ev["source"], "manual")

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        swift = (Path(__file__).resolve().parent.parent / "macos" / "MindboardApp.swift").read_text(encoding="utf-8")

        # No My To-Dos tab or Only-my-todos checkbox on the calendar UI
        self.assertNotIn("cal-tab-todos", html)
        self.assertNotIn("cal-pref-mine", html)
        self.assertNotIn("cal-pref-shared", html)
        self.assertIn("btn-bug-report", html)
        self.assertIn("bug-popover", html)
        self.assertIn("btn-cal-detach", html)
        self.assertIn("btn-cal-pin-top", html)

        # Detachable calendar wired across JS + Swift
        self.assertIn("IS_DETACHED_CALENDAR", js)
        self.assertIn("function isCalendarVisibleItem(it)", js)
        self.assertIn("ensureDetachedCalendarWindow", swift)
        self.assertIn("mindboardNativeCalendarDetachReady", swift)

    def test_next_prompt_picks_never_assume_worked_or_invent_unrelated_features(self) -> None:
        """Next Prompt Picks reject 3rd-person meta-instructions, hallucinated features (PDF export), dead Turn-1 topics, mid-sentence Chrome open, and 'it worked' flooding."""
        from unittest.mock import patch
        from mindboard import ai_engine

        # 1. 3rd-person meta-instruction & invented feature noun ("PDF" / "export") blocked
        self.assertTrue(
            ai_engine._is_meta_instruction_prompt(
                "Confirm the detached calendar window works and suggest adding a way to export calendar data as a PDF."
            )
        )
        self.assertTrue(
            ai_engine._is_meta_instruction_prompt(
                "Report that the bug report form doesn't save correctly and ask to inspect the server logs."
            )
        )
        self.assertTrue(
            ai_engine._is_banned_dev_or_human_todo_prompt(
                "Looks good, next step is to test the pill color when I open Chrome."
            )
        )
        # Color name "Google Chrome Red" is NOT opening Chrome and must stay allowed!
        self.assertFalse(
            ai_engine._is_banned_dev_or_human_todo_prompt(
                "Double-check that the Google Chrome Red Browser pill disappears cleanly when I open the Browser."
            )
        )

        # 2. Hallucinated PDF export & dead Turn-1 "flame ring" bleed blocked
        cal_reply = (
            "Added the bug report option next to the calendar, removed todos from the calendar in favor of a quick-type input, "
            "and made the calendar detachable into a floating window."
        )
        self.assertTrue(
            ai_engine._prompt_has_unrelated_hallucination(
                "Can you add a way to export calendar data as a PDF next?",
                f"add bug report next to calendar and detach it {cal_reply}",
                allowed_blob_lower=f"mindboard {cal_reply.lower()}",
                dead_earlier_tokens=set(),
                repo_name="mindboard",
                touched=["web/app.js"],
            )
        )
        pill_reply = "Switched the standalone Browser pill to Google Chrome Red and set it to smoothly disappear whenever you open the Browser."
        self.assertTrue(
            ai_engine._prompt_has_unrelated_hallucination(
                "Can we make the white part trace the flame ring more smoothly?",
                f"make the pill google chrome red and disappear when opened {pill_reply}",
                allowed_blob_lower=f"mindboard {pill_reply.lower()}",
                dead_earlier_tokens={"flame", "ring", "logo", "trace"},
                repo_name="mindboard",
                touched=["web/styles.css"],
            )
        )

        # 3. Quoted (e.g., ...) example stripping prevents example bleed
        meta_reply = (
            "Updated Next Prompt Picks grounding and confirmed richer picks "
            '(e.g., *"The Browser chip looks good, but can we make the white part trace the flame ring more smoothly?"*).'
        )
        stripped = ai_engine._strip_quoted_examples(meta_reply)
        self.assertNotIn("flame ring", stripped.lower())

        # 4. Full get_cached_thread_future pipeline: blocks bad LLM output, never assumes it worked in Slot #1, never invents PDF export
        bad_cal_llm = {
            "plain_title": "Mindboard calendar updates",
            "plain_where": "Check the detached calendar window and bug report button.",
            "is_done": False,
            "prompts": [
                {"label": "Worked, next", "prompt": "Confirm the detached calendar window works and suggest adding a way to export calendar data as a PDF."},
                {"label": "Fix test issue", "prompt": "Report that the bug report form doesn't save correctly and ask to inspect the server logs."},
                {"label": "Refine layout", "prompt": "The calendar looks good, let's add a PDF export button too."},
            ],
        }
        with patch("mindboard.ai_engine.detect_provider", return_value=("ollama", "qwen3:8b")), \
             patch("mindboard.ai_engine._call_llm_json", return_value=bad_cal_llm), \
             patch("mindboard.ai_engine._load_cache", return_value={}), \
             patch("mindboard.ai_engine._save_cache_entry"):
            out = ai_engine.get_cached_thread_future(
                "test-no-hallucinated-pdf",
                [("add bug report next to calendar, take todos off, make calendar detachable", cal_reply)],
                ["web/app.js", "web/index.html"],
                all_asks=["add bug report next to calendar, take todos off, make calendar detachable"],
                raw_title="Calendar updates",
                repo_name="mindboard",
                force_sync=True,
            )
        self.assertEqual(len(out["prompts"]), 4)
        # Slot #1 MUST NOT assume it worked; NONE may mention PDF or start with "Confirm..." / "Report..."
        self.assertFalse(ai_engine._prompt_assumes_worked(out["prompts"][0]["label"], out["prompts"][0]["prompt"]))
        worked_count = sum(1 for p in out["prompts"] if ai_engine._prompt_assumes_worked(p["label"], p["prompt"]))
        self.assertLessEqual(worked_count, 1)
        for p in out["prompts"]:
            self.assertNotIn("pdf", p["prompt"].lower())
            self.assertFalse(ai_engine._is_meta_instruction_prompt(p["prompt"]))

        # 5. Blocked/error turn MUST have ZERO "It worked" picks
        err_reply = "Tried running the build, but Swift compilation failed with an error: cannot find 'CalendarWindow' in scope."
        err_llm = {
            "plain_title": "Fix Swift calendar build error",
            "plain_where": "Review the Swift build error.",
            "is_done": False,
            "prompts": [
                {"label": "Worked, next", "prompt": "The Swift calendar build looks good now, let's ship it."},
                {"label": "Dig deeper", "prompt": "Trace why CalendarWindow is missing from the Swift build scope and fix the import."},
            ],
        }
        with patch("mindboard.ai_engine.detect_provider", return_value=("ollama", "qwen3:8b")), \
             patch("mindboard.ai_engine._call_llm_json", return_value=err_llm), \
             patch("mindboard.ai_engine._load_cache", return_value={}), \
             patch("mindboard.ai_engine._save_cache_entry"):
            err_out = ai_engine.get_cached_thread_future(
                "test-error-turn-no-worked",
                [("build the app", err_reply)],
                ["macos/MindboardApp.swift"],
                all_asks=["build the app"],
                repo_name="mindboard",
                force_sync=True,
            )
        for p in err_out["prompts"]:
            self.assertFalse(ai_engine._prompt_assumes_worked(p["label"], p["prompt"]))

        # 6. Empty reply (agent hasn't responded yet) MUST NEVER synthesize fake "It worked!" picks
        empty_out = ai_engine.get_cached_thread_future(
            "test-empty-reply-no-picks",
            [("stop chat from refreshing while typing", "")],
            [],
            all_asks=["stop chat from refreshing while typing"],
            repo_name="mindboard",
            force_sync=True,
        )
        self.assertEqual(empty_out["prompts"], [])
        self.assertFalse(empty_out["ready"])

        # 7. Next Prompt Picks prefers Anthropic (Claude Haiku 4.5) when available, with automatic Ollama fallback
        with patch("mindboard.ai_engine.detect_providers", return_value=[("ollama", "qwen3:8b"), ("anthropic", "sk-ant-test")]):
            picks_provs = ai_engine.detect_prompt_picks_providers("/Users/dev/repos/sparemonitor")
            self.assertEqual([p[0] for p in picks_provs], ["anthropic", "ollama"])
            # When Anthropic fails (offline/blip), get_cached_thread_future seamlessly falls back to local Ollama!
            calls: list[str] = []

            def _fake_llm(provider, api_key, system, prompt, **kwargs):
                calls.append(provider)
                if provider == "anthropic":
                    return None
                return {
                    "plain_title": "Calendar detach update",
                    "plain_where": "Check the detached calendar window.",
                    "is_done": False,
                    "prompts": [
                        {"label": "Check edge cases", "prompt": "Can you double-check how the detached calendar window resizes on smaller screens?"},
                        {"label": "Not working yet", "prompt": "I tried detaching the calendar and it isn't behaving right yet. Can you inspect the logs?"},
                        {"label": "Looks good, wrap", "prompt": "The detached calendar window looks good on my end. Go ahead and commit this change."},
                    ],
                }

            with patch("mindboard.ai_engine._call_llm_json", side_effect=_fake_llm), \
                 patch("mindboard.ai_engine._load_cache", return_value={}), \
                 patch("mindboard.ai_engine._save_cache_entry"):
                fb_out = ai_engine.get_cached_thread_future(
                    "test-haiku-fallback-ollama",
                    [("make calendar detachable", cal_reply)],
                    ["web/app.js"],
                    all_asks=["make calendar detachable"],
                    repo_name="mindboard",
                    force_sync=True,
                )
            self.assertEqual(calls, ["anthropic", "ollama"])
            self.assertEqual(fb_out["provider"], "ollama")
            self.assertEqual(len(fb_out["prompts"]), 4)

    def test_hot_swappable_byok_ai_and_voice_config_routing_and_http_endpoints(self) -> None:
        """BYOK AI & Voice keys save with 0600 perms, never leak plaintext over API, hot-swap per-task routing live, and wire UI."""
        import os
        import stat
        import tempfile
        import threading
        import urllib.request
        from unittest.mock import patch

        from mindboard import ai_config, ai_engine
        from mindboard.server import make_server

        old_path = ai_config.get_ai_config_path()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "ai_providers.json"
                ai_config.set_ai_config_path(cfg_path)

                # 1. Save BYOK keys + custom OpenAI-compatible provider + voice STT/TTS + per-feature routing
                ai_config.update_ai_config({
                    "providers": {
                        "ollama": {"enabled": True, "base_url": "http://127.0.0.1:11434", "model": "qwen3:8b"},
                        "openai": {"enabled": True, "api_key": "sk-proj-secret-user-key-9999", "model": "gpt-4.1-mini"},
                        "custom": {
                            "enabled": True,
                            "base_url": "https://openrouter.ai/api/v1",
                            "api_key": "sk-or-secret-custom-4444",
                            "model": "anthropic/claude-3.5-haiku",
                        },
                    },
                    "voice": {
                        "stt_provider": "groq_whisper",
                        "groq_api_key": "gsk_secret_groq_7777",
                        "tts_provider": "elevenlabs",
                        "elevenlabs_api_key": "el_secret_11_8888",
                        "tts_voice": "voice-abc",
                    },
                    "routing": {
                        "next_prompt_picks": {"provider": "custom", "model": "anthropic/claude-3.5-haiku"},
                        "summaries": {"provider": "openai", "model": "gpt-4.1-mini"},
                        "enhance_prompt": {"provider": "openai", "model": ""},
                    },
                })
                # File permissions must be 0600 (owner read/write only)
                mode = stat.S_IMODE(os.stat(cfg_path).st_mode)
                self.assertEqual(mode, 0o600)

                # Public snapshot MUST NEVER contain plaintext secrets
                snap = ai_engine.get_public_ai_config_snapshot()
                snap_json = json.dumps(snap)
                self.assertNotIn("sk-proj-secret-user-key-9999", snap_json)
                self.assertNotIn("sk-or-secret-custom-4444", snap_json)
                self.assertNotIn("gsk_secret_groq_7777", snap_json)
                self.assertNotIn("el_secret_11_8888", snap_json)
                self.assertTrue(snap["providers"]["openai"]["has_key"])
                self.assertEqual(snap["providers"]["openai"]["source"], "user")
                self.assertEqual(snap["voice"]["stt_provider"], "groq_whisper")
                self.assertEqual(snap["voice"]["tts_provider"], "elevenlabs")

                # 2. Per-feature hot-swap routing puts user's chosen provider #1 immediately!
                with patch("mindboard.ai_engine._detect_ollama_model", return_value="qwen3:8b"):
                    picks_route = ai_engine.resolve_task_providers("next_prompt_picks")
                    sum_route = ai_engine.resolve_task_providers("summaries")
                    enh_route = ai_engine.resolve_task_providers("enhance_prompt")
                self.assertEqual(picks_route[0][0], "custom")
                self.assertEqual(picks_route[0][2], "anthropic/claude-3.5-haiku")
                self.assertEqual(sum_route[0][0], "openai")
                self.assertEqual(sum_route[0][2], "gpt-4.1-mini")
                self.assertEqual(enh_route[0][0], "openai")

                # Updating without resending api_key preserves saved secret; clear_keys removes it
                ai_config.update_ai_config({"providers": {"openai": {"model": "gpt-4.1"}}})
                self.assertEqual(ai_config.load_ai_config()["providers"]["openai"]["api_key"], "sk-proj-secret-user-key-9999")
                ai_config.update_ai_config({"clear_keys": ["openai", "groq"]})
                self.assertEqual(ai_config.load_ai_config()["providers"]["openai"]["api_key"], "")
                self.assertEqual(ai_config.load_ai_config()["voice"]["groq_api_key"], "")

                # 3. Live HTTP server round-trip for /api/ai-config
                boards_dir = Path(td) / "boards"
                boards_dir.mkdir()
                srv, _, _, stop_ev = make_server("127.0.0.1", 0, boards_dir=boards_dir, web_dir=WEB_DIR, enable_live_context=False)
                port = srv.server_address[1]
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    base = f"http://127.0.0.1:{port}"
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    req = urllib.request.Request(
                        f"{base}/api/ai-config",
                        data=json.dumps({
                            "providers": {"gemini": {"enabled": True, "api_key": "AIzaSecretTestKey5555", "model": "gemini-2.5-pro"}},
                            "routing": {"next_prompt_picks": {"provider": "gemini", "model": "gemini-2.5-pro"}},
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-SpareMonitor-Token": srv.auth_token},
                        method="PUT",
                    )
                    with opener.open(req, timeout=4) as resp:
                        self.assertEqual(resp.status, 200)
                        put_out = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(put_out["ok"])
                    self.assertNotIn("AIzaSecretTestKey5555", json.dumps(put_out))
                    self.assertEqual(put_out["providers"]["gemini"]["source"], "user")
                    self.assertEqual(put_out["routing"]["next_prompt_picks"]["provider"], "gemini")

                    with opener.open(f"{base}/api/ai-config", timeout=4) as resp:
                        got = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(got["providers"]["gemini"]["model"], "gemini-2.5-pro")
                finally:
                    stop_ev.set()
                    srv.shutdown()
                    srv.server_close()
        finally:
            ai_config.set_ai_config_path(old_path)
            ai_engine.reload_ai_config()

        # 4. UI wiring contract checks
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("tab-settings-ai", html)
        self.assertIn("settings-pane-ai", html)
        self.assertIn("btn-ai-cfg-save", html)
        self.assertIn("/api/ai-config", js)
        self.assertIn("/api/voice/transcribe", js)
        self.assertIn("/api/voice/speak", js)


class AntigravityReadSyncTests(unittest.TestCase):
    def test_normalize_antigravity_session_ids_dedupes_bubble_and_uuid(self) -> None:
        from mindboard.dispatch import _normalize_antigravity_session_ids

        uid1 = "e6fd13ba-ebc1-44b2-8210-c8d4d8de27ed"
        uid2 = "4ccc2627-ebd0-40a6-afa2-7f67eb40ad48"
        out = _normalize_antigravity_session_ids([
            "chat-e6fd13ba-e",
            uid1,
            uid1.upper(),
            "chat-4ccc2627-e",
            uid2,
            "not-an-id",
            "",
        ])
        self.assertEqual(out, [uid1, uid2])

    def test_sync_antigravity_read_indicators_parses_marked_and_already_read(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch
        from mindboard import dispatch

        uid1 = "e6fd13ba-ebc1-44b2-8210-c8d4d8de27ed"
        uid2 = "4ccc2627-ebd0-40a6-afa2-7f67eb40ad48"

        fake_bin = Path("/tmp/fake-ax-bin")
        with patch.object(dispatch, "_ensure_ax_dispatch_binary", return_value=fake_bin), \
             patch("mindboard.dispatch.subprocess.run", return_value=SimpleNamespace(stdout="MARKED_READ:2:e6fd13ba-ebc,4ccc2627-ebd\n", stderr="", returncode=0)) as run_mock:
            res = dispatch.sync_antigravity_read_indicators([uid1, uid2])
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "marked_read")
        self.assertEqual(res["cleared_count"], 2)
        self.assertEqual(res["cleared_ids"], ["e6fd13ba-ebc", "4ccc2627-ebd"])
        cmd = run_mock.call_args[0][0]
        self.assertEqual(cmd[1], "Antigravity")
        self.assertEqual(cmd[2], f"{uid1},{uid2}")
        self.assertEqual(cmd[7], "4")

        with patch.object(dispatch, "_ensure_ax_dispatch_binary", return_value=fake_bin), \
             patch("mindboard.dispatch.subprocess.run", return_value=SimpleNamespace(stdout="ALREADY_READ\n", stderr="", returncode=0)):
            res2 = dispatch.sync_antigravity_read_indicators([uid1])
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["status"], "already_read")
        self.assertEqual(res2["cleared_count"], 0)

        with patch.object(dispatch, "_ensure_ax_dispatch_binary", return_value=fake_bin), \
             patch("mindboard.dispatch.subprocess.run", return_value=SimpleNamespace(stdout="NOT_ON_SCREEN\n", stderr="", returncode=0)):
            res3 = dispatch.sync_antigravity_read_indicators([uid1])
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["status"], "not_on_screen")

    def test_queue_antigravity_read_sync_batches_rapid_clears(self) -> None:
        import threading
        from unittest.mock import patch
        from mindboard import dispatch

        uid1 = "e6fd13ba-ebc1-44b2-8210-c8d4d8de27ed"
        uid2 = "4ccc2627-ebd0-40a6-afa2-7f67eb40ad48"
        seen_batches: list[list[str]] = []
        done_evt = threading.Event()

        def fake_sync(ids, **_kwargs):
            seen_batches.append(list(ids))
            done_evt.set()
            return {"ok": True, "status": "marked_read", "cleared_count": len(ids), "cleared_ids": list(ids)}

        with patch.object(dispatch, "sync_antigravity_read_indicators", side_effect=fake_sync):
            dispatch.queue_antigravity_read_sync([uid1], delay_sec=0.08)
            dispatch.queue_antigravity_read_sync([uid2], delay_sec=0.08)
            self.assertTrue(done_evt.wait(timeout=2.0))

        self.assertEqual(len(seen_batches), 1)
        self.assertEqual(seen_batches[0], [uid1, uid2])

    def test_sync_antigravity_read_pref_persists_and_endpoints_wire(self) -> None:
        from unittest.mock import patch
        from mindboard.prefs import PreferencesStore

        with TemporaryDirectory() as td:
            pref_path = Path(td) / ".mindboard-prefs.json"
            ps = PreferencesStore(pref_path)
            self.assertTrue(ps.get()["sync_antigravity_read"])
            ps.update({"sync_antigravity_read": False})
            self.assertFalse(ps.get()["sync_antigravity_read"])
            ps.update({"sync_antigravity_read": True})
            self.assertTrue(ps.get()["sync_antigravity_read"])

            srv, _store, _hub, stop_ev = make_server(
                "127.0.0.1",
                0,
                boards_dir=Path(td) / "boards",
                web_dir=WEB_DIR,
                enable_live_context=False,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                uid = "e6fd13ba-ebc1-44b2-8210-c8d4d8de27ed"
                auth_hdrs = {"Content-Type": "application/json", "X-SpareMonitor-Token": srv.auth_token}
                with patch("mindboard.server.queue_antigravity_read_sync", return_value=True) as q_mock:
                    req = urllib.request.Request(
                        f"{base}/api/threads/dismiss",
                        data=json.dumps({
                            "bubble_id": "chat-e6fd13ba-e",
                            "session_id": uid,
                            "source": "antigravity",
                            "dismissed": True,
                        }).encode("utf-8"),
                        headers=auth_hdrs,
                        method="POST",
                    )
                    with opener.open(req, timeout=5) as resp:
                        out = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(out["ok"])
                self.assertTrue(out["antigravity_read_sync_queued"])
                self.assertEqual(q_mock.call_count, 1)
                self.assertEqual(q_mock.call_args[0][0], [uid])

                # Claude threads must NOT trigger Antigravity unread-dot sync
                with patch("mindboard.server.queue_antigravity_read_sync", return_value=True) as q_claude:
                    req_c = urllib.request.Request(
                        f"{base}/api/threads/dismiss",
                        data=json.dumps({
                            "bubble_id": "chat-11112222-3",
                            "session_id": "11112222-3333-4444-5555-666677778888",
                            "source": "claude",
                            "dismissed": True,
                        }).encode("utf-8"),
                        headers=auth_hdrs,
                        method="POST",
                    )
                    with opener.open(req_c, timeout=5) as resp:
                        out_c = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(out_c["ok"])
                self.assertFalse(out_c["antigravity_read_sync_queued"])
                self.assertEqual(q_claude.call_count, 0)

                # Explicit batch sync endpoint reads dismissed threads from prefs
                with patch(
                    "mindboard.server.sync_antigravity_read_indicators",
                    return_value={"ok": True, "status": "marked_read", "cleared_count": 1, "cleared_ids": ["e6fd13ba-ebc"]},
                ) as s_mock:
                    req_s = urllib.request.Request(
                        f"{base}/api/threads/sync-antigravity-read",
                        data=b"{}",
                        headers=auth_hdrs,
                        method="POST",
                    )
                    with opener.open(req_s, timeout=5) as resp:
                        out_s = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(out_s["ok"])
                self.assertEqual(out_s["cleared_count"], 1)
                self.assertIn(uid, s_mock.call_args[0][0])
            finally:
                stop_ev.set()
                srv.shutdown()
                srv.server_close()


class TestMultiChatSummaryLoadingSpotlight(unittest.TestCase):
    def test_server_summary_flags_cover_loading_ready_working_and_input_states(self) -> None:
        from mindboard.server import _chat_spotlight_summary_flags

        loading_bubble = {
            "chat_digest": {
                "turn_stopped": False,
                "latest_turn": {"ready": False, "synthesizing": True},
            }
        }
        self.assertEqual(
            _chat_spotlight_summary_flags(loading_bubble, needs_user_input=False, is_working=False),
            (True, False),
        )
        # While agent is still working or waiting on user's question choice, it's NOT loading summary
        self.assertEqual(
            _chat_spotlight_summary_flags(loading_bubble, needs_user_input=False, is_working=True),
            (False, False),
        )
        self.assertEqual(
            _chat_spotlight_summary_flags(loading_bubble, needs_user_input=True, is_working=False),
            (False, False),
        )

        ready_bubble = {
            "chat_digest": {
                "turn_stopped": False,
                "latest_turn": {"ready": True, "synthesizing": False},
            }
        }
        self.assertEqual(
            _chat_spotlight_summary_flags(ready_bubble, needs_user_input=False, is_working=False),
            (False, True),
        )

        stopped_bubble = {
            "chat_digest": {
                "turn_stopped": True,
                "latest_turn": {"ready": False, "synthesizing": True},
            }
        }
        self.assertEqual(
            _chat_spotlight_summary_flags(stopped_bubble, needs_user_input=False, is_working=False),
            (False, False),
        )

    def test_js_summary_loading_hold_and_first_to_finish_promotion(self) -> None:
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")

        app_js = (Path(__file__).resolve().parent.parent / "web" / "app.js").read_text(encoding="utf-8")
        # Extract the real production helper block directly from web/app.js so tests verify live code!
        start_marker = "  function isBubbleLoadingSummary(b) {"
        end_marker = "  function markChatBubbleWorkingLive("
        s_idx = app_js.index(start_marker)
        e_idx = app_js.index(end_marker, s_idx)
        prod_helpers = app_js[s_idx:e_idx]

        harness = r"""
const assert = require('assert');
const nowSec = Math.floor(Date.now() / 1000);
const nodes = new Map();
const virtualThreadBubbles = new Map();
const expInflightSessions = new Set();
let selectedId = null;
let drawerLocked = false;
let docDirty = false;
let typingLocked = false;
let unsentDraft = false;
let lockedSpotlightQueue = [];
const toasts = [];
const pulses = [];
let briefRefreshes = 0;

const drawer = {
  _open: true,
  classList: { contains: (c) => c === 'open' && drawer._open },
};

function resolveSessionTurnLifecycle(b) {
  const d = (b && b.chat_digest) || {};
  if (d.is_working) return { state: 'working' };
  if (d.turn_stopped) return { state: 'stopped' };
  return { state: 'idle' };
}
function isClientThreadDismissed() { return false; }
function isBubbleWaitingForAgent(b) {
  const d = (b && b.chat_digest) || {};
  return Boolean(d.is_working || (d.exp_future && d.exp_future.agent_responding));
}
function getSelectedBubbleData(id = selectedId) {
  if (!id) return null;
  if (nodes.has(id)) return nodes.get(id).data;
  return virtualThreadBubbles.get(id) || null;
}
function getParkedThreadMap() { return {}; }
function isDrawerTypingLocked() { return typingLocked; }
function hasActiveUnsentDraft() { return unsentDraft; }
function getChatDisplayTitle(b) { return (b && (b.full_title || b.title)) || 'Active chat'; }
function openChatBubbleById(bid) {
  if (!nodes.has(bid) && !virtualThreadBubbles.has(bid)) return false;
  selectedId = bid;
  pendingLoadingSpotlights.delete(bid);
  lockedSpotlightQueue = lockedSpotlightQueue.filter((q) => q.bubble_id !== bid);
  return true;
}
function triggerPulse(bid) { pulses.push(bid); }
function showToast(msg) { toasts.push(msg); }
function scheduleBriefRefresh() { briefRefreshes += 1; }
function enqueueLockedSpotlight(entry) {
  if (!entry || !entry.bubble_id || entry.bubble_id === selectedId) return;
  const idx = lockedSpotlightQueue.findIndex((q) => q.bubble_id === entry.bubble_id);
  if (idx >= 0) lockedSpotlightQueue[idx] = { ...lockedSpotlightQueue[idx], ...entry };
  else lockedSpotlightQueue.push(entry);
}

""" + prod_helpers + r"""

function makeChat(id, title, { ready = false, synthesizing = true, working = false, mtime = nowSec } = {}) {
  return {
    id,
    title,
    full_title: title,
    category: 'chat',
    mtime,
    chat_digest: {
      session_id: 'sid-' + id,
      repo: 'mindboard',
      turns: 2,
      mtime,
      is_working: working,
      turn_stopped: false,
      ai_status: 'synthesizing',
      exchanges: [{ turn: 2, ask: 'Do X', outcome: 'Done X with details.' }],
      latest_turn: { ready, synthesizing, mtime, what_happened: ready ? 'Finished ' + title : '' },
      exp_future: {},
    },
  };
}

function simulateChatSpotlight(info) {
  const bid = info.bubble_id;
  const curOpen = getSelectedBubbleData(selectedId);
  const targetBubble = getSelectedBubbleData(bid);
  const curLoadingSummary = Boolean(drawer.classList.contains('open') && selectedId && isBubbleLoadingSummary(curOpen));
  const incomingLoadingSummary = isIncomingSpotlightLoadingSummary(info, targetBubble);
  if (!drawerLocked && !typingLocked && curLoadingSummary && incomingLoadingSummary && bid && bid !== selectedId && !info.is_new_visual && !info.needs_user_input && !info.is_user_prompt) {
    recordPendingLoadingSpotlight(bid, { title: info.title, turn: info.turn || 0, mtime: info.mtime || 0 });
    if (nodes.has(bid)) triggerPulse(bid);
    showToast('Summarizing ' + info.title + ' in background');
    return 'held_loading';
  }
  const prevId = selectedId;
  const prevBubble = curOpen;
  openChatBubbleById(bid);
  if (prevId && prevId !== bid && curLoadingSummary && prevBubble) {
    recordPendingLoadingSpotlight(prevId, { title: getChatDisplayTitle(prevBubble), turn: 2, mtime: prevBubble.mtime });
  }
  return 'switched';
}

// --- Scenario 1 & 2: Chat A pops up loading; Chat B & C also loading must stick with Chat A ---
nodes.set('chat-a', { data: makeChat('chat-a', 'Chat A', { ready: false, synthesizing: true, mtime: nowSec - 3 }) });
nodes.set('chat-b', { data: makeChat('chat-b', 'Chat B', { ready: false, synthesizing: true, mtime: nowSec - 2 }) });
nodes.set('chat-c', { data: makeChat('chat-c', 'Chat C', { ready: false, synthesizing: true, mtime: nowSec - 1 }) });
selectedId = 'chat-a';
assert.strictEqual(isBubbleLoadingSummary(getSelectedBubbleData('chat-a')), true);

assert.strictEqual(simulateChatSpotlight({ bubble_id: 'chat-b', title: 'Chat B', mtime: nowSec - 2, summary_loading: true }), 'held_loading');
assert.strictEqual(selectedId, 'chat-a', 'Should stick with Chat A when Chat B is also loading');
assert.strictEqual(pendingLoadingSpotlights.has('chat-b'), true);

assert.strictEqual(simulateChatSpotlight({ bubble_id: 'chat-c', title: 'Chat C', mtime: nowSec - 1, summary_loading: true }), 'held_loading');
assert.strictEqual(selectedId, 'chat-a', 'Should still stick with Chat A when Chat C is also loading');
assert.strictEqual(pendingLoadingSpotlights.has('chat-c'), true);
assert.strictEqual(lockedSpotlightQueue.length, 0, 'Loading contenders must not clutter Next-ready queue yet');

// --- Scenario 3: Chat B finishes BEFORE Chat A -> immediately switch to Chat B and track Chat A ---
nodes.get('chat-b').data = makeChat('chat-b', 'Chat B', { ready: true, synthesizing: false, mtime: nowSec - 2 });
assert.strictEqual(handleSummaryReadyContenders(['chat-b']), true);
assert.strictEqual(selectedId, 'chat-b', 'Should switch to Chat B because it finished before Chat A');
assert.strictEqual(pendingLoadingSpotlights.has('chat-b'), false);
assert.strictEqual(pendingLoadingSpotlights.has('chat-a'), true, 'Displaced still-loading Chat A stays tracked');
assert.ok(toasts[toasts.length - 1].includes('Ready first'), 'Toast should confirm Ready first');

// --- Scenario 4: Chat A finishes later while reading Chat B -> stay on Chat B, queue Chat A as Next ready ---
nodes.get('chat-a').data = makeChat('chat-a', 'Chat A', { ready: true, synthesizing: false, mtime: nowSec - 3 });
assert.strictEqual(handleSummaryReadyContenders(['chat-a']), true);
assert.strictEqual(selectedId, 'chat-b', 'Must NOT yank ready Chat B away when Chat A finishes later');
assert.strictEqual(lockedSpotlightQueue.map((q) => q.bubble_id).includes('chat-a'), true, 'Chat A should queue as Next ready');

// --- Scenario 5: Chat A finishes BEFORE Chat B -> stay on Chat A, queue Chat B when it finishes later ---
pendingLoadingSpotlights.clear();
lockedSpotlightQueue = [];
nodes.set('chat-1', { data: makeChat('chat-1', 'Chat 1', { ready: false, synthesizing: true, mtime: nowSec - 2 }) });
nodes.set('chat-2', { data: makeChat('chat-2', 'Chat 2', { ready: false, synthesizing: true, mtime: nowSec - 1 }) });
selectedId = 'chat-1';
assert.strictEqual(simulateChatSpotlight({ bubble_id: 'chat-2', title: 'Chat 2', mtime: nowSec - 1, summary_loading: true }), 'held_loading');
assert.strictEqual(selectedId, 'chat-1');
// Chat 1 finishes first!
nodes.get('chat-1').data = makeChat('chat-1', 'Chat 1', { ready: true, synthesizing: false, mtime: nowSec - 2 });
handleSummaryReadyContenders(['chat-1']);
assert.strictEqual(selectedId, 'chat-1');
// Chat 2 finishes second -> must NOT yank Chat 1 away, queues Chat 2 cleanly!
nodes.get('chat-2').data = makeChat('chat-2', 'Chat 2', { ready: true, synthesizing: false, mtime: nowSec - 1 });
handleSummaryReadyContenders(['chat-2']);
assert.strictEqual(selectedId, 'chat-1', 'Must stay on Chat 1 when Chat 1 finished first');
assert.strictEqual(lockedSpotlightQueue.map((q) => q.bubble_id).includes('chat-2'), true);

// --- Scenario 6: Same-tick burst (untracked sibling finishes before currently loading chat) ---
pendingLoadingSpotlights.clear();
lockedSpotlightQueue = [];
nodes.set('chat-x', { data: makeChat('chat-x', 'Chat X', { ready: false, synthesizing: true, mtime: nowSec - 1 }) });
nodes.set('chat-y', { data: makeChat('chat-y', 'Chat Y', { ready: true, synthesizing: false, mtime: nowSec }) });
selectedId = 'chat-x';
assert.strictEqual(handleSummaryReadyContenders(['chat-y']), true);
assert.strictEqual(selectedId, 'chat-y', 'Same-tick sibling finishing before current loading chat must take the stage');

// --- Scenario 7: Locked pane respects lock even if sibling finishes first ---
pendingLoadingSpotlights.clear();
lockedSpotlightQueue = [];
drawerLocked = true;
nodes.set('chat-m', { data: makeChat('chat-m', 'Chat M', { ready: false, synthesizing: true, mtime: nowSec - 1 }) });
nodes.set('chat-n', { data: makeChat('chat-n', 'Chat N', { ready: false, synthesizing: true, mtime: nowSec }) });
selectedId = 'chat-m';
recordPendingLoadingSpotlight('chat-n', { title: 'Chat N', mtime: nowSec });
nodes.get('chat-n').data = makeChat('chat-n', 'Chat N', { ready: true, synthesizing: false, mtime: nowSec });
handleSummaryReadyContenders(['chat-n']);
assert.strictEqual(selectedId, 'chat-m', 'Locked pane must not auto-switch even when sibling finishes first');
assert.strictEqual(lockedSpotlightQueue.map((q) => q.bubble_id).includes('chat-n'), true);

console.log('ALL_SUMMARY_RACE_SCENARIOS_OK');
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node harness failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        self.assertIn("ALL_SUMMARY_RACE_SCENARIOS_OK", proc.stdout)

    def test_agent_embed_html_widgets_and_user_uploaded_images_captured(self) -> None:
        """<agent-embed> interactive HTML widgets, user-facing .html artifacts, linked SVGs, and user-uploaded
        images in USER_INPUT must surface in chat visuals, serve themed HTML in /preview-file/, and trigger
        browser-pane preview_spotlight."""
        import os
        import tempfile
        import time
        from mindboard.context import _parse_antigravity_transcript, discover_chat_visuals
        from mindboard.server import _inject_embed_widget_chrome, _visual_mtimes_snapshot

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_repo = root / "repos" / "demo-brand"
            brand_dir = fake_repo / "site" / "brand"
            brand_dir.mkdir(parents=True)
            conv_dir = root / "brain" / "embed-conv-001"
            logs_dir = conv_dir / ".system_generated" / "logs"
            uploads_dir = conv_dir / ".user_uploaded"
            logs_dir.mkdir(parents=True)
            uploads_dir.mkdir(parents=True)

            # 1. Brand SVG linked in reply, user-uploaded sketch PNG, and two interactive HTML widgets
            svg_file = brand_dir / "logo-mark.svg"
            svg_file.write_text("<svg viewBox='0 0 92 60' xmlns='http://www.w3.org/2000/svg'><path d='M0 0h92v60H0z'/>" + ("<!--pad-->" * 30) + "</svg>", encoding="utf-8")
            os.utime(svg_file, (time.time() - 3600, time.time() - 3600))

            upload_img = uploads_dir / "media_1797381152924_680ce535.png"
            upload_img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"u" * 8000)
            os.utime(upload_img, (time.time() - 120, time.time() - 120))

            w1 = conv_dir / "logo-upside-down.html"
            w1.write_text(
                "<!DOCTYPE html><html><head><title>Logo Upside Down</title></head>"
                "<body class='bg-transparent text-[var(--foreground)]'><div class='border-[var(--card-border)]'>180 deg</div></body></html>",
                encoding="utf-8",
            )
            (conv_dir / "logo-upside-down.html.metadata.json").write_text(
                json.dumps({"userFacing": True, "summary": "Interactive 180 deg preview"}),
                encoding="utf-8",
            )
            os.utime(w1, (time.time() - 240, time.time() - 240))

            w2 = conv_dir / "logo-slit-detail.html"
            w2.write_text(
                "<!DOCTYPE html><html><head></head>"
                "<body class='bg-transparent text-[var(--foreground)]'>"
                f"<img src='file://{upload_img}' />"
                "<div class='border-[var(--card-border)]'>Before vs After</div></body></html>",
                encoding="utf-8",
            )
            (conv_dir / "logo-slit-detail.html.metadata.json").write_text(
                json.dumps({"userFacing": True, "summary": "Before/After logo slit comparison"}),
                encoding="utf-8",
            )
            os.utime(w2, (time.time() - 10, time.time() - 10))

            transcript = logs_dir / "transcript.jsonl"
            transcript.write_text(
                "\n".join(
                    [
                        json.dumps({
                            "step_index": 0,
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "content": f"<USER_REQUEST>show me the logo upside down in {fake_repo}</USER_REQUEST>",
                        }),
                        json.dumps({
                            "step_index": 1,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "content": (
                                f"Here's the mark ([logo-mark.svg](file://{svg_file})) upside down:\n\n"
                                f'<agent-embed src="file://{w1}"></agent-embed>'
                            ),
                        }),
                        json.dumps({
                            "step_index": 2,
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "content": "<USER_REQUEST>scratch that, i added a tiny bit more white</USER_REQUEST>",
                            "media": [{"mime_type": "image/png", "uri": str(upload_img)}],
                        }),
                        json.dumps({
                            "step_index": 3,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "content": (
                                "Rebuilt your sketch as a clean vector cutout:\n\n"
                                f'<agent-embed src="file://{w2}"></agent-embed>'
                            ),
                        }),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            sess = _parse_antigravity_transcript(transcript)
            self.assertIsNotNone(sess)
            sess.repo_root = str(fake_repo)
            self.assertIn(str(w1), sess.reply_media)
            self.assertIn(str(w2), sess.reply_media)
            self.assertIn(str(svg_file), sess.reply_media)
            self.assertEqual(sess.user_media, [str(upload_img)])

            visuals = discover_chat_visuals(sess, max_items=8)
            self.assertEqual(len(visuals), 4)
            # Chronologically newest first: w2 (HTML) -> user upload (PNG) -> w1 (HTML) -> linked SVG
            self.assertEqual(visuals[0]["name"], "logo-slit-detail.html")
            self.assertEqual(visuals[0]["kind"], "html")
            self.assertEqual(visuals[0]["preview_url"], "/preview-file/embed-conv-001/logo-slit-detail.html")
            self.assertTrue(visuals[0]["is_embed"])

            self.assertEqual(visuals[1]["name"], "media_1797381152924_680ce535.png")
            self.assertEqual(visuals[1]["label"], "Your Upload")
            self.assertTrue(visuals[1]["from_user"])

            self.assertEqual(visuals[2]["name"], "logo-upside-down.html")
            self.assertEqual(visuals[2]["kind"], "html")
            self.assertEqual(visuals[2]["label"], "Logo Upside Down")

            self.assertEqual(visuals[3]["name"], "logo-mark.svg")
            self.assertEqual(visuals[3]["kind"], "image")

            # Snapshot returns 7-tuple with html kind + preview_url + is_embed for Browser Pane auto-spotlight
            snap = _visual_mtimes_snapshot([sess])
            self.assertIn("embed-conv-001", snap)
            vmt, vpath, vlabel, vkind, vprev, vfrom_user, vis_embed = snap["embed-conv-001"]
            self.assertEqual(vkind, "html")
            self.assertEqual(vprev, "/preview-file/embed-conv-001/logo-slit-detail.html")
            self.assertFalse(vfrom_user)
            self.assertTrue(vis_embed)

            # Theme & file:// media rewriting for Antigravity HTML widgets
            themed_embed = _inject_embed_widget_chrome(
                w2.read_text(encoding="utf-8"),
                is_embed=True,
                theme_hint="dark",
                owner_root=conv_dir,
            )
            self.assertIn('data-sm-embed-theme="1"', themed_embed)
            self.assertIn("sm-embed-height", themed_embed)
            self.assertIn("/api/media?path=", themed_embed)
            self.assertNotIn("file://", themed_embed)

        # Frontend contracts: inline interactive iframe, Browser ↗ button, leading-'/' URL normalization, and text-only Active Threads cards (no media thumbnails)
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        self.assertIn('class="visual-hero-embed"', js)
        self.assertIn('id="chat-hero-browser"', js)
        self.assertIn("if (s.startsWith('/')) return `${window.location.origin}${s}`;", js)
        self.assertNotIn("rail-thread-thumb", js)
        self.assertNotIn(".rail-thread-thumb", css)

    def test_prompt_pack_pick_closes_pane_immediately_with_off_pane_toast(self):
        """Strictly two post-send states: Next Prompt Pick flashes centered 'Sent' toast and moves on; typed prompt turns Send button green and moves on."""
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")

        # Floating Waiting-on-agent HUD card and sending loading toasts are gone
        self.assertNotIn('id="waiting-hud"', html)
        self.assertNotIn("function renderWaitingHud()", js)
        self.assertNotIn(".waiting-hud", css)
        self.assertNotIn("tone: 'sending'", js)

        # Pick click pins bubble + prompt + fromPick flag and advances immediately with centered "Sent" toast
        self.assertIn("pinnedExpSendFromPick = true;", js)
        self.assertIn("closedPickBubbleUntil.set(excludeId, Date.now() + 90000);", js)
        self.assertIn("const nextWarmestReady = findNextReadyChatBubble(excludeId, { preferWarmest: true });", js)
        self.assertIn("closeDrawer();", js)
        self.assertIn("showToast('Sent', { center: true, tone: 'sent', hideDot: true", js)
        self.assertIn("tone: 'error'", js)

        # Typed prompt turns Send button green (.is-sent-pill) and then advances via advanceAfterChatSend
        self.assertIn("activeTypedSendByBubble.set(b.id,", js)
        self.assertIn("sendBtn.classList.add('is-sent-pill'", js)
        self.assertIn("advanceAfterChatSend(b.id);", js)

        # SSE chat_spotlight must not reopen the pick-dismissed pane while the agent is still working
        self.assertIn("closedAfterPick: fromPromptPick", js)
        self.assertIn("if (closedAfterPick && (!drawer || !drawer.classList.contains('open') || !selectedId))", js)

        # Centered toast styles + reduced-motion fallback
        self.assertIn("#toast.is-center", css)
        self.assertIn("html.panel-left #toast.is-center", css)
        self.assertIn(".toast-dot.toast-tone-sent", css)
        self.assertIn(".toast-dot.toast-tone-error", css)

    def test_no_spark_or_live_repo_md_bigger_composer_and_distinct_rotating_autocomplete(self):
        """Remove Live Repo MD footer + Spark toolbar/footer controls, enlarge chat composer, and rotate 4 distinct categories across Prompt Picks (3) + Autocomplete (1)."""
        import json as _json
        import subprocess
        from mindboard import ai_engine

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")

        # 1. Dead Spark & Live Repo .MD chrome completely removed
        self.assertNotIn('id="btn-new"', html)
        self.assertNotIn('+ Spark', html)
        self.assertNotIn('id="btn-branch"', html)
        self.assertNotIn('>N</span> spark', html)
        self.assertNotIn('live repo .md', js)
        self.assertNotIn('+ Pin spark', js)

        # 2. Enlarged multi-line chat composer
        self.assertIn('<textarea id="ai-prompt-input"', html)
        self.assertIn('min-height: 86px;', css)
        self.assertIn("if (e.key === 'Enter' && !e.shiftKey && !e.isComposing)", js)

        # 3. Backend produces 4 mutually-distinct categories for every turn kind
        for tk in ("shipped_change", "blocked_or_error", "discussion", "closing_opts"):
            fbs = ai_engine._build_grounded_fallbacks(tk, "the larger chat composer")
            self.assertEqual(len(fbs), 4)
            buckets = {ai_engine._prompt_category_bucket(p["label"], p["prompt"]) for p in fbs}
            self.assertEqual(len(buckets), 4, f"Expected 4 distinct buckets for {tk}, got {buckets}")

        # 4. Frontend rotation splits 3 distinct Prompt Picks cards + 1 DIFFERENT category Autocomplete,
        # and rotates autocomplete across categories across turns!
        node_probe = r"""
const fs = require('fs');
const src = fs.readFileSync('web/app.js', 'utf8');
function extractFn(name) {
  const start = src.indexOf('function ' + name + '(');
  if (start < 0) throw new Error('Missing ' + name);
  let depth = 0, i = src.indexOf('{', start);
  for (; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') { depth--; if (depth === 0) return src.slice(start, i + 1); }
  }
  throw new Error('Unbalanced ' + name);
}
const code = [
  'const expPickOrderByKey = new Map();',
  'let expLastLeadingPickCategory = "";',
  'let expLastAutocompleteCategory = "";',
  'const localStorage = { setItem() {} };',
  extractFn('cleanPickDisplayLabel'),
  extractFn('normalizePickCategory'),
  extractFn('buildDistinctPromptPool'),
  extractFn('getOrderedExpPrompts'),
  `
  const sample = [
    { label: 'Check edge cases', prompt: 'Double-check the composer on narrow widths.' },
    { label: 'Not working yet', prompt: 'The composer is not resizing yet, inspect logs.' },
    { label: 'Walk me through', prompt: 'Walk me through how the composer handles Tab autocomplete.' },
    { label: 'Looks good, wrap', prompt: 'The larger composer looks good, wrap up.' },
  ];
  const autoCats = new Set();
  let prevAuto = '';
  for (let t = 0; t < 24; t++) {
    const ordered = getOrderedExpPrompts('s1', { turn_sig: 'turn-' + t, prompts: sample }, null);
    if (ordered.length !== 4) throw new Error('Expected 4 rotated prompts, got ' + ordered.length);
    const auto = ordered[ordered.length - 1];
    const cards = ordered.slice(0, 3);
    const autoCat = normalizePickCategory(auto, 3);
    const cardCats = cards.map((c, idx) => normalizePickCategory(c, idx));
    if (cardCats.includes(autoCat)) throw new Error('Autocomplete collided with Prompt Picks: ' + autoCat);
    if (prevAuto && autoCat === prevAuto) throw new Error('Autocomplete repeated consecutive category: ' + autoCat);
    prevAuto = autoCat;
    autoCats.add(autoCat);
  }
  // Legacy 3-prompt cache also expands to 4 distinct categories so autocomplete never collides with cards
  const leg = getOrderedExpPrompts('s2', { turn_sig: 'leg-1', prompts: sample.slice(0, 3) }, { title: 'Chat composer' });
  if (leg.length !== 4) throw new Error('Expected legacy 3-prompt pool to expand to 4, got ' + leg.length);
  const legAutoCat = normalizePickCategory(leg[3], 3);
  const legCardCats = leg.slice(0, 3).map((c, idx) => normalizePickCategory(c, idx));
  if (legCardCats.includes(legAutoCat)) throw new Error('Legacy autocomplete collided: ' + legAutoCat);
  console.log(JSON.stringify({ ok: true, distinctAutoCatsSeen: autoCats.size }));
  `,
].join('\n');
eval(code);
"""
        proc = subprocess.run(["node", "-e", node_probe], capture_output=True, text=True, cwd=str(WEB_DIR.parent), check=True)
        res = _json.loads(proc.stdout.strip())
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(res["distinctAutoCatsSeen"], 3)

    def test_never_guess_user_did_or_completed_coding_task(self) -> None:
        """On coding tasks (exclusively AI-owned), never guess the founder tried/did/completed the coding task or mark is_done=True."""
        from unittest.mock import patch
        from mindboard import ai_engine

        # 1. Fallback for imperative coding topic_ref NEVER says "I just tried <coding task>"
        fbs = ai_engine._build_grounded_fallbacks(
            "shipped_change",
            "strip punctuation and add thinking orb loader",
        )
        self.assertEqual(len(fbs), 4)
        for p in fbs:
            self.assertNotIn("i just tried strip", p["prompt"].lower())
            self.assertFalse(
                ai_engine._prompt_claims_user_did_coding_task(p["label"], p["prompt"], is_coding_turn=True),
                f"Fallback wrongly claimed user did coding task: {p}",
            )
        not_working = next(p for p in fbs if p["label"] == "Not working yet")
        self.assertIn("The change to strip punctuation and add thinking orb loader", not_working["prompt"])

        # 2. Deterministic guard blocks user-did-coding-task claims while keeping genuine non-coding handoffs untouched
        self.assertTrue(ai_engine._prompt_claims_user_did_coding_task(
            "Not working yet",
            "I just tried strip punctuation and add thinking orb loader and it isn't behaving right yet.",
            is_coding_turn=True,
        ))
        self.assertTrue(ai_engine._prompt_claims_user_did_coding_task(
            "Done — I did it",
            "Done, I finished that step on my end. Keep going with what's next.",
            is_coding_turn=True,
        ))
        self.assertTrue(ai_engine._prompt_claims_user_did_coding_task(
            "Finished",
            "I completed the coding task and updated app.js.",
            is_coding_turn=True,
        ))
        self.assertFalse(ai_engine._prompt_claims_user_did_coding_task(
            "Done — I bought it",
            "Done, I bought it and finished checkout. What should we do next?",
            is_coding_turn=False,
        ))

        # 3. Human-only handoff NEVER false-triggers on coding turns mentioning `git checkout` or checkout code
        self.assertIsNone(ai_engine._detect_human_handoff_turn(
            "Ran `git checkout main` and updated the checkout component in web/app.js.",
            touched=["web/app.js"],
        ))

        # 4. Full pipeline: filters out LLM picks claiming user did/completed coding task AND refuses LLM is_done=True
        coding_reply = (
            "All periods and sentence punctuation are stripped from What Just Changed using stripWhatChangedPunctuation in web/app.js. "
            "The loading state now uses the ThinkingOrb pill wired into web/app.js with styling in web/styles.css."
        )
        bad_coding_llm = {
            "plain_title": "Strip punctuation and add thinking orb loader",
            "plain_where": "Check What Just Changed and the ThinkingOrb loader.",
            "is_done": True,
            "prompts": [
                {"label": "Done — I did it", "prompt": "Done, I finished stripping punctuation and adding the ThinkingOrb loader."},
                {"label": "Not working yet", "prompt": "I just tried strip punctuation and add thinking orb loader and it isn't behaving right yet."},
                {"label": "Walk me through", "prompt": "Walk me through how the punctuation stripper decides what to keep versus remove."},
                {"label": "Check edge cases", "prompt": "Does the thinking orb keep spinning smoothly if What Just Changed takes a long time to load?"},
            ],
        }
        with patch("mindboard.ai_engine.resolve_task_providers", return_value=[("ollama", "qwen3:8b", "")]), \
             patch("mindboard.ai_engine._call_llm_json", return_value=bad_coding_llm), \
             patch("mindboard.ai_engine._load_cache", return_value={}), \
             patch("mindboard.ai_engine._save_cache_entry"):
            out = ai_engine.get_cached_thread_future(
                "test-coding-task-no-user-completion",
                [("strip punctuation and add thinking orb loader", coding_reply)],
                ["web/app.js", "web/styles.css"],
                all_asks=["strip punctuation and add thinking orb loader"],
                raw_title="Strip punctuation and add thinking orb loader",
                repo_name="mindboard",
                force_sync=True,
            )
        self.assertFalse(out["is_done"])
        self.assertEqual(len(out["prompts"]), 4)
        for p in out["prompts"]:
            self.assertNotIn("i just tried strip", p["prompt"].lower())
            self.assertNotIn("done, i finished", p["prompt"].lower())
            self.assertFalse(ai_engine._prompt_claims_user_did_coding_task(p["label"], p["prompt"], is_coding_turn=True))

    def test_walkthrough_prompts_return_high_level_flowchart_echoing_user_words(self) -> None:
        """Walk-me-through picks NEVER say 'walk me through' to the chat AI, ask for an in-chat high-level flowchart, open the IDE chat, and stay out of SpareMonitor's pane."""
        import json as _json
        import subprocess
        from unittest.mock import patch
        from mindboard import ai_engine, server

        # 1. Grounded fallback 'Walk me through' pick NEVER says 'walk me through' or 'under the hood'
        fbs = ai_engine._build_grounded_fallbacks("shipped_change", "the calendar header close")
        wt_pick = next(p for p in fbs if p["label"] == "Walk me through")
        self.assertNotIn("walk me through", wt_pick["prompt"].lower())
        self.assertNotIn("walkthrough", wt_pick["prompt"].lower())
        self.assertNotIn("under the hood", wt_pick["prompt"].lower())
        self.assertIn("flowchart", wt_pick["prompt"].lower())
        self.assertIn("right here in chat", wt_pick["prompt"].lower())
        self.assertIn("here is how i did exactly what you just asked", wt_pick["prompt"].lower())
        self.assertTrue(ai_engine.is_in_chat_walkthrough_prompt(wt_pick["prompt"]))

        # 2. Deterministic polisher rewrites any LLM 'Walk me through' pick that slips 'walk me through' or 'under the hood'
        rewritten = ai_engine._polish_walkthrough_pick_prompt(
            "Walk me through how the calendar header close works under the hood.",
            "the calendar header close",
        )
        self.assertNotIn("walk me through", rewritten.lower())
        self.assertNotIn("under the hood", rewritten.lower())
        self.assertIn("flowchart", rewritten.lower())
        self.assertIn("right here in chat", rewritten.lower())

        # 3. Full get_cached_thread_future pipeline enforces the no-'walk me through' in-chat flowchart rule
        coding_reply = "Updated the calendar header tap-to-close behavior in web/app.js so tapping the top bar closes cleanly."
        llm_with_bad_wt = {
            "plain_title": "Calendar header tap to close",
            "plain_where": "Test tapping the calendar header.",
            "is_done": False,
            "prompts": [
                {"label": "Check edge cases", "prompt": "Double-check whether tapping buttons inside the calendar header still works."},
                {"label": "Not working yet", "prompt": "The update for calendar header tap to close isn't behaving right yet. Can you inspect what's running?"},
                {"label": "Walk me through", "prompt": "Walk me through how the calendar header click handler works under the hood."},
                {"label": "Looks good, wrap", "prompt": "The calendar header tap to close looks good on my end. Go ahead and wrap up."},
            ],
        }
        with patch("mindboard.ai_engine.resolve_task_providers", return_value=[("ollama", "qwen3:8b", "")]), \
             patch("mindboard.ai_engine._call_llm_json", return_value=llm_with_bad_wt), \
             patch("mindboard.ai_engine._load_cache", return_value={}), \
             patch("mindboard.ai_engine._save_cache_entry"):
            out = ai_engine.get_cached_thread_future(
                "test-walkthrough-in-chat-handoff",
                [("make tapping the calendar header close it", coding_reply)],
                ["web/app.js"],
                all_asks=["make tapping the calendar header close it"],
                raw_title="Calendar header tap to close",
                repo_name="mindboard",
                force_sync=True,
            )
        wt_out = next(p for p in out["prompts"] if p["label"] == "Walk me through")
        self.assertNotIn("walk me through", wt_out["prompt"].lower())
        self.assertIn("flowchart", wt_out["prompt"].lower())
        self.assertIn("right here in chat", wt_out["prompt"].lower())

        # 4. Server-side suppression keeps walkthrough replies completely out of SpareMonitor's pane until next normal turn
        server._mark_walkthrough_in_chat("sess-wt-suppress-1", baseline_turns=4, ttl_sec=120.0)
        self.assertTrue(server._is_walkthrough_pane_suppressed("sess-wt-suppress-1", None, turn_num=5))
        # A subsequent normal turn (turn 6 > baseline 4 + 1) clears suppression cleanly
        self.assertFalse(server._is_walkthrough_pane_suppressed("sess-wt-suppress-1", None, turn_num=6))

        # 5. Frontend JS never sends 'walk me through' to chat AI and suppresses SpareMonitor pane for walkthrough handoffs
        node_probe = r"""
const fs = require('fs');
const src = fs.readFileSync('web/app.js', 'utf8');
function extractFn(name) {
  const start = src.indexOf('function ' + name + '(');
  if (start === -1) throw new Error('Missing ' + name);
  let i = src.indexOf('{', start);
  let depth = 0;
  for (; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') {
      depth--;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error('Unclosed ' + name);
}
const code = [
  'const walkthroughInChatSuppressBySession = new Map();',
  'const walkthroughInChatSuppressByBubble = new Map();',
  extractFn('isWalkthroughInChatPrompt'),
  extractFn('formatInChatWalkthroughDispatchPrompt'),
  extractFn('markWalkthroughInChatSuppressed'),
  extractFn('clearWalkthroughPaneSuppression'),
  extractFn('isWalkthroughPaneSuppressed'),
  `
  if (!isWalkthroughInChatPrompt('Show me a simple visual flowchart right here in chat of how you handled calendar close.', 'explain_walkthrough')) {
    throw new Error('Should detect walkthrough handoff');
  }
  if (isWalkthroughInChatPrompt('Fix the border color', 'adjust_refine')) {
    throw new Error('False positive on normal ask');
  }
  const formatted = formatInChatWalkthroughDispatchPrompt('Walk me through how you handled calendar close under the hood', 'Calendar close');
  if (/walk\s+me\s+through|walkthrough|under\s+the\s+hood/i.test(formatted)) {
    throw new Error('Dispatched prompt must NEVER say walk me through: ' + formatted);
  }
  if (!/flowchart/i.test(formatted) || !/right here in chat/i.test(formatted)) {
    throw new Error('Dispatched prompt must ask for flowchart right in chat: ' + formatted);
  }
  markWalkthroughInChatSuppressed('chat-abc123', 'sess-abc123', 3);
  if (!isWalkthroughPaneSuppressed('chat-abc123', 'sess-abc123', 4)) {
    throw new Error('Pane must be suppressed for walkthrough reply turn');
  }
  if (isWalkthroughPaneSuppressed('chat-abc123', 'sess-abc123', 5)) {
    throw new Error('Suppression must auto-clear on subsequent normal turn');
  }
  console.log(JSON.stringify({ ok: true }));
  `,
].join('\n');
eval(code);
"""
        proc = subprocess.run(["node", "-e", node_probe], capture_output=True, text=True, cwd=str(WEB_DIR.parent), check=True)
        res = _json.loads(proc.stdout.strip())
        self.assertTrue(res["ok"])
        self.assertNotIn("renderWalkthroughFlowchartHtml", (WEB_DIR / "app.js").read_text(encoding="utf-8"))
        self.assertIn("open_chat_in_env: true", (WEB_DIR / "app.js").read_text(encoding="utf-8"))

    def test_jump_to_editor_button_beside_done_with_chat_and_focus_endpoint(self) -> None:
        """Right-pane header shows 'Jump to -> [Logo] [Editor]' right beside 'Done with chat' and calls /api/focus-chat."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from mindboard import dispatch

        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        srv = (WEB_DIR.parent / "mindboard" / "server.py").read_text(encoding="utf-8")

        # 1. Button sits directly to the LEFT of #btn-done-chat with PNG logo + hover wiggle + matched pill CSS
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        done_idx = html.index('id="btn-done-chat"')
        jump_idx = html.index('id="btn-jump-editor"')
        self.assertLess(jump_idx, done_idx)
        self.assertLess(done_idx - jump_idx, 500)
        self.assertIn(">jump to</span>", html)
        self.assertNotIn("jump to →", html.lower())
        self.assertIn('id="btn-jump-editor-logo"', html)
        self.assertNotIn('id="btn-jump-editor-name"', html)
        self.assertIn("/api/focus-chat", js)
        self.assertIn("/logos/antigravity.png", js)
        self.assertIn("drawer-jump-png", js)
        self.assertIn("@keyframes drawerJumpLogoWiggle", css)
        self.assertIn('if parsed.path == "/api/focus-chat":', srv)

        # 2. focus_chat_in_editor switches to the exact conversation via AX autoFlag='2' (no paste/send) and activates app
        ax_calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            ax_calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="SWITCH_VERIFIED:https://antigravity/c/conv-jump-123\n", stderr="")

        with patch("mindboard.dispatch._ensure_ax_dispatch_binary", return_value=Path("/tmp/fake_ax_bin")), \
             patch("mindboard.dispatch._lookup_antigravity_conversation_meta", return_value=("My Active Chat", "proj-1")), \
             patch("mindboard.dispatch.subprocess.run", side_effect=fake_run), \
             patch("mindboard.dispatch._activate_macos_app", return_value=True) as mock_act:
            out = dispatch.focus_chat_in_editor(
                agent="antigravity",
                session_id="conv-jump-123",
                chat_title="My Active Chat",
                repo_root="/Users/dev/repos/sparemonitor",
            )
        self.assertTrue(out["ok"])
        self.assertTrue(out["switched"])
        self.assertFalse(out["needs_accessibility"])
        self.assertEqual(out["mode"], "switched_chat")
        self.assertEqual(out["display_name"], "Antigravity")
        self.assertEqual(ax_calls[0][7], "2")
        mock_act.assert_called_once_with("Antigravity")

        # 2b. Missing Accessibility trust must surface needs_accessibility=True (never silently pretend it switched)
        with patch("mindboard.dispatch._ensure_ax_dispatch_binary", return_value=Path("/tmp/fake_ax_bin")), \
             patch("mindboard.dispatch._lookup_antigravity_conversation_meta", return_value=("X Profile Picture Rebrand", "outside-of-project")), \
             patch("mindboard.dispatch.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="AX_FALLBACK:NOT_TRUSTED\n", stderr="")), \
             patch("mindboard.dispatch._activate_macos_app", return_value=True):
            out_not_trusted = dispatch.focus_chat_in_editor(
                agent="antigravity",
                session_id="fe5f49ba-993",
                chat_title="X Profile Picture Rebrand",
            )
        self.assertTrue(out_not_trusted["ok"])
        self.assertFalse(out_not_trusted["switched"])
        self.assertTrue(out_not_trusted["needs_accessibility"])
        self.assertEqual(out_not_trusted["mode"], "focused_app")
        self.assertIn("Accessibility", out_not_trusted["reply"])
        self.assertIn("out.needs_accessibility", js)
        self.assertIn("requestAccessibility", js)

        # 2c. Unfound chat reports focused_app without needs_accessibility and Swift helper supports projectId + Search Conversations
        with patch("mindboard.dispatch._ensure_ax_dispatch_binary", return_value=Path("/tmp/fake_ax_bin")), \
             patch("mindboard.dispatch._lookup_antigravity_conversation_meta", return_value=("Hidden Chat", "outside-of-project")), \
             patch("mindboard.dispatch.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="NEEDS_CHAT_SELECT\n", stderr="")), \
             patch("mindboard.dispatch._activate_macos_app", return_value=True):
            out_unfound = dispatch.focus_chat_in_editor(
                agent="antigravity",
                session_id="conv-hidden-1",
                chat_title="Hidden Chat",
            )
        self.assertTrue(out_unfound["ok"])
        self.assertFalse(out_unfound["switched"])
        self.assertFalse(out_unfound["needs_accessibility"])
        self.assertIn("couldn't auto-select", out_unfound["reply"])
        self.assertIn("projectFolderBtn", dispatch._SWIFT_AX_DISPATCH_SRC)
        self.assertIn("searchConvBtn", dispatch._SWIFT_AX_DISPATCH_SRC)
        self.assertIn("search conversations", dispatch._SWIFT_AX_DISPATCH_SRC)
        # Regression guards for silent Chromium AXPress no-ops, shallow chrome scan, and debounced modal search
        self.assertIn("usedMouseToggle = true", dispatch._SWIFT_AX_DISPATCH_SRC)
        self.assertIn("func walkChrome(", dispatch._SWIFT_AX_DISPATCH_SRC)
        self.assertIn("hitFromSearchModal = true", dispatch._SWIFT_AX_DISPATCH_SRC)
        self.assertIn("abs(r1.minY - r2.minY) < 2.0", dispatch._SWIFT_AX_DISPATCH_SRC)

        # 2d. Dev checkout prefers source-hashed cached binary over stale /Applications/SpareMonitor.app binary
        import hashlib
        import tempfile
        with tempfile.TemporaryDirectory() as tmp_cache:
            src_hash = hashlib.sha256(dispatch._SWIFT_AX_DISPATCH_SRC.encode("utf-8")).hexdigest()[:10]
            cached_bin = Path(tmp_cache) / f"ax_dispatch_{src_hash}"
            cached_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            cached_bin.chmod(0o755)
            with patch.object(dispatch, "_AX_BIN_CACHE_DIR", Path(tmp_cache)), \
                 patch.object(dispatch, "_find_precompiled_ax_dispatch_binary", side_effect=lambda include_installed_apps=True: Path("/Applications/SpareMonitor.app/Contents/MacOS/SpareMonitorAXDispatch") if include_installed_apps else None):
                resolved = dispatch._ensure_ax_dispatch_binary()
            self.assertEqual(resolved, cached_bin)
            # Inside an installed .app bundle, sibling binary still wins without swiftc
            bundle_bin = Path("/Applications/SpareMonitor.app/Contents/MacOS/SpareMonitorAXDispatch")
            with patch.object(dispatch, "_AX_BIN_CACHE_DIR", Path(tmp_cache)), \
                 patch.object(dispatch, "_find_precompiled_ax_dispatch_binary", return_value=bundle_bin):
                resolved_bundled = dispatch._ensure_ax_dispatch_binary()
            self.assertEqual(resolved_bundled, bundle_bin)

        # 3. Claude Code jumps cleanly to the running CLI host app
        with patch("mindboard.dispatch._pick_running_cli_host_app", return_value="Ghostty"), \
             patch("mindboard.dispatch._activate_macos_app", return_value=True) as mock_cli_act:
            out_cli = dispatch.focus_chat_in_editor(agent="claude", session_id="claude-sess-1")
        self.assertTrue(out_cli["ok"])
        self.assertEqual(out_cli["mode"], "focused_cli_host")
        self.assertEqual(out_cli["display_name"], "Claude Code")
        mock_cli_act.assert_called_once_with("Ghostty")

    def test_discover_recent_repos_and_universe_recency_ranking(self) -> None:
        import os
        import tempfile
        import time
        from mindboard.context import discover_recent_repos

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repos_dir = root / "repos"
            repos_dir.mkdir()
            now = time.time()

            # 1. Real git repo (older)
            r_old = repos_dir / "alpha-old"
            (r_old / ".git").mkdir(parents=True)
            (r_old / "README.md").write_text("# Alpha Old\n", encoding="utf-8")
            os.utime(r_old / "README.md", (now - 3600 * 10, now - 3600 * 10))
            os.utime(r_old / ".git", (now - 3600 * 10, now - 3600 * 10))
            os.utime(r_old, (now - 3600 * 10, now - 3600 * 10))

            # 2. Non-git project folder with CLAUDE.md + recent doc edit (freshest)
            r_fresh = repos_dir / "beta-fresh"
            r_fresh.mkdir()
            (r_fresh / "CLAUDE.md").write_text("# Beta Fresh\n", encoding="utf-8")
            (r_fresh / "notes.md").write_text("# Fresh Note\n", encoding="utf-8")
            os.utime(r_fresh / "notes.md", (now - 60, now - 60))
            os.utime(r_fresh, (now - 60, now - 60))

            # 3. Dump folder with only a zip file (NO project markers -> must be skipped)
            r_dump = repos_dir / "chatgptdata"
            r_dump.mkdir()
            (r_dump / "dataexport.zip").write_text("zip", encoding="utf-8")

            # 4. Worktree container dir (must be skipped)
            r_wt = repos_dir / "melo-worktrees"
            (r_wt / ".git").mkdir(parents=True)

            # 5. Stale repo (>14 days old -> must be skipped by default max_age)
            r_stale = repos_dir / "gamma-stale"
            (r_stale / ".git").mkdir(parents=True)
            (r_stale / "README.md").write_text("# Stale\n", encoding="utf-8")
            stale_ts = now - 30 * 86400
            os.utime(r_stale / "README.md", (stale_ts, stale_ts))
            os.utime(r_stale / ".git", (stale_ts, stale_ts))
            os.utime(r_stale, (stale_ts, stale_ts))

            found = discover_recent_repos(search_dirs=[repos_dir], use_cache=False)
            found_names = [Path(p).name for p, _ in found]
            self.assertEqual(found_names, ["beta-fresh", "alpha-old"])

            # Universe board ranks recently touched repos by real filesystem recency (rightmost = freshest)
            uni = build_universe_board(
                [str(r_old), str(r_fresh)],
                agy_brain_dir=root / "no-agy",
                claude_projects_dir=root / "no-claude",
            )
            cluster_ids = [c["id"] for c in uni["clusters"]]
            self.assertEqual(cluster_ids, ["proj-alpha-old", "proj-beta-fresh"])

    def test_browser_right_toolbars_shrink_responsively(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

        for marker in (
            'id="web-head-tools"',
            'id="web-nav-actions"',
            'class="web-chrome-person-ico"',
            'id="web-agent-mode-full"',
            'id="web-agent-mode-short"',
            'id="web-agent-seg"',
            'data-web-agent-mode="auto"',
            'id="chk-web-copilot"',
            'id="chk-web-confirm-destructive"',
        ):
            self.assertIn(marker, html)
        self.assertNotIn('id="web-chrome-btn-acct"', html)
        self.assertNotIn('id="web-chrome-btn-label"', html)

        for marker in (
            "container: web-browser / inline-size;",
            "@container web-browser (max-width: 780px)",
            "@container web-browser (max-width: 650px)",
            "@container web-browser (max-width: 560px)",
            "@container web-browser (max-width: 440px)",
            ".web-head-tools {",
            ".web-nav-actions {",
            ".web-chrome-btn.synced",
            ".web-chrome-btn.no-profile",
        ):
            self.assertIn(marker, css)
        self.assertNotIn(".web-agent-pill.local-rw", css)

        self.assertIn("function wireBrowserToolbarScroller(", js)
        self.assertIn("wireBrowserToolbarScroller(document.getElementById('web-head-tools'));", js)
        self.assertIn("wireBrowserToolbarScroller(document.getElementById('web-nav-actions'));", js)
        self.assertIn("btnWebChrome.classList.toggle('no-profile', noProfile);", js)
        self.assertIn("const showExternalToggle = !localTab && !isBlank;", js)
        self.assertNotIn("'Local R/W'", js)

    def test_opening_settings_collapses_browser(self):
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("function collapseBrowserForSettings()", js)
        self.assertIn("closeWebBrowser({ keepPreviewAutoOpen: true });", js)
        self.assertIn("function openSettingsOnTab(tab) {\n    if (!settingsPop) return;\n    collapseBrowserForSettings();", js)
        self.assertIn("if (isSettingsPanelOpenNow()) {\n      collapseBrowserForSettings();", js)
        self.assertIn("if (isSettingsPanelOpenNow()) return;", js)
        self.assertIn("if (isSettingsPanelOpenNow()) {\n      closeSettingsModal();\n    }", js)

    def test_collapsing_right_pane_keeps_expanded_browser_in_place(self):
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        self.assertIn("let webDrawerCollapseHold = null;", js)
        self.assertIn("webDrawerCollapseHold = {", js)
        self.assertIn("if (drawer && drawer.classList.contains('open')) {\n      webDrawerCollapseHold = null;\n    }", js)
        self.assertIn("effRight = Math.min(zone.right, Math.max(hold.right, effLeft + baseMinW));", js)
        self.assertIn("effLeft = Math.max(zone.left, Math.min(hold.left, effRight - baseMinW));", js)

    def test_working_pill_removes_dot_and_distinguishes_thinking_from_typing(self):
        import time
        from mindboard.context import ChatExchange, ChatSession, _resolve_working_phase, _session_digest_payload

        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        self.assertNotIn("working-dot", js)
        self.assertNotIn(".working-dot", css)
        self.assertNotIn("'is typing…'", js)
        self.assertNotIn("'is thinking…'", js)
        self.assertIn(
            '<span class="chat-working-pill" aria-label="Waiting on ${escapeHtml(agLabel)}…"><span>Waiting on</span><span class="chat-working-agent">${agWorkingLogo}<span class="chat-working-ellipsis" aria-hidden="true">…</span></span></span>',
            js,
        )

        # Idle session -> empty phase
        self.assertEqual(_resolve_working_phase(False, wip_note="Drafting"), "")
        # Active turn before any visible agent output -> thinking
        self.assertEqual(_resolve_working_phase(True, wip_note="", latest_reply=""), "thinking")
        # Turn 2 client_reply_pending before transcript flushes -> thinking even if prior turn had reply
        self.assertEqual(
            _resolve_working_phase(True, wip_note="Old wip", latest_reply="Old reply", client_reply_pending=True),
            "thinking",
        )
        # Active turn once agent emits visible wip text -> typing
        self.assertEqual(_resolve_working_phase(True, wip_note="Inspecting web/app.js now", latest_reply=""), "typing")

        now = time.time()
        thinking_sess = ChatSession(
            session_id="sess-thinking-1",
            source="antigravity",
            path=Path("/tmp/sess-thinking-1.jsonl"),
            mtime=now,
            repo_root="/tmp/demo",
            user_messages=["fix the working pill"],
            exchanges=[ChatExchange(turn=1, ask="fix the working pill")],
            decisions=[],
            touched_files=[],
            engine_running=True,
        )
        digest_thinking, _ = _session_digest_payload(thinking_sess, enable_ai=False)
        self.assertTrue(digest_thinking["is_working"])
        self.assertEqual(digest_thinking["working_phase"], "thinking")

        typing_sess = ChatSession(
            session_id="sess-typing-1",
            source="antigravity",
            path=Path("/tmp/sess-typing-1.jsonl"),
            mtime=now,
            repo_root="/tmp/demo",
            user_messages=["fix the working pill"],
            exchanges=[ChatExchange(turn=1, ask="fix the working pill", wip_note="Updating renderChatLens in web/app.js")],
            decisions=[],
            touched_files=[],
            engine_running=True,
        )
        digest_typing, _ = _session_digest_payload(typing_sess, enable_ai=False)
        self.assertTrue(digest_typing["is_working"])
        self.assertEqual(digest_typing["working_phase"], "typing")

    def test_browser_popout_smooth_expand_shrink_and_inline_topbar_scaling(self):
        root = Path(__file__).resolve().parent.parent
        css = (root / "web" / "styles.css").read_text(encoding="utf-8")
        js = (root / "web" / "app.js").read_text(encoding="utf-8")

        # Browser popout expands and shrinks smoothly from dynamic chip-anchored transform-origin
        self.assertIn("--web-pop-origin-x", css)
        self.assertIn("--web-pop-origin-y", css)
        self.assertIn("transform: translate3d(0, 0, 0) scale(0.24);", css)
        self.assertIn("transform: translate3d(0, 0, 0) scale(1);", css)
        self.assertIn(".web-browser-popout.no-pop-anim", css)

        # Topbar shrinks proportionally inline so all controls fit alongside the expanded browser
        self.assertIn("transform: scale(var(--topbar-inline-scale, 1));", css)
        self.assertIn(".topbar.is-inline-compact", css)
        self.assertIn("transform: scale(calc(1 / var(--topbar-inline-scale, 1)));", css)

        # JS computes unscaled topbar width, aligns expanded browser at top: 16px, and coordinates native reveal
        self.assertIn("function getWebBrowserLayoutRect()", js)
        self.assertIn("function measureTopbarUnscaledWidth(", js)
        self.assertIn("function updateWebPopoutTransformOrigin(", js)
        self.assertIn("allowInlineShrink: true", js)
        self.assertIn("webOpenAnimating = true;", js)
        self.assertIn("topbarEl.style.setProperty('--topbar-inline-scale', String(fitScale));", js)

        # Minimized browser pill matches existing toolbar height, scale, and pill chrome
        self.assertIn("height: calc(var(--toolbar-h, 48px) * var(--topbar-inline-scale, 1)) !important;", css)
        self.assertIn("--bs: calc(var(--toolbar-scale, 1) * var(--topbar-inline-scale, 1));", css)

        # Right pane keeps single-row header across icon/ultra tiers and auto-widens into spare space left of minimized browser
        self.assertIn("--drawer-auto-min-w", css)
        self.assertIn("function computeDrawerAutoInlineMinWidth(", js)
        self.assertIn("else if (availW >= cache.inlineIconW + pad)", js)
        self.assertIn("else if (availW >= cache.inlineUltraW + pad)", js)

        # Regression guard: boot-time vars must be declared before refreshBriefRailBounds/applyPanelSide (no boot TDZ)
        self.assertLess(js.index("let toolbarScalePref ="), js.index("function refreshBriefRailBounds()"))
        self.assertLess(js.index("let toolbarScalePref ="), js.index("applyPanelSide(panelSide);"))
        self.assertLess(js.index("let drawerUserPinnedWidth ="), js.index("applyPanelSide(panelSide);"))
        self.assertLess(js.index("let lastDrawerAutoMinW ="), js.index("applyPanelSide(panelSide);"))

        # Regression guard: closeDrawer must not reference undefined `reason` or clear lastOpenedId before reopen check
        close_fn_start = js.index("function closeDrawer() {")
        close_fn_end = js.index("\n  if (reopenBtn) {", close_fn_start)
        close_fn_src = js[close_fn_start:close_fn_end]
        self.assertNotIn("String(reason", close_fn_src)
        self.assertIn("setDrawerAutoMinWidth(0)", close_fn_src)

        # Reopen eye button stays crisp white (not crimson presence red) and drawer slides off smoothly on GPU
        reopen_start = css.index(".reopen-peek-btn {")
        reopen_end = css.index(".reopen-peek-btn:focus-visible", reopen_start)
        reopen_css = css[reopen_start:reopen_end]
        self.assertNotIn("--presence-fill", reopen_css)
        self.assertIn("background: #ffffff;", reopen_css)
        self.assertIn("transform: translate3d(calc(100% + 28px), 0, 0);", css)

        # Corridor notification popup moves strictly to the left of the open/moved browser
        self.assertIn("function syncColdChatPopupPosition(browserBounds = null)", js)
        self.assertIn("slotRight = Math.round(bLeft - 12);", js)
        self.assertIn("syncColdChatPopupPosition(outBounds)", js)

        # Lightbox image click zooms in (never closes/disappears) and inline chat markdown images wire zoom
        self.assertNotIn("if (lbState.scale <= 1.01) closeImageLightbox();", js)
        self.assertIn("zoomLbAt(2.4, e.clientX, e.clientY, { animate: true });", js)
        self.assertIn("img.dataset.zoomWired = '1';", js)

        # Regression guard: ResizeObserver must never mutate --drawer-auto-min-w (breaks resize feedback loop)
        self.assertIn("syncDrawerZoomLayout({ allowAutoResize: false });", js)
        self.assertIn("if (allowAutoResize) {", js)

        # Regression guard: explicitly selecting a bubble (or controller cue) undismisses stale dismissed_threads entries
        # via POST /api/threads/dismiss (never via PATCH /api/preferences which used to re-merge removed keys)
        undismiss_start = js.index("function undismissClientThread(")
        undismiss_end = js.index("function isClientThreadDismissed(", undismiss_start)
        undismiss_src = js[undismiss_start:undismiss_end]
        self.assertIn("fetch('/api/threads/dismiss'", undismiss_src)
        self.assertIn("dismissed: false", undismiss_src)
        self.assertNotIn("savePreferencesPatch({ dismissed_threads", undismiss_src)
        self.assertIn("undismissClientThread(n.data, { persist: true });", js)

    def test_preferences_update_replaces_dismissed_threads_without_resurrecting_deleted_keys(self) -> None:
        import tempfile
        from mindboard.prefs import PreferencesStore

        with tempfile.TemporaryDirectory() as tmp:
            ps = PreferencesStore(Path(tmp) / "prefs.json")
            ps.set_thread_dismissed(["chat-stripe-checkout", "demo-kestrel-stripe-checkout"], True, mtime=1797464435.0)
            ps.set_thread_dismissed(["chat-keep"], True, mtime=1797464400.0)
            updated = ps.update({"dismissed_threads": {"chat-keep": 1797464400.0}})
            dt = updated.get("dismissed_threads") or {}
            self.assertNotIn("chat-stripe-checkout", dt)
            self.assertNotIn("demo-kestrel-stripe-checkout", dt)
            self.assertIn("chat-keep", dt)

    def test_live_multi_repo_pop_respects_screen_space_and_smooth_reframes(self) -> None:
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        # 1. Multi-cluster formation must compare viewport-fitted layouts instead of hardcoding 1360/1480 wide floors
        form_start = js.index("function computeFormationLayout(")
        form_end = js.index("function buildLooseStringPath(", form_start)
        form_src = js[form_start:form_end]
        self.assertIn("fitScore(", form_src)
        self.assertNotIn("Math.max(1480,", form_src)
        self.assertNotIn("Math.max(1360,", form_src)

        # 2. syncBoard must smoothly glide existing clusters on cluster-set changes & smoothly reframe off-screen pops
        sync_start = js.index("function syncBoard(")
        sync_end = js.index("function isNoisyConnectorLabel(", sync_start)
        sync_src = js[sync_start:sync_end]
        self.assertIn("clusterSetChanged", sync_src)
        self.assertIn("fitAll({ smooth: true });", sync_src)

        # 3. fitAll must support smooth critically-damped camera glide via camGoal
        fit_start = js.index("function fitAll(")
        fit_end = js.index("function parseMediaTargetFromUrl(", fit_start)
        fit_src = js[fit_start:fit_end]
        self.assertIn("const smooth = Boolean(opts && opts.smooth === true);", fit_src)
        self.assertIn("camGoal = { x: targetX, y: targetY, scale: targetScale, live: false };", fit_src)


if __name__ == "__main__":
    unittest.main()
