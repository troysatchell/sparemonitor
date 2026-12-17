"""Regression tests for instant oneshot turn synthesis & unfrozen right-pane refreshes."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mindboard import ai_config, ai_engine

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_JS = REPO_ROOT / "web" / "app.js"


class TestOneshotFastLoading(unittest.TestCase):
    def test_auto_mode_fuses_anthropic_streaming_and_flushes_what_changed_midstream(self) -> None:
        """In default auto routing, What Just Changed + Next Prompt Picks stream in ONE Anthropic pass with mid-stream flush."""
        old_cfg = ai_config.get_ai_config_path()
        fake_cache: dict[str, dict] = {}
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "ai_providers.json"
                ai_config.set_ai_config_path(cfg_path)
                ai_config.update_ai_config({
                    "providers": {
                        "anthropic": {"enabled": True, "api_key": "test-fake-anthropic-key-1234", "model": "claude-haiku-4-5-20251001"},
                        "ollama": {"enabled": True},
                    },
                    "routing": {
                        "next_prompt_picks": {"provider": "auto", "model": ""},
                        "summaries": {"provider": "auto", "model": ""},
                    },
                })
                ai_engine.reload_ai_config()

                pairs = [
                    ("Remove (N img) from buttons", "Removed image count suffix from buttons in app.js."),
                    ("this button is still upper cas, as well as the tab enhance", "Lowercased send and tab enhance buttons in app.js and index.html."),
                ]
                midstream_tb_seen = threading.Event()
                allow_finish = threading.Event()
                ready_calls: list[float] = []

                def _fake_anthropic_stream(api_key, system, prompt, *, max_tokens=900, model="", on_chunk=None):
                    # Short-prompt oneshot must route to the 75%-smaller MICRO_SHORT_ASK_FUSED_SYSTEM_PROMPT with tight 420-token budget!
                    self.assertEqual(system, ai_engine.MICRO_SHORT_ASK_FUSED_SYSTEM_PROMPT)
                    self.assertEqual(max_tokens, 420)
                    # Oneshot prompt must NOT drag in Turn-1 origin/previous context bloat
                    self.assertIn("[FAST ONESHOT TURN — SHORT PROMPT TURBO]", prompt)
                    self.assertNotIn("[CONVERSATION ORIGIN]", prompt)
                    self.assertNotIn("[PREVIOUS CONTEXT ONLY", prompt)
                    head = json.dumps({
                        "headline": "Lowercased send and enhance buttons",
                        "what_happened": "Lowercased the send and tab enhance buttons across active states.",
                        "bullets": [
                            "Lowercased send button label and active states",
                            "Lowercased tab enhance button in index and app",
                        ],
                        "decision": "Check both buttons in the right pane composer.",
                        "plain_title": "Lowercase Send and Enhance Buttons",
                        "is_done": False,
                        "prompts": [
                            {"label": "Check edge cases", "prompt": "Double-check all send button states to make sure none remain uppercase."},
                            {"label": "Not working yet", "prompt": "The lowercase button update is not showing right yet. Can you inspect what is running?"},
                            {"label": "Show flow", "prompt": "Draw a quick high-level flowchart here in chat showing how you handled my button casing request."},
                            {"label": "Looks good, wrap", "prompt": "Both buttons look lowercase now. Go ahead and commit these changes."},
                        ],
                    })
                    split_idx = head.index('"plain_title"') + len('"plain_title":')
                    if on_chunk:
                        on_chunk(head[:split_idx])
                    # Verify mid-stream What Just Changed is ALREADY cached before stream finishes!
                    tb_k = ai_engine._turn_brief_cache_key("sess-oneshot-9999", pairs)
                    if tb_k in fake_cache:
                        midstream_tb_seen.set()
                    allow_finish.wait(timeout=2.0)
                    if on_chunk:
                        on_chunk(head)
                    return head

                with patch("mindboard.ai_engine._detect_ollama_model", return_value="qwen3:8b"), \
                     patch("mindboard.ai_engine._load_cache", return_value=fake_cache), \
                     patch("mindboard.ai_engine._save_cache_entry", side_effect=lambda k, v: fake_cache.__setitem__(k, v)), \
                     patch("mindboard.ai_engine._stream_anthropic_text", side_effect=_fake_anthropic_stream) as stream_mock:
                    tb_init, tf_init = ai_engine.synthesize_active_turn_fused(
                        "sess-oneshot-9999",
                        pairs,
                        ["web/app.js", "web/index.html"],
                        all_asks=[p[0] for p in pairs],
                        source_turns=2,
                        source_mtime=100.0,
                        repo_name="mindboard",
                        on_ready=lambda: ready_calls.append(time.time()),
                    )
                    self.assertFalse(tb_init["ready"])
                    self.assertFalse(tf_init["ready"])
                    self.assertTrue(midstream_tb_seen.wait(timeout=1.5), "What Just Changed must flush mid-stream before prompts finish")
                    allow_finish.set()

                    deadline = time.time() + 2.0
                    tf_k = ai_engine._thread_future_cache_key("sess-oneshot-9999", pairs, all_asks=[p[0] for p in pairs], source_turns=2)
                    while time.time() < deadline and tf_k not in fake_cache:
                        time.sleep(0.02)

                    self.assertEqual(stream_mock.call_count, 1)
                    self.assertIn(tf_k, fake_cache)
                    self.assertEqual(fake_cache[tf_k]["provider"], "anthropic")
                    self.assertEqual(fake_cache[tf_k]["plain_title"], "Lowercase Send and Enhance Buttons")
                    self.assertEqual(len(fake_cache[tf_k]["prompts"]), 4)
        finally:
            ai_config.set_ai_config_path(old_cfg)
            ai_engine.reload_ai_config()

    def test_force_sync_coalesces_with_inflight_without_duplicate_llm_call(self) -> None:
        """Concurrent /api/thread-future force_sync waits on an in-flight worker instead of launching a 2nd duplicate LLM call."""
        fake_cache: dict[str, dict] = {}
        call_count = 0
        pairs = [("Lowercase both buttons", "Lowercased send and enhance buttons cleanly across web/app.js.")]
        tb_key = ai_engine._turn_brief_cache_key("sess-coalesce-1234", pairs)

        def _slow_llm(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            time.sleep(0.18)
            return {
                "headline": "Buttons lowercased",
                "what_happened": "Lowercased both buttons.",
                "bullets": ["Lowercased send and enhance buttons"],
                "decision": "Verify buttons in right pane.",
            }

        with patch("mindboard.ai_engine.resolve_task_providers", return_value=[("ollama", "qwen3:8b", "")]), \
             patch("mindboard.ai_engine._load_cache", return_value=fake_cache), \
             patch("mindboard.ai_engine._save_cache_entry", side_effect=lambda k, v: fake_cache.__setitem__(k, v)), \
             patch("mindboard.ai_engine._call_llm_json", side_effect=_slow_llm):
            stub = ai_engine.get_cached_turn_brief("sess-coalesce-1234", pairs, trigger_async=True)
            self.assertFalse(stub["ready"])
            # Immediately invoke force_sync while async worker is still in-flight
            sync_res = ai_engine.get_cached_turn_brief("sess-coalesce-1234", pairs, force_sync=True)
            self.assertIsNotNone(sync_res)
            self.assertTrue(sync_res["ready"])
            self.assertEqual(sync_res["headline"], "Buttons lowercased")
            self.assertEqual(call_count, 1, "force_sync must coalesce onto in-flight worker with zero duplicate LLM calls")
            self.assertIn(tb_key, fake_cache)

    def test_prompt_length_scales_micro_vs_full_tier_and_chat_saves_skip_doc_gen(self) -> None:
        """Short user prompts activate is_micro_short_ask, while long specs or Option A/B turns keep full synthesis; chat saves don't bump doc generation."""
        short_ctx = ai_engine._build_turn_prompt_context(
            [("make the send button lowercase", "Lowercased the send button in web/app.js and web/index.html.")],
            ["web/app.js"],
            fused_mode=True,
        )
        self.assertTrue(short_ctx["is_micro_short_ask"])
        self.assertTrue(short_ctx["is_compact_oneshot"])

        # Long multi-paragraph prompt stays on full tier
        long_ask = "Please redesign the multi-stage architecture for our background job queue " * 4
        long_ctx = ai_engine._build_turn_prompt_context(
            [(long_ask, "Implemented the multi-stage queue redesign across server.py and worker.py.")],
            ["mindboard/server.py"],
            fused_mode=True,
        )
        self.assertFalse(long_ctx["is_micro_short_ask"])

        # Short ask whose reply ends with Option A / Option B choices stays on full tier so option mirroring laws run
        opts_ctx = ai_engine._build_turn_prompt_context(
            [("fix button style", "I see two ways:\n- Option A: lowercase all pills\n- Option B: only composer pills\nWhich do you prefer?")],
            ["web/app.js"],
            fused_mode=True,
        )
        self.assertFalse(opts_ctx["is_micro_short_ask"])

        # Saving chat cache keys must NOT bump get_doc_ai_generation() (so _on_ai_ready skips .md board rescans!)
        fake_cache: dict[str, dict] = {}
        with patch("mindboard.ai_engine._load_cache", return_value=fake_cache), \
             patch("mindboard.ai_engine._flush_cache_to_disk"):
            g0 = ai_engine.get_doc_ai_generation()
            ai_engine._save_cache_entry("turnbrief7:abc:123", {"headline": "x"})
            ai_engine._save_cache_entry("tfuture19:abc:123", {"plain_title": "x"})
            self.assertEqual(ai_engine.get_doc_ai_generation(), g0)
            ai_engine._save_cache_entry("doc:README.md:123", {"headline": "doc"})
            self.assertEqual(ai_engine.get_doc_ai_generation(), g0 + 1)

    def test_frontend_inflight_poll_never_hides_sse_picks_and_composer_focus_never_freezes_body(self) -> None:
        """Background expInflightSessions never masks ready SSE picks, and focusing #ai-prompt-input never freezes #d-body."""
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")

        app_js = APP_JS.read_text(encoding="utf-8")
        self.assertIn("const expForceRefreshSessions = new Set();", app_js)
        self.assertIn("function isDrawerBodyInlineEditLocked()", app_js)
        self.assertIn("if (expForceRefreshSessions.has(sid)) return [];", app_js)
        self.assertNotIn("if (expInflightSessions.has(sid)) return [];", app_js)
        self.assertIn("const isCurrentBoardPatch = patch.board_id === currentBoardId;", app_js)

        # Extract real production functions and verify behavior in Node
        lock_start = app_js.index("  function isEditableDrawerTarget(el) {")
        lock_end = app_js.index("  function isPaneEffectivelyLocked() {", lock_start)
        lock_src = app_js[lock_start:lock_end]

        picks_start = app_js.index("  function isExpFutureFreshForBubble(b) {")
        picks_end = app_js.index("  function acceptAutocompletePrompt(", picks_start)
        picks_src = app_js[picks_start:picks_end]

        probe = f"""
const assert = require('assert');
let selectedId = 'chat-7a32229e';
let docMode = 'simple';
let docDirty = false;
let drawerComposerArmed = true;
let expLastLeadingPickCategory = '';
let expLastAutocompleteCategory = '';
const expPickOrderByKey = new Map();
const expInflightSessions = new Set(['7a32229e-9e2b-47a6']);
const expForceRefreshSessions = new Set();
const pendingSentBySession = new Map();
const localStorage = {{ getItem: () => null, setItem: () => {{}} }};

const promptInp = {{ id: 'ai-prompt-input', tagName: 'TEXTAREA', value: '' }};
const qaOtherInp = {{ id: '', tagName: 'INPUT', type: 'text', value: '' }};
const dBodyEl = {{
  contains: (el) => el === qaOtherInp,
  querySelectorAll: () => [qaOtherInp],
}};
const drawer = {{
  classList: {{ contains: (c) => c === 'open' }},
  contains: (el) => el === promptInp || el === qaOtherInp,
  querySelectorAll: () => [qaOtherInp],
}};
const document = {{
  activeElement: promptInp,
  getElementById: (id) => (id === 'ai-prompt-input' ? promptInp : (id === 'd-body' ? dBodyEl : null)),
}};
function isRightPaneDictating() {{ return false; }}

{lock_src}
{picks_src}

function getSelectedBubbleData() {{ return bubble; }}

const bubble = {{
  id: 'chat-7a32229e',
  title: 'Lowercase Send and Enhance Buttons',
  category: 'chat',
  chat_digest: {{
    session_id: '7a32229e-9e2b-47a6',
    turns: 2,
    mtime: 1000,
    is_working: false,
    exp_future: {{
      session_id: '7a32229e-9e2b-47a6',
      turn_sig: 'tfuture19:7a32229e:abc',
      source_turns: 2,
      source_mtime: 1000,
      ready: true,
      is_stale: false,
      plain_title: 'Lowercase Send and Enhance Buttons',
      prompts: [
        {{ label: 'Check edge cases', prompt: 'Double-check all button states.' }},
        {{ label: 'Not working yet', prompt: 'Inspect live button state.' }},
        {{ label: 'Walk me through', prompt: 'Draw a quick flowchart in chat.' }},
        {{ label: 'Looks good, wrap', prompt: 'Commit these button changes.' }},
      ],
    }},
  }},
}};

// 1. Even with #ai-prompt-input focused & armed, isDrawerTypingLocked() protects against pane-hijack
//    while isDrawerBodyInlineEditLocked() stays FALSE so #d-body updates immediately!
assert.strictEqual(isDrawerTypingLocked(), true);
assert.strictEqual(isDrawerBodyInlineEditLocked(), false);

// 2. Focusing an inline input INSIDE #d-body DOES lock #d-body against overwrite
document.activeElement = qaOtherInp;
assert.strictEqual(isDrawerBodyInlineEditLocked(), true);
document.activeElement = promptInp;
assert.strictEqual(isDrawerBodyInlineEditLocked(), false);

// 3. Background expInflightSessions MUST NOT hide fresh SSE-delivered Next Prompt Picks!
const slots = getSplitExpPromptSlots(bubble);
assert.strictEqual(slots.cards.length, 3);
assert.ok(slots.autocomplete && slots.autocomplete.prompt);

// 4. Explicit force-refresh (↻ click) DOES hide stale picks until refresh returns
expForceRefreshSessions.add('7a32229e-9e2b-47a6');
assert.strictEqual(getSplitExpPromptSlots(bubble).cards.length, 0);
console.log('ALL_ONESHOT_CHECKS_PASSED');
"""
        proc = subprocess.run([node_bin, "-e", probe], capture_output=True, text=True, check=True)
        self.assertIn("ALL_ONESHOT_CHECKS_PASSED", proc.stdout)

    def test_briefing_and_sync_future_use_fused_synthesis_so_what_changed_never_lags_picks(self) -> None:
        """build_overnight_briefing must invoke synthesize_active_turn_fused (never picks-only get_cached_thread_future) and compute_session_future_sync must forward on_ai_ready."""
        from mindboard import context

        now = time.time()
        sess = context.ChatSession(
            session_id="sess-fused-brief-1234",
            source="antigravity",
            path=Path("/tmp/transcript.jsonl"),
            mtime=now - 10,
            repo_root="/tmp/demo",
            user_messages=["Clean up paths"],
            decisions=[],
            touched_files=["mindboard/ai_engine.py"],
            exchanges=[
                context.ChatExchange(
                    turn=1,
                    ask="Clean up paths",
                    outcome="Removed hardcoded paths in ai_engine.py and added .env to .gitignore.",
                    raw_reply="Removed hardcoded paths in ai_engine.py and added .env to .gitignore.",
                )
            ],
        )
        fake_ub = {
            "workspace_root": "/tmp/demo",
            "live_previews": [],
            "clusters": [{"id": "proj-demo", "label": "DEMO"}],
            "bubbles": [
                {
                    "id": "chat-sess-fused",
                    "title": "Clean up paths",
                    "full_title": "Clean up paths",
                    "category": "chat",
                    "cluster": "proj-demo",
                    "mtime": now - 10,
                    "chat_digest": {
                        "session_id": sess.session_id,
                        "agent": "antigravity",
                        "is_working": False,
                        "turns": 1,
                        "latest_ask": "Clean up paths",
                        "latest_turn": {"ready": False, "synthesizing": True},
                        "exp_future": {"ready": False, "is_stale": True, "prompts": []},
                    },
                }
            ],
        }
        fused_stub_tb = {
            "headline": "Hardcoded paths removed",
            "what_happened": "Removed hardcoded paths and ignored .env.",
            "bullets": ["Removed hardcoded paths", "Added env to gitignore"],
            "decision": "Check live settings.",
            "ready": True,
            "is_stale": False,
            "synthesizing": False,
        }
        fused_stub_tf = {
            "session_id": sess.session_id,
            "plain_title": "Clean Up Hardcoded Paths",
            "plain_where": "Check live settings.",
            "prompts": [{"label": "Verify", "prompt": "Double-check env loading."}],
            "ready": True,
            "is_stale": False,
            "source_turns": 1,
            "source_mtime": round(sess.mtime, 2),
        }

        with patch("mindboard.context.discover_recent_chats", return_value=[sess]), \
             patch("mindboard.context.synthesize_active_turn_fused", return_value=(fused_stub_tb, fused_stub_tf)) as fused_mock, \
             patch("mindboard.context.get_cached_thread_future") as split_tf_mock:
            context.build_overnight_briefing([], universe_board=fake_ub, enable_ai=True, trigger_ai_async=True)
            self.assertEqual(fused_mock.call_count, 1, "build_overnight_briefing must use fused synthesis on completed turns")
            self.assertEqual(split_tf_mock.call_count, 0, "build_overnight_briefing must NOT call picks-only get_cached_thread_future on completed turns")
            self.assertTrue(fake_ub["bubbles"][0]["chat_digest"]["latest_turn"]["ready"])
            self.assertEqual(fake_ub["bubbles"][0]["chat_digest"]["latest_turn"]["headline"], "Hardcoded paths removed")

        # Also verify compute_session_future_sync forwards on_ai_ready for mid-stream flush
        cb = lambda: None
        with patch("mindboard.context.discover_recent_chats", return_value=[sess]), \
             patch("mindboard.context.synthesize_active_turn_fused", return_value=(fused_stub_tb, fused_stub_tf)) as fused_sync_mock:
            out = context.compute_session_future_sync(sess.session_id, on_ai_ready=cb)
            self.assertTrue(out["ok"])
            self.assertIs(fused_sync_mock.call_args.kwargs.get("on_ready"), cb)


if __name__ == "__main__":
    unittest.main()
