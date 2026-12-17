from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from mindboard import context, dispatch


def _write_agy_transcript(brain_dir: Path, conv_id: str, lines: list[dict]) -> Path:
    tpath = brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return tpath


def _make_agy_db(db_path: Path, conv_id: str, *, status: str = "CASCADE_RUN_STATUS_RUNNING", not_idle: int = 1, last_user_step: int = 0) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT,
                title TEXT,
                status TEXT,
                not_fully_idle INTEGER,
                step_count INTEGER,
                last_user_input_step_index INTEGER,
                last_user_input_time TEXT,
                last_modified_time TEXT,
                project_id TEXT
            )
            """
        )
        now_iso = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime())
        old_iso = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(time.time() - 30))
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (conv_id, "Monitor Logo Animation Design", status, not_idle, 3, last_user_step, old_iso, now_iso, "proj-1"),
        )
        conn.commit()
    finally:
        conn.close()


def test_antigravity_ask_question_marks_ready_for_user_even_when_db_running(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    conv_id = "f71f8bcc-2b9a-4e88-9fb0-562a6fbc82f4"
    questions_payload = [
        {
            "is_multi_select": False,
            "question": "When you detach the Browser or Threads tab, should they pop out into separate native macOS windows?",
            "options": [
                "(Recommended) Separate macOS windows — pop Browser or Threads out into native floating windows",
                "Floating inside SpareMonitor — un-dock Threads on the canvas",
                "Both — float freely AND pop out into standalone macOS windows",
            ],
        }
    ]
    _write_agy_transcript(
        brain,
        conv_id,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": "<USER_REQUEST>\nI think you should be able to detach the browser and threads tab\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [
                    {
                        "name": "ask_question",
                        "args": {"questions": json.dumps(questions_payload)},
                    }
                ],
            },
        ],
    )
    db_path = tmp_path / "conversation_summaries.db"
    _make_agy_db(db_path, conv_id, status="CASCADE_RUN_STATUS_RUNNING", not_idle=1, last_user_step=0)

    sessions = context.discover_recent_chats(
        agy_brain_dir=brain,
        claude_projects_dir=tmp_path / "claude_empty",
        agy_db_path=db_path,
        limit=5,
    )
    assert len(sessions) == 1
    s = sessions[0]
    assert len(s.pending_questions) == 1
    assert s.pending_question_step == 1
    q0 = s.pending_questions[0]
    assert "separate native macOS windows" in q0["question"]
    assert len(q0["options"]) == 3
    assert q0["options"][0]["index"] == 1
    assert q0["options"][0]["recommended"] is True
    assert not q0["options"][0]["label"].lower().startswith("(recommended)")
    assert q0["options"][0]["raw"].startswith("(Recommended)")
    assert q0["options"][1]["recommended"] is False

    # Critical: even though Antigravity's DB reports CASCADE_RUN_STATUS_RUNNING + not_fully_idle=1,
    # this session is paused waiting ON THE USER — never waiting on agent and never "stopped"!
    assert s.engine_running is False
    assert context._is_session_working(s) is False
    stopped, reason = context._detect_session_stop(s)
    assert stopped is False
    assert reason == ""

    digest, _ = context._session_digest_payload(s, enable_ai=False)
    assert digest["is_working"] is False
    assert digest["needs_user_input"] is True
    assert len(digest["pending_questions"]) == 1


def test_antigravity_ask_question_clears_once_user_answers(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    conv_id = "aaaa1111-2b9a-4e88-9fb0-562a6fbc82f4"
    questions_payload = [
        {
            "is_multi_select": False,
            "question": "Pick a window mode?",
            "options": ["Separate macOS windows", "Floating inside SpareMonitor"],
        }
    ]
    tpath = _write_agy_transcript(
        brain,
        conv_id,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": "<USER_REQUEST>\nDetach tabs\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{"name": "ask_question", "args": {"questions": json.dumps(questions_payload)}}],
            },
        ],
    )
    s_before = context._parse_antigravity_transcript(tpath)
    assert s_before is not None and len(s_before.pending_questions) == 1

    # Append Antigravity's GENERIC answer record (incremental byte-offset path!)
    with tpath.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": "Created At: ...\nCompleted At: ...\nA1: Separate macOS windows",
                }
            )
            + "\n"
        )
    s_after = context._parse_antigravity_transcript(tpath)
    assert s_after is not None
    assert s_after.pending_questions == []
    assert s_after.pending_question_step == -1
    # Now there is no reply yet and no pending question -> agent is genuinely working again!
    assert context._is_session_working(s_after) is True


def test_claude_ask_user_question_parsed_and_cleared(tmp_path: Path) -> None:
    cdir = tmp_path / "claude" / "-Users-dev-repos-demo"
    cdir.mkdir(parents=True, exist_ok=True)
    p = cdir / "sess-claude-qa.jsonl"
    lines = [
        {
            "type": "user",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": "Build a visualizer"},
        },
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "AskUserQuestion",
                        "input": {
                            "questions": [
                                {
                                    "header": "Visualizer",
                                    "question": "Which style do you want?",
                                    "multiSelect": True,
                                    "options": [
                                        {"label": "MilkDrop (Recommended)", "description": "Swirling tunnels"},
                                        {"label": "Magnetosphere", "description": "Glowing particles"},
                                    ],
                                }
                            ]
                        },
                    }
                ],
            },
        },
    ]
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    sess = context._parse_claude_transcript(p)
    assert sess is not None
    assert len(sess.pending_questions) == 1
    q = sess.pending_questions[0]
    assert q["header"] == "Visualizer"
    assert q["is_multi_select"] is True
    assert len(q["options"]) == 2
    assert q["options"][0]["recommended"] is True
    assert q["options"][0]["label"] == "MilkDrop"
    assert q["options"][0]["description"] == "Swirling tunnels"
    assert context._is_session_working(sess) is False

    # User answers via tool_result -> pending_questions clears
    with p.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "user",
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "MilkDrop"}]},
                }
            )
            + "\n"
        )
    sess2 = context._parse_claude_transcript(p)
    assert sess2 is not None
    assert sess2.pending_questions == []
    assert context._is_session_working(sess2) is True


def test_format_question_answers_text() -> None:
    single = dispatch._format_question_answers_text(
        [{"question": "Window mode?", "selected_options": ["Separate macOS windows"], "other_text": "", "skipped": False}]
    )
    assert single == "Separate macOS windows"

    multi = dispatch._format_question_answers_text(
        [
            {"question": "Q1?", "selected_options": ["Opt A", "Opt B"], "other_text": "", "skipped": False},
            {"question": "Q2?", "selected_options": [], "other_text": "Custom answer", "skipped": False},
        ]
    )
    assert "1. Q1?\nAnswer: Opt A; Opt B" in multi
    assert "2. Q2?\nAnswer: Custom answer" in multi


def test_overnight_briefing_puts_pending_question_in_ready_for_user_lane(tmp_path: Path) -> None:
    from unittest.mock import patch

    brain = tmp_path / "brain"
    conv_id = "bbbb2222-2b9a-4e88-9fb0-562a6fbc82f4"
    questions_payload = [
        {
            "is_multi_select": False,
            "question": "Should Browser detach into a native macOS window?",
            "options": ["(Recommended) Separate macOS windows", "Floating inside SpareMonitor"],
        }
    ]
    _write_agy_transcript(
        brain,
        conv_id,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": "<USER_REQUEST>\nDetach browser\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [{"name": "ask_question", "args": {"questions": json.dumps(questions_payload)}}],
            },
        ],
    )
    db_path = tmp_path / "conversation_summaries.db"
    _make_agy_db(db_path, conv_id, status="CASCADE_RUN_STATUS_RUNNING", not_idle=1, last_user_step=0)
    sessions = context.discover_recent_chats(
        agy_brain_dir=brain,
        claude_projects_dir=tmp_path / "claude_empty",
        agy_db_path=db_path,
        limit=5,
    )
    assert len(sessions) == 1
    with patch("mindboard.context.discover_recent_chats", return_value=sessions):
        brief = context.build_overnight_briefing([], universe_board={"bubbles": [], "clusters": []}, enable_ai=False)

    assert brief["ready_thread_count"] == 1
    assert brief["waiting_thread_count"] == 0
    assert len(brief["unfinished_threads"]) == 1
    t = brief["unfinished_threads"][0]
    assert t["turn_state"] == "ready_for_user"
    assert t["is_working"] is False
    assert t["needs_user_input"] is True
    assert len(t["pending_questions"]) == 1
    assert t["cue_kind"] == "question"


def test_vague_tweak_feel_boilerplate_rejected_and_closing_offers_extracted() -> None:
    from mindboard import ai_engine

    assert ai_engine._is_vague_boilerplate_prompt("It works now, can we adjust the spacing or feel a bit further?") is True
    assert ai_engine._is_vague_boilerplate_prompt("It worked on the live test. Let's tune the pacing and feel from what I just tried.") is True
    assert ai_engine._is_vague_boilerplate_prompt(
        "The detachable Browser window works now, let's tighten the topbar padding when floating on Screen 1."
    ) is False

    offer_reply = (
        "All real captures are wired into the homepage.\n\n"
        "Scroll through the updated homepage in SpareMonitor's Browser to verify the real assets. "
        "Let me know if you'd like to wire up product videos or deploy the site."
    )
    closing = ai_engine._extract_closing_options_block(offer_reply)
    assert "wire up product videos or deploy the site" in closing

    fb = ai_engine._fallback_thread_future(
        "SpareMonitor Brand & Labs Transition",
        "Remove the Labs tab and make it default",
        "Labs flags are removed and the main experience is now default.",
        "Confirm Labs are fully removed.",
        ["web/app.js"],
        [],
    )
    assert len(fb["prompts"]) == 4
    for p in fb["prompts"]:
        assert not ai_engine._is_vague_boilerplate_prompt(p["prompt"])
        assert "SpareMonitor Brand & Labs Transition" in p["prompt"]


def test_skip_question_answer_formats_and_reports_skipped() -> None:
    from types import SimpleNamespace
    from unittest.mock import patch

    skipped_payload = [
        {
            "question": "Which layout should move?",
            "option_hints": ["Top pop-up notifications", "Thread cards"],
            "selected_options": [],
            "selected_labels": [],
            "selected_indices": [],
            "other_text": "",
            "skipped": True,
        }
    ]
    assert dispatch._format_question_answers_text(skipped_payload) == "Skip"

    fake_proc = SimpleNamespace(stdout="QUESTION_ANSWERED\n", stderr="")
    with (
        patch("mindboard.dispatch._ensure_ax_dispatch_binary", return_value=Path("/tmp/fake_ax")),
        patch("mindboard.dispatch._copy_to_clipboard", return_value=True),
        patch("mindboard.dispatch._lookup_antigravity_conversation_meta", return_value=("Threads UI", "proj-1")),
        patch("mindboard.dispatch.subprocess.run", return_value=fake_proc) as mock_run,
    ):
        res = dispatch.dispatch_question_answer(
            agent="antigravity",
            answers=skipped_payload,
            session_id="bc2e7353-b89",
            chat_title="Threads UI",
        )
    assert res["ok"] is True
    assert res["mode"] == "question_answered"
    assert res["skipped"] is True
    assert "Skipped question" in res["reply"]
    passed_env = mock_run.call_args.kwargs["env"]
    passed_qa = json.loads(passed_env["MINDBOARD_QA_JSON"])
    assert passed_qa[0]["skipped"] is True
    assert passed_qa[0]["option_hints"] == ["Top pop-up notifications", "Thread cards"]


def test_question_submit_not_confirmed_does_not_report_question_answered() -> None:
    from types import SimpleNamespace
    from unittest.mock import patch

    answers_payload = [
        {
            "question": "Which 2-row left-aligned toolbar layout do you want?",
            "selected_options": ["(Recommended) Always 2 clean rows"],
            "selected_labels": ["Always 2 clean rows"],
            "selected_indices": [1],
            "other_text": "",
            "skipped": False,
        }
    ]
    fake_proc = SimpleNamespace(stdout="QUESTION_SUBMIT_NOT_CONFIRMED:submit_disabled\n", stderr="")
    with (
        patch("mindboard.dispatch._ensure_ax_dispatch_binary", return_value=Path("/tmp/fake_ax")),
        patch("mindboard.dispatch._copy_to_clipboard", return_value=True),
        patch("mindboard.dispatch._lookup_antigravity_conversation_meta", return_value=("Toolbar Breakpoint Issues", "proj-1")),
        patch("mindboard.dispatch.subprocess.run", return_value=fake_proc),
    ):
        res = dispatch.dispatch_question_answer(
            agent="antigravity",
            answers=answers_payload,
            session_id="fdde42a8-9aca-4803-9fe2-321050b7fc65",
            chat_title="Toolbar Breakpoint Issues",
        )
    assert res["ok"] is True
    assert res["mode"] == "clipboard_focused"
    assert "didn't submit" in res["reply"]
    assert "QUESTION_SUBMIT_NOT_CONFIRMED" in dispatch._SWIFT_AX_DISPATCH_SRC
    assert "isQuestionCardDismissed" in dispatch._SWIFT_AX_DISPATCH_SRC
    assert "resolveClickableAncestor" in dispatch._SWIFT_AX_DISPATCH_SRC




