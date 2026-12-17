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


def test_zombie_running_row_without_step_advance_does_not_stick_in_loading(tmp_path: Path) -> None:
    """A stuck CASCADE_RUN_STATUS_RUNNING row >15m old with NO step advance must NOT stay loading or reset mtime."""
    brain = tmp_path / "brain"
    conv_id = "deadbeef-1111-2222-3333-444455556666"
    old_ts = time.time() - 1500  # 25 min ago (> 15m, < 60m)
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
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(old_ts - 10)),
                "content": "<USER_REQUEST>\nAudit clip specs\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(old_ts)),
                "content": "Completed audit of clip specs and verified all timings.",
            },
        ],
        mtime=old_ts,
    )
    db_path = tmp_path / "conversation_summaries.db"
    # step_count == 2 == transcript_last_step + 1 (no new step started!)
    _make_agy_db(
        db_path,
        [
            (conv_id, "Clip Specs Audit", "CASCADE_RUN_STATUS_RUNNING", 1, 2, 0, old_iso, old_iso, "proj-1"),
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
    assert abs(s.mtime - old_ts) < 2.0


def test_external_run_and_tool_steps_keep_stable_waiting_anchor(tmp_path: Path) -> None:
    """Active tool calls updating transcript mtime must keep waiting_since anchored to USER_INPUT created_at."""
    brain = tmp_path / "brain"
    conv_id = "22223333-4444-5555-6666-777788889999"
    now = time.time()
    turn_start = now - 35.0
    step1_ts = now - 10.0
    step2_ts = now - 2.0
    start_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(turn_start))
    db_user_iso = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(turn_start))
    db_mod1_iso = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(step1_ts))
    db_mod2_iso = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(step2_ts))

    base_lines = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": start_iso,
            "content": "<USER_REQUEST>\nInspect 4K clip specs\n</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(step1_ts)),
            "content": "Ran ffprobe on clip",
        },
    ]
    _write_agy_transcript(brain, conv_id, base_lines, mtime=step1_ts)
    db_path = tmp_path / "conversation_summaries.db"
    _make_agy_db(
        db_path,
        [
            (conv_id, "4K Clip Specs", "CASCADE_RUN_STATUS_RUNNING", 1, 2, 0, db_user_iso, db_mod1_iso, "proj-1"),
        ],
    )

    s1 = context.discover_recent_chats(
        agy_brain_dir=brain,
        claude_projects_dir=tmp_path / "claude_empty",
        agy_db_path=db_path,
        limit=5,
    )[0]
    d1, _ = context._session_digest_payload(s1, enable_ai=False, trigger_ai_async=False)
    assert d1["is_working"] is True
    assert abs(d1["waiting_since"] - int(turn_start)) <= 1.5

    # Simulate another tool call 8 seconds later advancing transcript mtime & DB mod_time
    base_lines.append(
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(step2_ts)),
            "content": "Ran frame extraction",
        }
    )
    _write_agy_transcript(brain, conv_id, base_lines, mtime=step2_ts)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE conversation_summaries SET step_count = 3, last_modified_time = ? WHERE conversation_id = ?",
            (db_mod2_iso, conv_id),
        )
        conn.commit()
    finally:
        conn.close()

    s2 = context.discover_recent_chats(
        agy_brain_dir=brain,
        claude_projects_dir=tmp_path / "claude_empty",
        agy_db_path=db_path,
        limit=5,
    )[0]
    d2, _ = context._session_digest_payload(s2, enable_ai=False, trigger_ai_async=False)
    assert d2["is_working"] is True
    assert abs(d2["waiting_since"] - d1["waiting_since"]) < 0.01, "Tool steps must NOT reset waiting_since!"


def test_unflushed_older_external_run_keeps_stable_mtime_across_polls(tmp_path: Path) -> None:
    """When Antigravity starts a new step on an older chat before flushing mtimes, consecutive polls must keep mtime stable."""
    brain = tmp_path / "brain"
    conv_id = "33334444-5555-6666-7777-888899990000"
    old_ts = time.time() - 1500
    old_iso = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(old_ts))

    _write_agy_transcript(
        brain,
        conv_id,
        [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "Old ask"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Old reply"},
        ],
        mtime=old_ts,
    )
    db_path = tmp_path / "conversation_summaries.db"
    _make_agy_db(
        db_path,
        [(conv_id, "Old Chat", "CASCADE_RUN_STATUS_RUNNING", 1, 3, 0, old_iso, old_iso, "proj-1")],
    )

    s1 = context.discover_recent_chats(
        agy_brain_dir=brain, claude_projects_dir=tmp_path / "claude_empty", agy_db_path=db_path, limit=5
    )[0]
    time.sleep(0.05)
    s2 = context.discover_recent_chats(
        agy_brain_dir=brain, claude_projects_dir=tmp_path / "claude_empty", agy_db_path=db_path, limit=5
    )[0]
    assert s1.engine_running is True
    assert s2.engine_running is True
    assert s1.mtime == s2.mtime, "Polling must not churn mtime to now_ts on every tick!"
    assert s1.turn_started_at == s2.turn_started_at


def test_js_waiting_pill_clears_loading_and_preserves_monotonic_counter() -> None:
    """Verify web/app.js clears stuck loading pills and never resets the elapsed counter mid-turn."""
    node_bin = shutil.which("node")
    assert node_bin, "node is required for JS behavior test"

    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

    # Verify board merge guard never copies stale agent_responding: true onto finished bubbles
    assert "!prevWorking\n          && Number(b.chat_digest.turns || 0)" in js
    assert "!prev.chat_digest.exp_future.agent_responding" in js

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
    fn_turn_status = _extract_fn(js, "function resolveThreadTurnStatus(t,")
    fn_format_elapsed = _extract_fn(js, "function formatLiveElapsed(startSec)")
    fn_render_card = _extract_fn(js, "function renderExpThreadCard(t,")

    harness = f"""
const assert = require('assert');
const pendingSentBySession = new Map();
const wasWorkingBySession = new Map();
const waitingCardAnchorByBid = new Map();
const freshReplyArrivedBySession = new Map();
const nodes = new Map();
const virtualThreadBubbles = new Map();
let selectedId = null;
let soundEnabled = false;
function ensurePendingWorkTicker() {{}}
function agentDisplayName(a) {{ return a === 'antigravity' ? 'Antigravity' : 'Claude'; }}
function escapeHtml(s) {{ return String(s || ''); }}
function resolveActiveThreadTitle({{ thread }}) {{ return (thread && (thread.plain_title || thread.title)) || 'Chat'; }}
function computeThreadTemperatureInfo() {{ return {{ key: 'warm' }}; }}
function renderThreadTurnPill() {{ return ''; }}
function renderThreadTempBadge() {{ return '<span>Warm</span>'; }}

{fn_lifecycle}
{fn_turn_status}
{fn_format_elapsed}
{fn_render_card}

const nowSec = Math.floor(Date.now() / 1000);

// 1. Stale canvasNode with is_working=true must NOT keep a finished briefing thread stuck in waiting!
const staleCanvasBubble = {{
  id: 'chat-stuck12345',
  category: 'chat',
  mtime: nowSec - 5,
  chat_digest: {{
    session_id: 'stuck12345-full',
    agent: 'antigravity',
    mtime: nowSec - 5,
    turns: 1,
    is_working: true,
    turn_stopped: false,
    needs_user_input: false,
    pending_questions: [],
    latest_turn: {{ mtime: nowSec - 5, what_happened: '' }},
    exp_future: {{ agent_responding: true }},
  }},
}};
nodes.set('chat-stuck12345', {{ data: staleCanvasBubble }});

const finishedThread = {{
  bubble_id: 'chat-stuck12345',
  session_id: 'stuck12345-full',
  agent: 'antigravity',
  mtime: nowSec - 5,
  turns: 1,
  is_working: false,
  turn_state: 'ready_for_user',
  turn_stopped: false,
  needs_user_input: false,
  pending_questions: [],
}};
const stDone = resolveThreadTurnStatus(finishedThread);
assert.strictEqual(stDone.kind, 'ready', 'Finished briefing thread must NOT stay stuck waiting because of stale canvasNode');

// 2. pendingSentBySession clears immediately once backend transitions engineBusy true -> false (even same turn / no what_happened)
const qaBubble = {{
  id: 'chat-qa99999999',
  category: 'chat',
  mtime: nowSec - 10,
  chat_digest: {{
    session_id: 'qa99999999-full',
    agent: 'antigravity',
    mtime: nowSec - 10,
    turns: 1,
    is_working: true,
    turn_stopped: false,
    needs_user_input: false,
    pending_questions: [],
    latest_turn: {{ mtime: nowSec - 10, what_happened: '' }},
    exp_future: {{ agent_responding: true }},
  }},
}};
pendingSentBySession.set('qa99999999-full', {{
  prompt: 'Answer choice',
  baselineTurns: 1,
  baselineMtime: nowSec - 12,
  baselineWhat: '',
  answeredQuestionStep: 5,
  sentAt: (nowSec - 10) * 1000,
}});
assert.strictEqual(resolveSessionTurnLifecycle(qaBubble).state, 'working');
qaBubble.chat_digest.is_working = false;
qaBubble.chat_digest.exp_future.agent_responding = false;
assert.strictEqual(resolveSessionTurnLifecycle(qaBubble).state, 'idle', 'pendingSentBySession must clear immediately after engineBusy flips false');
assert.strictEqual(pendingSentBySession.has('qa99999999-full'), false);

// 3. Waiting card counter anchors to waiting_since and NEVER resets forward when tool steps bump t.mtime!
const turnStart = nowSec - 28;
const waitThread1 = {{
  bubble_id: 'chat-wait777777',
  session_id: 'wait777777-full',
  agent: 'antigravity',
  title: '4K Clip Specs',
  repo_label: 'SPAREMONITOR',
  turns: 1,
  mtime: nowSec - 6,
  waiting_since: turnStart,
  is_working: true,
  turn_state: 'waiting_agent',
}};
const html1 = renderExpThreadCard(waitThread1);
assert.ok(html1.includes(`data-live-wait-since="${{turnStart}}"`), 'Waiting card should render data-live-wait-since');
assert.ok(!html1.includes('data-live-mtime='), 'Waiting card must not bind counter to volatile t.mtime');

// Tool step fires and bumps t.mtime to nowSec, even if waiting_since was omitted on a partial patch
const waitThread2 = {{ ...waitThread1, mtime: nowSec, waiting_since: 0 }};
const html2 = renderExpThreadCard(waitThread2);
assert.ok(html2.includes(`data-live-wait-since="${{turnStart}}"`), 'Tool-step mtime bump must NEVER reset waiting card counter!');

console.log('ALL_WAITING_PILL_JS_TESTS_PASSED');
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_WAITING_PILL_JS_TESTS_PASSED" in proc.stdout
