"""Regression tests preventing right-pane media/iframe reload storms & RAM retention."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request
from pathlib import Path

from mindboard.ai_engine import _call_ollama
from mindboard.context import ChatExchange, ChatSession, _resolve_session_test_url, compute_session_future_sync
from mindboard.server import make_server

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_JS = REPO_ROOT / "web" / "app.js"
AI_ENGINE_PY = REPO_ROOT / "mindboard" / "ai_engine.py"
SWIFT_APP = REPO_ROOT / "macos" / "MindboardApp.swift"


class TestRamLeakPrevention(unittest.TestCase):
    def test_session_test_url_matches_across_briefing_and_thread_future(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td).resolve() / "demo-app"
            site_dir = repo_dir / "site"
            site_dir.mkdir(parents=True)
            html_file = site_dir / "index.html"
            html_file.write_text("<!doctype html><html><body><h1>Demo</h1></body></html>" + (" " * 300), encoding="utf-8")

            sess = ChatSession(
                session_id="sess-html-sync",
                source="claude",
                path=repo_dir / "session.jsonl",
                mtime=html_file.stat().st_mtime + 1.0,
                repo_root=str(repo_dir),
                touched_files=[str(html_file)],
                edited_files=[str(html_file)],
                touched_media=[str(html_file)],
                reply_media=[str(html_file)],
                user_messages=["Update the hero copy on site/index.html"],
                exchanges=[
                    ChatExchange(
                        turn=1,
                        ask="Update the hero copy on site/index.html",
                        outcome="Updated hero copy on site/index.html and verified layout.",
                        raw_reply="Updated hero copy on site/index.html and verified layout.",
                    )
                ],
                native_title="Landing Page Polish",
            )
            briefing_url = _resolve_session_test_url(sess)
            self.assertEqual(briefing_url, "/preview-file/demo-app/site/index.html")

            fake_turn_brief = {
                "headline": "Updated landing page",
                "what_happened": "Updated hero copy.",
                "bullets": ["Hero updated"],
                "decision": "",
                "ready": True,
                "is_stale": False,
            }
            fake_future = {
                "session_id": "sess-html-sync",
                "plain_title": "Landing Page Polish",
                "title_ready": True,
                "plain_where": "",
                "is_done": False,
                "prompts": [],
                "ready": True,
                "is_stale": False,
                "source_turns": 1,
                "source_mtime": sess.mtime,
                "provider": "test",
            }
            with (
                mock.patch("mindboard.context.discover_recent_chats", return_value=[sess]),
                mock.patch("mindboard.context.get_cached_thread_title", return_value={"title": "Landing Page Polish", "ready": True}),
                mock.patch("mindboard.context.synthesize_active_turn_fused", return_value=(fake_turn_brief, fake_future)),
            ):
                fut = compute_session_future_sync("sess-html-sync")
            self.assertTrue(fut.get("ok"))
            self.assertEqual(fut["latest_turn"]["test_url"], briefing_url)

    def test_versioned_media_returns_cacheable_etag_and_304(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            boards_dir = base / "boards"
            web_dir = base / "web"
            repo_dir = base / "workspace"
            boards_dir.mkdir()
            web_dir.mkdir()
            repo_dir.mkdir()
            (web_dir / "index.html").write_text("<html></html>", encoding="utf-8")
            clip = repo_dir / "clip.mp4"
            clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + (b"x" * 256))

            srv, store, _hub, stop_event = make_server(
                "127.0.0.1",
                0,
                boards_dir=boards_dir,
                web_dir=web_dir,
                enable_live_context=False,
                require_token=False,
            )
            store.write_board(
                "media-test",
                {
                    "id": "media-test",
                    "name": "Media Test",
                    "workspace_root": str(repo_dir),
                    "bubbles": [],
                    "edges": [],
                },
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                url = f"http://127.0.0.1:{port}/api/media?path=clip.mp4&root={repo_dir}&v=12345"
                with opener.open(url, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    etag = resp.headers.get("ETag")
                    cache_ctrl = resp.headers.get("Cache-Control")
                    body = resp.read()
                self.assertTrue(etag)
                self.assertEqual(cache_ctrl, "private, max-age=3600")
                self.assertEqual(len(body), clip.stat().st_size)

                req_304 = urllib.request.Request(url, headers={"If-None-Match": etag})
                try:
                    opener.open(req_304, timeout=3)
                    self.fail("Expected 304 Not Modified")
                except urllib.error.HTTPError as err:
                    self.assertEqual(err.code, 304)
            finally:
                stop_event.set()
                srv.shutdown()
                srv.server_close()

    def test_frontend_preserves_visual_host_and_avoids_strip_video_decoders(self) -> None:
        src = APP_JS.read_text(encoding="utf-8")
        # Persistent visual host prevents iframe/video teardown when chat cards update
        self.assertIn('class="chat-visual-host"', src)
        self.assertIn('class="chat-cards-host"', src)
        self.assertIn("existingVisualHost.dataset.visualHostSig === visualHostSig", src)

        # Strip thumbnails must NOT instantiate <video> tags inside .visual-thumb-video-wrap
        self.assertNotIn('<span class="visual-thumb-video-wrap"><video', src)

        # TDZ regression guard: doc_spotlight and doc_updated declare bid before targetBubbleEarly
        for event_name in ("doc_spotlight", "doc_updated"):
            idx = src.index(f"es.addEventListener('{event_name}'")
            snippet = src[idx : idx + 320]
            self.assertLess(
                snippet.index("const bid ="),
                snippet.index("const targetBubbleEarly ="),
                f"{event_name} must declare bid before referencing it in targetBubbleEarly",
            )

    def test_ollama_keep_alive_is_short_and_swift_teardown_present(self) -> None:
        ai_src = AI_ENGINE_PY.read_text(encoding="utf-8")
        self.assertNotIn('"keep_alive": "30m"', ai_src)
        self.assertGreaterEqual(ai_src.count('"keep_alive": "2m"'), 2)
        self.assertTrue(callable(_call_ollama))

        swift_src = SWIFT_APP.read_text(encoding="utf-8")
        self.assertIn("func teardownDetachedWebView(", swift_src)
        self.assertIn("func hibernateInactiveBackgroundTabs()", swift_src)
        self.assertIn("func syncBackgroundActivityAssertion()", swift_src)


if __name__ == "__main__":
    unittest.main()
