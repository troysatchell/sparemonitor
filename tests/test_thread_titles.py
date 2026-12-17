"""Regression tests ensuring chat thread titles NEVER fall back to raw conversational user prompts."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mindboard.ai_engine import (
    _resolve_clean_plain_title,
    distill_prompt_to_topic_title,
    get_cached_thread_title,
    looks_like_raw_prompt_title,
)
from mindboard.context import (
    ChatExchange,
    ChatSession,
    _read_antigravity_run_states,
    _session_digest_payload,
)


class TestSmartThreadTitles(unittest.TestCase):
    def test_detects_raw_prompt_titles_and_accepts_clean_topics(self) -> None:
        raw_bad = [
            "If i decide i want to skip i should…",
            "I want a new pop up up to remind me…",
            "these titles are dogshit useless…",
            "The next prompt picks needs to do the same…",
            "okay me sending this message should pop up…",
            "Can you fix the sidebar padding?",
            "Make it the white adn black one",
        ]
        for bad in raw_bad:
            self.assertTrue(
                looks_like_raw_prompt_title(bad, bad),
                f"Expected raw prompt detector to flag: {bad!r}",
            )

        clean_good = [
            "Skip Action & Orange Pane Styling",
            "Cold Chat Cleanup Reminder Popup",
            "Smart Chat Thread Titles",
            "Next Prompt Picks Skeleton Loader",
            "Logo swap done, adblock performance tradeoff",
            "Walk-through prompts skip pane, open chat",
        ]
        for good in clean_good:
            self.assertFalse(
                looks_like_raw_prompt_title(good, "I want a new popup for something"),
                f"Expected clean title to pass: {good!r}",
            )

    def test_distiller_never_echoes_raw_rants_or_profanity(self) -> None:
        cases = [
            "these titles are dogshit useless i litteraly look up to be like wtf am i looking at now and its some bull shit",
            "If i decide i want to skip i should be able to skip but then i realized that this was waiting on me, the color of this needs to be our spare monitor orange",
            "I want a new pop up up to remind me toc clear my cold chats in threads it should pop up",
            "The next prompt picks needs to do the same skeleton loading structure",
        ]
        for ask in cases:
            out = distill_prompt_to_topic_title(ask, repo_name="mindboard")
            self.assertTrue(len(out) >= 4, f"Too short: {out!r}")
            self.assertFalse(looks_like_raw_prompt_title(out, ask), f"Still looks like raw prompt: {out!r}")
            self.assertNotIn("dogshit", out.lower())
            self.assertNotIn("bull", out.lower())
            self.assertNotIn("wtf", out.lower())
            self.assertFalse(out.endswith(("…", "...")), f"Should not end with ellipsis: {out!r}")

    def test_distiller_prefers_pending_question_when_available(self) -> None:
        out = distill_prompt_to_topic_title(
            "I want a new pop up up to remind me toc clear my cold chats in threads",
            pending_question="Which cards in the top should move to use the center of the space?",
            repo_name="mindboard",
        )
        self.assertFalse(looks_like_raw_prompt_title(out))
        self.assertIn("Cards", out)

    def test_resolve_clean_plain_title_never_falls_back_to_raw_ask(self) -> None:
        last_ask = "The next prompt picks needs to do the same skeleton loading structure"
        # Even if LLM echoes raw prompt, falls back to headline_txt — NEVER last_ask!
        resolved = _resolve_clean_plain_title(
            "The next prompt picks needs to do the same…",
            headline_txt="Next Prompt Picks gets ghost skeleton loading",
            last_ask=last_ask,
            repo_name="mindboard",
        )
        self.assertEqual(resolved, "Next Prompt Picks gets ghost skeleton loading")

        # Valid UI words like "Animation" or "Popup" must NOT be falsely rejected!
        resolved_ui = _resolve_clean_plain_title(
            "Cold Chat Cleanup Reminder Popup",
            last_ask="I want a reminder to clear cold chats",
            allowed_blob_lower="i want a reminder to clear cold chats mindboard",
            repo_name="mindboard",
        )
        self.assertEqual(resolved_ui, "Cold Chat Cleanup Reminder Popup")

    def test_chat_session_prefers_native_title_over_raw_prompt(self) -> None:
        sess = ChatSession(
            session_id="ce48573a-4800-0000-0000-000000000000",
            source="antigravity",
            path=Path("/tmp/transcript.jsonl"),
            mtime=1700000000.0,
            repo_root="/Users/dev/repos/sparemonitor",
            user_messages=["If i decide i want to skip i should be able to skip but then i realized"],
            exchanges=[
                ChatExchange(
                    turn=1,
                    ask="If i decide i want to skip i should be able to skip but then i realized",
                    outcome="",
                )
            ],
            native_title="Spare Monitor Orange UI Update",
        )
        self.assertEqual(sess.title, "Spare Monitor Orange UI Update")
        self.assertEqual(sess.full_title, "Spare Monitor Orange UI Update")

        # Without native_title, still distills cleanly and never returns raw prompt
        sess_claude = ChatSession(
            session_id="claude-1234",
            source="claude",
            path=Path("/tmp/claude.jsonl"),
            mtime=1700000000.0,
            repo_root="/Users/dev/repos/sparemonitor",
            user_messages=["If i decide i want to skip i should be able to skip orange pane rules"],
            exchanges=[
                ChatExchange(
                    turn=1,
                    ask="If i decide i want to skip i should be able to skip orange pane rules",
                    outcome="",
                )
            ],
        )
        self.assertFalse(looks_like_raw_prompt_title(sess_claude.title, sess_claude.user_messages[0]))
        self.assertFalse(looks_like_raw_prompt_title(sess_claude.full_title, sess_claude.user_messages[0]))

    def test_read_antigravity_run_states_reads_title_and_handles_legacy_schema(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_with_title = Path(td) / "with_title.db"
            conn = sqlite3.connect(db_with_title)
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT, status TEXT, not_fully_idle INTEGER,
                    step_count INTEGER, last_user_input_step_index INTEGER,
                    last_user_input_time TEXT, last_modified_time TEXT, title TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES ('abc123', 'CASCADE_RUN_STATUS_RUNNING', 1, 4, 0, '2026-12-15T21:00:00Z', '2026-12-15T21:01:00Z', 'Smart Thread Titles')"
            )
            conn.commit()
            conn.close()

            states = _read_antigravity_run_states(db_with_title)
            self.assertEqual(states["abc123"]["title"], "Smart Thread Titles")
            self.assertTrue(states["abc123"]["running"])

            # Legacy test DB without title column must still work
            db_legacy = Path(td) / "legacy.db"
            conn2 = sqlite3.connect(db_legacy)
            conn2.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT, status TEXT, not_fully_idle INTEGER,
                    step_count INTEGER, last_user_input_step_index INTEGER,
                    last_user_input_time TEXT, last_modified_time TEXT
                )
                """
            )
            conn2.execute(
                "INSERT INTO conversation_summaries VALUES ('def456', 'CASCADE_RUN_STATUS_IDLE', 0, 2, 0, '2026-12-15T21:00:00Z', '2026-12-15T21:01:00Z')"
            )
            conn2.commit()
            conn2.close()

            states2 = _read_antigravity_run_states(db_legacy)
            self.assertEqual(states2["def456"]["title"], "")

    def test_turn1_working_and_pending_question_synthesize_fast_ai_title(self) -> None:
        sess = ChatSession(
            session_id="test-turn1-title-synth",
            source="antigravity",
            path=Path("/tmp/t1.jsonl"),
            mtime=1700000000.0,
            repo_root="/Users/dev/repos/sparemonitor",
            user_messages=["If i decide i want to skip i should be able to skip orange pane rules"],
            exchanges=[
                ChatExchange(
                    turn=1,
                    ask="If i decide i want to skip i should be able to skip orange pane rules",
                    outcome="",
                )
            ],
            engine_running=True,
        )
        with mock.patch(
            "mindboard.ai_engine.resolve_task_providers",
            return_value=[("anthropic", "sk-test", "")],
        ), mock.patch(
            "mindboard.ai_engine._call_llm_json",
            return_value={"title": "Skip Action & Orange Pane Styling"},
        ), mock.patch("mindboard.ai_engine._save_cache_entry"):
            res = get_cached_thread_title(
                sess.session_id,
                sess.user_messages[0],
                repo_name="mindboard",
                force_sync=True,
            )
            self.assertTrue(res["ready"])
            self.assertEqual(res["title"], "Skip Action & Orange Pane Styling")

        # Also verify _session_digest_payload surfaces clean thread_title & plain_title while working
        with mock.patch(
            "mindboard.context.get_cached_thread_title",
            return_value={"title": "Skip Action & Orange Pane Styling", "ready": True, "provider": "anthropic"},
        ), mock.patch(
            "mindboard.context.get_cached_chat_summary",
            return_value=None,
        ), mock.patch(
            "mindboard.context.get_cached_thread_future",
            return_value={"plain_title": "If i decide i want to skip i should…", "ready": False, "prompts": []},
        ), mock.patch(
            "mindboard.context._is_session_working",
            return_value=True,
        ):
            digest, _ = _session_digest_payload(sess, enable_ai=True, trigger_ai_async=False)
            self.assertEqual(digest["thread_title"], "Skip Action & Orange Pane Styling")
            self.assertEqual(digest["exp_future"]["plain_title"], "Skip Action & Orange Pane Styling")

    def test_followup_prompt_in_old_chat_updates_title_in_briefing_and_future_stub(self) -> None:
        """Sending a new Turn-2 prompt into an older chat must immediately replace Turn-1's title everywhere."""
        import time
        from mindboard.ai_engine import _build_turn_prompt_context, get_cached_thread_future
        from mindboard.context import build_overnight_briefing
        from mindboard.dispatch import get_pending_dispatch_prompt, record_pending_dispatch_prompt

        sid = "b11e7c1a-4bbe-4d39-9c35-f980887ad36e"
        now_ts = time.time()
        # Turn 1 had a cached tfuture19 title on an old topic; Turn 2 pivoted to a brand-new prompt.
        fake_cache = {
            f"tfuture19:{sid[:16]}:oldturn1hash": {
                "session_id": sid,
                "plain_title": "Remove Last Prompt Border, Keep All Caught Up",
                "source_turns": 1,
                "ready": True,
                "is_stale": False,
                "provider": "anthropic",
                "_ts": now_ts - 60,
            }
        }
        with mock.patch("mindboard.ai_engine._load_cache", return_value=fake_cache), mock.patch(
            "mindboard.ai_engine.resolve_task_providers", return_value=[]
        ):
            stub = get_cached_thread_future(
                sid,
                [("get rid of border", "Done — removed the border and kept all caught up screen.")],
                ["web/app.js"],
                all_asks=[
                    "get rid of that left border color on the last prompt",
                    "i actually want to be able to fire off a new chat from here so i want the text box back",
                ],
                raw_title="Text Box Over Background Working State",
                source_turns=2,
                source_mtime=now_ts,
                repo_name="mindboard",
                trigger_async=False,
            )
        self.assertEqual(stub["plain_title"], "Text Box Over Background Working State")
        self.assertFalse(stub.get("title_ready"))

        # Pivoted Turn 2 must NOT inject unrelated Turn-1 [CONVERSATION ORIGIN]
        ctx = _build_turn_prompt_context(
            [
                ("get rid of left border color", "Removed the left border color."),
                ("add calendar sync export button", "Added calendar export button."),
            ],
            ["web/app.js"],
            all_asks=["get rid of left border color", "add calendar sync export button"],
            repo_name="mindboard",
        )
        self.assertNotIn("[CONVERSATION ORIGIN]", ctx["prompt_str"])

        # build_overnight_briefing must NOT clobber Turn 2's fresh title with Turn 1's cached plain_title while working
        sess_t2 = ChatSession(
            session_id=sid,
            source="antigravity",
            path=Path("/tmp/t2.jsonl"),
            mtime=now_ts,
            repo_root="/Users/dev/repos/sparemonitor",
            user_messages=[
                "get rid of that left border color on the last prompt",
                "i actually want to be able to fire off a new chat from here so i want the text box back",
            ],
            exchanges=[
                ChatExchange(
                    turn=1,
                    ask="get rid of that left border color on the last prompt",
                    outcome="Done — removed the border and kept all caught up screen.",
                    raw_reply="Done — removed the border and kept all caught up screen.",
                ),
                ChatExchange(
                    turn=2,
                    ask="i actually want to be able to fire off a new chat from here so i want the text box back",
                    outcome="",
                    raw_reply="",
                ),
            ],
            decisions=["Border color: removed left border on last prompt"],
            engine_running=True,
            native_title="Last Prompt Border Fix",
        )
        # Unanswered Turn 2 session.title must reflect Turn 2's topic, not Turn 1's decision/native_title
        self.assertNotIn("Border", sess_t2.title)

        universe_board = {
            "id": "universe",
            "title": "All Active",
            "clusters": [{"id": "proj-mindboard", "label": "SpareMonitor"}],
            "bubbles": [
                {
                    "id": f"chat-{sid[:10]}",
                    "title": "Remove Last Prompt Border, Keep All Caught Up",
                    "full_title": "Remove Last Prompt Border, Keep All Caught Up",
                    "category": "chat",
                    "cluster": "proj-mindboard",
                    "mtime": now_ts - 60,
                    "reply_target": {"session_id": sid, "agent": "antigravity", "repo_root": "/Users/dev/repos/sparemonitor"},
                    "chat_digest": {
                        "session_id": sid,
                        "thread_title": "Remove Last Prompt Border, Keep All Caught Up",
                        "turns": 1,
                        "mtime": now_ts - 60,
                        "is_working": False,
                        "exp_future": {
                            "session_id": sid,
                            "plain_title": "Remove Last Prompt Border, Keep All Caught Up",
                            "source_turns": 1,
                            "ready": True,
                            "is_stale": False,
                        },
                    },
                }
            ],
        }
        with mock.patch("mindboard.context.discover_recent_chats", return_value=[sess_t2]), mock.patch(
            "mindboard.context.get_cached_thread_title",
            return_value={"title": "Text Box Over Background Working State", "ready": True, "provider": "anthropic", "source_turns": 2},
        ), mock.patch("mindboard.ai_engine._load_cache", return_value=fake_cache), mock.patch(
            "mindboard.ai_engine.resolve_task_providers", return_value=[]
        ):
            brief = build_overnight_briefing(
                ["/Users/dev/repos/sparemonitor"],
                universe_board=universe_board,
                enable_ai=True,
                trigger_ai_async=False,
            )
        th = next(t for t in brief["unfinished_threads"] if t["session_id"] == sid)
        self.assertEqual(th["plain_title"], "Text Box Over Background Working State")
        self.assertEqual(th["title"], "Text Box Over Background Working State")
        self.assertEqual(universe_board["bubbles"][0]["chat_digest"]["thread_title"], "Text Box Over Background Working State")
        self.assertEqual(universe_board["bubbles"][0]["chat_digest"]["exp_future"]["plain_title"], "Text Box Over Background Working State")

        # Pending dispatched prompt helper surfaces the new prompt before transcript flush, then clears once turns advance
        record_pending_dispatch_prompt("sid-pending-test", "Add keyboard shortcut for dark mode toggle", baseline_turns=3)
        msg_pre, eff_pre = get_pending_dispatch_prompt("sid-pending-test", current_turns=3, latest_user_message="old turn 3 ask")
        self.assertEqual(msg_pre, "Add keyboard shortcut for dark mode toggle")
        self.assertEqual(eff_pre, 4)
        msg_post, eff_post = get_pending_dispatch_prompt("sid-pending-test", current_turns=4, latest_user_message="Add keyboard shortcut for dark mode toggle")
        self.assertEqual(msg_post, "")
        self.assertEqual(eff_post, 4)


if __name__ == "__main__":
    unittest.main()
