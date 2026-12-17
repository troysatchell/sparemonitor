from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

from mindboard import context

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "web"


def _write_agy_transcript(brain_dir: Path, conv_id: str, lines: list[dict], *, mtime: float | None = None) -> Path:
    tpath = brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(tpath, (mtime, mtime))
    return tpath


def _make_agy_db(
    db_path: Path,
    rows: list[tuple[str, str, str, int, int, int, str, str, str]],
) -> None:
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
        conn.executemany(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def test_older_ready_chat_moves_to_waiting_when_antigravity_starts_running(tmp_path: Path) -> None:
    """Replying in Antigravity on a 25-minute-old Ready thread must flip it to waiting_agent immediately."""
    brain = tmp_path / "brain"
    conv_id = "11112222-3333-4444-5555-666677778888"
    old_ts = time.time() - 1500  # 25 min ago (> 15m, < 60m Ready-for-you window)
    old_iso = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(old_ts))

    _write_agy_transcript(
        brain,
        conv_id,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": "<USER_REQUEST>\nFix the header layout\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "Updated the header layout and verified responsiveness.",
            },
        ],
        mtime=old_ts,
    )
    db_path = tmp_path / "conversation_summaries.db"
    # Antigravity flipped status to RUNNING before last_modified_time flushed
    _make_agy_db(
        db_path,
        [
            (conv_id, "Header Layout", "CASCADE_RUN_STATUS_RUNNING", 1, 3, 0, old_iso, old_iso, "proj-1"),
        ],
    )

    sessions = context.discover_recent_chats(
        agy_brain_dir=brain,
        claude_projects_dir=tmp_path / "claude_empty",
        agy_db_path=db_path,
        limit=5,
    )
    assert len(sessions) == 1
    s = sessions[0]
    assert s.engine_running is True
    assert s.client_reply_pending is True
    assert context._is_session_working(s) is True


def test_stale_idle_not_fully_idle_row_does_not_mark_working(tmp_path: Path) -> None:
    """A zombie CASCADE_RUN_STATUS_IDLE + not_fully_idle=1 row older than 15m must stay idle."""
    brain = tmp_path / "brain"
    conv_id = "aaaa2222-3333-4444-5555-666677778888"
    old_ts = time.time() - 1800  # 30 min ago
    old_iso = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(old_ts))

    _write_agy_transcript(
        brain,
        conv_id,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": "<USER_REQUEST>\nCheck toolbar\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "content": "Toolbar looks good.",
            },
        ],
        mtime=old_ts,
    )
    db_path = tmp_path / "conversation_summaries.db"
    _make_agy_db(
        db_path,
        [
            (conv_id, "Toolbar Check", "CASCADE_RUN_STATUS_IDLE", 1, 2, 0, old_iso, old_iso, "proj-1"),
        ],
    )

    sessions = context.discover_recent_chats(
        agy_brain_dir=brain,
        claude_projects_dir=tmp_path / "claude_empty",
        agy_db_path=db_path,
        limit=5,
    )
    assert len(sessions) == 1
    s = sessions[0]
    assert s.engine_running is False
    assert context._is_session_working(s) is False


def test_js_external_antigravity_reply_flips_ready_to_waiting() -> None:
    """Verify web/app.js flips a Ready thread to Waiting when an external Antigravity reply arrives."""
    node_bin = shutil.which("node")
    assert node_bin, "node is required for JS behavior test"

    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

    # Extract resolveSessionTurnLifecycle, markChatBubbleWorkingLive, and resolveThreadTurnStatus
    def _extract_fn(src: str, sig: str) -> str:
        idx = src.find(sig)
        assert idx > 0, f"Could not find {sig}"
        body_marker = src.find(") {", idx)
        assert body_marker > idx, f"Could not find body for {sig}"
        brace_start = body_marker + 2
        depth = 0
        for i in range(brace_start, len(src)):
            ch = src[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return src[idx : i + 1]
        raise AssertionError(f"Unclosed function {sig}")

    fn_lifecycle = _extract_fn(js, "function resolveSessionTurnLifecycle(b)")
    fn_mark_live = _extract_fn(js, "function markChatBubbleWorkingLive(bid,")
    fn_turn_status = _extract_fn(js, "function resolveThreadTurnStatus(t,")

    harness = f"""
const assert = require('assert');
const pendingSentBySession = new Map();
const wasWorkingBySession = new Map();
const freshReplyArrivedBySession = new Map();
const userPinnedWaitingByBubble = new Map();
const pendingLoadingSpotlights = new Map();
const nodes = new Map();
const virtualThreadBubbles = new Map();
let briefData = null;
let soundEnabled = false;
function ensurePendingWorkTicker() {{}}
function wakeLoop() {{}}
function agentDisplayName(a) {{ return a === 'antigravity' ? 'Antigravity' : 'Claude'; }}
function getSelectedBubbleData(bid) {{
  if (nodes.has(bid)) return nodes.get(bid).data;
  return virtualThreadBubbles.get(bid) || null;
}}

{fn_lifecycle}
{fn_mark_live}
{fn_turn_status}

// Case 1: Thread is in Ready for you on canvasNode with same mtime as briefing thread,
// then briefing arrives with t.is_working = true, t.turn_state = 'waiting_agent'
const mt = 1797409900;
const canvasBubble = {{
  id: 'chat-abc1234567',
  category: 'chat',
  mtime: mt,
  chat_digest: {{
    session_id: 'abc1234567-full',
    agent: 'antigravity',
    mtime: mt,
    turns: 3,
    is_working: false,
    turn_stopped: false,
    needs_user_input: false,
    pending_questions: [],
    latest_turn: {{ mtime: mt, what_happened: 'Done' }},
    exp_future: {{ agent_responding: false }},
  }},
}};
nodes.set('chat-abc1234567', {{ data: canvasBubble }});

const threadFromBrief = {{
  bubble_id: 'chat-abc1234567',
  session_id: 'abc1234567-full',
  agent: 'antigravity',
  mtime: mt,
  is_working: true,
  turn_state: 'waiting_agent',
  turn_stopped: false,
  needs_user_input: false,
  pending_questions: [],
}};

const st1 = resolveThreadTurnStatus(threadFromBrief);
assert.strictEqual(st1.kind, 'waiting', 'Briefing working=true at same mtime must flip Ready -> Waiting');

// Case 2: Thread previously ended as turn_stopped / needs_user_input; external reply arrives via chat_spotlight
canvasBubble.chat_digest.is_working = false;
canvasBubble.chat_digest.turn_stopped = true;
canvasBubble.chat_digest.needs_user_input = true;
canvasBubble.chat_digest.pending_questions = [{{ question: 'Pick one?' }}];
const threadStopped = {{
  bubble_id: 'chat-abc1234567',
  session_id: 'abc1234567-full',
  agent: 'antigravity',
  mtime: mt,
  is_working: false,
  turn_state: 'ready_for_user',
  turn_stopped: true,
  needs_user_input: true,
  pending_questions: [{{ question: 'Pick one?' }}],
}};
briefData = {{ unfinished_threads: [threadStopped] }};
markChatBubbleWorkingLive('chat-abc1234567', {{ turn: 4, mtime: mt + 2, clientReplyPending: true }});
assert.strictEqual(threadStopped.turn_state, 'waiting_agent');
assert.strictEqual(threadStopped.turn_stopped, false);
assert.strictEqual(threadStopped.needs_user_input, false);
const st2 = resolveThreadTurnStatus(threadStopped);
assert.strictEqual(st2.kind, 'waiting', 'markChatBubbleWorkingLive must override stale turn_stopped/needs_user_input');

console.log('ALL_EXTERNAL_REPLY_JS_TESTS_PASSED');
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_EXTERNAL_REPLY_JS_TESTS_PASSED" in proc.stdout
