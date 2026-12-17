"""Regression tests ensuring Active Threads titles match the Right Pane header 1:1."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from mindboard.context import build_overnight_briefing, build_universe_board


class TestActiveThreadHeaderSync(unittest.TestCase):
    def test_active_thread_title_matches_right_pane_header(self) -> None:
        """Active Threads rail and Right Pane header must always share the exact same title."""
        with TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "demo"
            repo.mkdir()
            (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
            agy = root / "brain"
            u_log = agy / "conv-sync-1" / ".system_generated" / "logs"
            u_log.mkdir(parents=True)
            (u_log / "transcript.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "source": "USER_EXPLICIT",
                                "type": "USER_INPUT",
                                "content": f"<USER_REQUEST>\nFix dark mode fire icon in {repo}\n</USER_REQUEST>",
                            }
                        ),
                        json.dumps(
                            {
                                "source": "MODEL",
                                "type": "PLANNER_RESPONSE",
                                "content": "Updated AppIcon to auto-flip in Dark Mode.\n- Added NSAppearance observer.",
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            board = build_universe_board(
                [str(repo)],
                agy_brain_dir=agy,
                claude_projects_dir=root / "claude",
                enable_ai=False,
            )
            with mock.patch("mindboard.context.discover_recent_chats", return_value=[]):
                brief = build_overnight_briefing(
                    [str(repo)],
                    universe_board=board,
                    enable_ai=False,
                    trigger_ai_async=False,
                )
            chat_bubble = next(b for b in board["bubbles"] if b["category"] == "chat")
            active_thread = next(t for t in brief["unfinished_threads"] if t["bubble_id"] == chat_bubble["id"])
            rail_title = (active_thread.get("plain_title") or active_thread.get("title") or "").strip()
            pane_title = (
                (chat_bubble.get("chat_digest", {}).get("exp_future") or {}).get("plain_title")
                or chat_bubble.get("chat_digest", {}).get("thread_title")
                or chat_bubble.get("full_title")
                or chat_bubble.get("title")
                or ""
            ).strip()
            self.assertEqual(rail_title, pane_title)

        app_js = (Path(__file__).resolve().parent.parent / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function resolveActiveThreadTitle(", app_js)
        # Ensure syncChatDrawerHeader never overwrites #d-title with cleanDecision
        header_fn = app_js.split("function syncChatDrawerHeader(", 1)[1].split("function renderChatLens(", 1)[0]
        self.assertNotIn("renderInlineMd(cleanDecision", header_fn)
        self.assertIn("renderInlineMd(cleanThreadTitle", header_fn)


if __name__ == "__main__":
    unittest.main()
