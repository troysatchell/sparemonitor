"""Regression tests ensuring chat threads never lose 'done with chat', 'skip chat',
Next Prompt Picks, or direct reply routing across live/universe boards or after dismiss/notification flows."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from mindboard.context import ChatExchange, ChatSession, build_live_context_board
from mindboard.prefs import PreferencesStore
from mindboard.server import (
    _thread_dismissed_timestamp,
    filter_board_dismissed_threads,
    is_thread_dismissed,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_JS = REPO_ROOT / "web" / "app.js"


def _make_session(sid: str, title: str, *, mtime: float, repo_root: str = "/tmp/demo-repo") -> ChatSession:
    return ChatSession(
        session_id=sid,
        source="antigravity",
        path=Path(f"/tmp/{sid}.jsonl"),
        mtime=mtime,
        repo_root=repo_root,
        native_title=title,
        user_messages=[f"Work on {title}"],
        exchanges=[
            ChatExchange(
                turn=1,
                ask=f"Work on {title}",
                outcome=f"Implemented {title} cleanly.",
                raw_reply=f"Implemented {title} cleanly and verified all flows.",
            )
        ],
    )


class TestChatReplyAndCloseControls(unittest.TestCase):
    def test_live_board_keeps_chat_category_and_reply_target_even_with_ai_workstream_category(self) -> None:
        now = time.time()
        s_active = _make_session("aaaa1111-2222-3333-4444-555566667777", "Active Flow", mtime=now - 5)
        s_surr = _make_session("e95c3f3b-be3b-4724-9ea5-138b24aaf4ea", "First-Run Onboarding Flow", mtime=now - 60)

        def fake_digest(sess: ChatSession, **kwargs):
            label = sess.native_title or sess.title
            digest = {
                "session_id": sess.session_id,
                "thread_title": label,
                "agent": sess.source,
                "repo": sess.repo_name,
                "repo_root": sess.repo_root,
                "age": "1m ago",
                "mtime": sess.mtime,
                "turns": 1,
                "is_working": False,
                "visuals": [],
                "latest_visual_mtime": 0.0,
                "state": f"Finished {label}",
                "goal": label,
                "latest_ask": "Yes",
                "locked": ["Done item"],
                "decisions": ["Done item"],
                "next_up": ["Verify permissions"],
                "touched_docs": [],
                "touched_code": [],
                "markdown_docs": [],
                "exchanges": [],
                "latest_turn": {"ready": True, "headline": label, "what_happened": f"Finished {label}"},
                "exp_future": {"ready": True, "plain_title": label, "prompts": []},
            }
            ai_sum = {
                "category": "product",  # Previously overwrote surrounding bubble category from 'chat' -> 'product'!
                "headline": label,
                "why_it_matters": "Important product workstream",
                "locked": ["Onboarding guide live"],
                "next_up": ["Test permissions"],
            }
            return digest, ai_sum

        with mock.patch("mindboard.context._session_digest_payload", side_effect=fake_digest):
            live = build_live_context_board(enable_ai=True, sessions=[s_active, s_surr])

        by_id = {b["id"]: b for b in live["bubbles"]}
        self.assertIn("active-chat", by_id)
        self.assertIn("chat-e95c3f3b-b", by_id)

        # Center active-chat must carry reply_target with canonical thread bubble_id
        active_b = by_id["active-chat"]
        self.assertEqual(active_b["category"], "chat")
        self.assertEqual(active_b["reply_target"]["session_id"], s_active.session_id)
        self.assertEqual(active_b["reply_target"]["agent"], "antigravity")
        self.assertEqual(active_b["reply_target"]["bubble_id"], "chat-aaaa1111-2")
        self.assertEqual(active_b["chat_digest"]["repo_root"], "/tmp/demo-repo")

        # Surrounding chat bubble must NEVER lose category='chat' or reply_target when AI returns 'product'
        surr_b = by_id["chat-e95c3f3b-b"]
        self.assertEqual(surr_b["category"], "chat")
        self.assertEqual(surr_b["title"], "First-Run Onboarding Flow")
        self.assertEqual(surr_b["reply_target"]["session_id"], s_surr.session_id)
        self.assertEqual(surr_b["reply_target"]["agent"], "antigravity")
        self.assertEqual(surr_b["reply_target"]["bubble_id"], "chat-e95c3f3b-b")

        # Insight child bubbles attached to active-chat also carry reply_target
        self.assertIn("ai-locked-1", by_id)
        self.assertEqual(by_id["ai-locked-1"]["reply_target"]["session_id"], s_active.session_id)

    def test_dismissed_threads_never_persist_or_match_generic_active_chat_slot(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / "prefs.json"
            pfile.write_text(
                json.dumps(
                    {
                        "dismissed_threads": {
                            "active-chat": now,
                            "chat-e95c3f3b-b": now,
                            "e95c3f3b-be3b-4724-9ea5-138b24aaf4ea": now,
                        }
                    }
                ),
                encoding="utf-8",
            )
            store = PreferencesStore(pfile)
            loaded = store.get()
            self.assertNotIn("active-chat", loaded["dismissed_threads"])
            self.assertIn("chat-e95c3f3b-b", loaded["dismissed_threads"])

            # Attempting to store generic slot key alongside real session_id only persists real keys
            dt = store.set_thread_dismissed(["active-chat", "chat-11112222-3", "11112222-3333-4444-5555-666677778888"], True, mtime=now)
            self.assertNotIn("active-chat", dt)
            self.assertIn("chat-11112222-3", dt)
            self.assertIn("11112222-3333-4444-5555-666677778888", dt)

        # Even if a raw map still has a stale "active-chat" key, it must NEVER cross-dismiss another session
        legacy_dm = {"active-chat": now, "e95c3f3b-be3b-4724-9ea5-138b24aaf4ea": now}
        self.assertEqual(
            _thread_dismissed_timestamp(legacy_dm, bubble_id="active-chat", session_id="other-session-id-9999"),
            0.0,
        )
        self.assertFalse(
            is_thread_dismissed(legacy_dm, bubble_id="active-chat", session_id="other-session-id-9999", mtime=now - 5)
        )
        self.assertTrue(
            is_thread_dismissed(legacy_dm, bubble_id="active-chat", session_id="e95c3f3b-be3b-4724-9ea5-138b24aaf4ea", mtime=now - 5)
        )

        # filter_board_dismissed_threads removes dismissed session's active-chat & insight children, keeps other sessions
        board = {
            "id": "live",
            "bubbles": [
                {"id": "active-chat", "category": "chat", "mtime": now - 5, "chat_digest": {"session_id": "e95c3f3b-be3b-4724-9ea5-138b24aaf4ea"}},
                {"id": "ai-locked-1", "category": "product", "mtime": now - 5, "chat_digest": {"session_id": "e95c3f3b-be3b-4724-9ea5-138b24aaf4ea"}},
                {"id": "chat-other-1234", "category": "chat", "mtime": now - 5, "chat_digest": {"session_id": "other-session-id-9999"}},
            ],
            "links": [
                {"source": "active-chat", "target": "ai-locked-1"},
                {"source": "active-chat", "target": "chat-other-1234"},
            ],
        }
        filtered = filter_board_dismissed_threads(board, legacy_dm)
        kept_ids = [b["id"] for b in filtered["bubbles"]]
        self.assertEqual(kept_ids, ["chat-other-1234"])
        self.assertEqual(filtered["links"], [])

    def test_frontend_chat_helpers_and_drawer_controls_never_lose_close_or_reply_in_node(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")

        src = APP_JS.read_text(encoding="utf-8")

        # Verify renderDrawer auto-recovers dockRouteMode to 'chat' on non-editable chat bubbles even with preserveMode=true
        self.assertIn("const effRt = resolveBubbleReplyTarget(b);", src)
        self.assertIn("} else if (!canEditDoc) {\n      dockRouteMode = 'chat';\n    }", src)

        s_helpers = src.index("  const NON_THREAD_SLOT_IDS = new Set(")
        e_helpers = src.index("  function resolveSessionTurnLifecycle(", s_helpers)
        helpers_src = src[s_helpers:e_helpers]

        s_sync_btn = src.index("  function syncDoneChatButton(b) {")
        e_sync_btn = src.index("\n  if (skipChatBtn) {", s_sync_btn)
        sync_btn_src = src[s_sync_btn:e_sync_btn]

        s_dock = src.index("  function syncComposerSendButtonState(b, { canEditDoc } = {}) {")
        e_dock = src.index("  const routeChatBtn = document.getElementById('btn-route-chat');", s_dock)
        dock_src = src[s_dock:e_dock]

        harness = (
            r"""
const assert = require('assert');
function makeBtn() {
  const classes = new Set();
  const attrs = {};
  return {
    style: { display: 'none' },
    dataset: {},
    innerHTML: '',
    textContent: '',
    title: '',
    classList: {
      add: (...cs) => cs.forEach((c) => classes.add(c)),
      remove: (...cs) => cs.forEach((c) => classes.delete(c)),
      toggle: (c, f) => { if (f) classes.add(c); else classes.delete(c); },
      contains: (c) => classes.has(c),
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    removeAttribute: (k) => { delete attrs[k]; },
    getAttribute: (k) => attrs[k],
  };
}
const skipChatBtn = makeBtn();
const doneChatBtn = makeBtn();
const jumpEditorBtn = makeBtn();
const jumpEditorLogoEl = makeBtn();
const sendBtn = makeBtn();
const aiInput = { value: '', placeholder: '' };
const ctxRow = makeBtn();
const routeSwitch = makeBtn();
const btnChat = makeBtn();
const btnDoc = makeBtn();

global.document = {
  getElementById(id) {
    if (id === 'ai-send-btn') return sendBtn;
    if (id === 'ai-prompt-input') return aiInput;
    if (id === 'ai-ctx-row') return ctxRow;
    if (id === 'dock-route-switch') return routeSwitch;
    if (id === 'btn-route-chat') return btnChat;
    if (id === 'btn-route-doc') return btnDoc;
    return null;
  },
};

const AGENT_LOGO_URIS = { antigravity: 'data:image/png;base64,abc', claude: 'data:image/png;base64,def' };
let dockRouteMode = 'doc'; // Simulate worst-case stale 'doc' mode before chat renders!
function escapeHtml(s) { return String(s || ''); }
function getChatDisplayTitle(b) { return (b && (b.full_title || b.title)) || 'Active chat'; }
function normalizeAgentKey(a) { return String(a || 'antigravity').toLowerCase(); }
function agentDisplayName(a) { return a === 'claude' ? 'Claude Code' : 'Antigravity'; }
function agentLogoPngSrc(a) { return `/logos/${a}.png`; }
function agentLogoHtml(a) { return `<span class="logo-${a}"></span>`; }
function getComposerImages() { return []; }
function isBubbleInTypedSendBeat() { return false; }
const activeTypedSendByBubble = new Map();
function syncDrawerToolbarTier() {}

"""
            + helpers_src
            + "\n"
            + sync_btn_src
            + "\n"
            + dock_src
            + r"""

// 1. Stale live-board chat bubble with wrong category ('product') and missing reply_target:
//    MUST still be recognized as a chat thread, show done/skip/jump, AND route composer to 'Reply to Antigravity…' / 'send to'!
const brokenLiveBubble = {
  id: 'chat-e95c3f3b-b',
  title: 'First-Run Onboarding Flow',
  full_title: 'First-Run Onboarding Flow',
  category: 'product',
  doc_path: '',
  mtime: 1797545000,
  chat_digest: {
    session_id: 'e95c3f3b-be3b-4724-9ea5-138b24aaf4ea',
    agent: 'antigravity',
    repo_root: '/Users/dev/repos/sparemonitor',
    mtime: 1797545000,
  },
};
assert.strictEqual(isChatThreadBubble(brokenLiveBubble), true);
const synthRt = resolveBubbleReplyTarget(brokenLiveBubble);
assert(synthRt && synthRt.session_id === 'e95c3f3b-be3b-4724-9ea5-138b24aaf4ea' && synthRt.agent === 'antigravity');

syncDoneChatButton(brokenLiveBubble);
assert.strictEqual(doneChatBtn.style.display, 'inline-flex', 'done with chat must stay visible');
assert.strictEqual(skipChatBtn.style.display, 'inline-flex', 'skip chat must stay visible');
assert.strictEqual(jumpEditorBtn.style.display, 'inline-flex', 'jump to must stay visible');
assert.strictEqual(doneChatBtn.dataset.bid, 'chat-e95c3f3b-b');

dockRouteMode = 'doc';
syncDockModeUI(brokenLiveBubble, false, []);
assert.strictEqual(dockRouteMode, 'chat', 'dockRouteMode must recover to chat for non-editable chat threads');
assert.strictEqual(aiInput.placeholder, 'Reply to Antigravity…');
assert(sendBtn.innerHTML.includes('send to'), 'send button must show send to, not ask');

// 2. active-chat slot bubble normalizes dataset.bid to canonical chat-<sid[:10]>
const activeSlotBubble = {
  id: 'active-chat',
  title: 'Active Flow',
  category: 'chat',
  doc_path: '',
  chat_digest: {
    session_id: '92d4a71d-9fb9-45e8-9190-116fb5fe5f69',
    agent: 'antigravity',
  },
};
syncDoneChatButton(activeSlotBubble);
assert.strictEqual(doneChatBtn.style.display, 'inline-flex');
assert.strictEqual(doneChatBtn.dataset.bid, 'chat-92d4a71d-9');
assert.strictEqual(skipChatBtn.dataset.bid, 'chat-92d4a71d-9');

// 3. Pop-in .md artifact: done/skip remain chat-only (hidden), jump stays visible, manual doc mode respected!
const popInDoc = {
  id: 'art-e95c3f-plan',
  title: 'Onboarding Plan',
  category: 'product',
  doc_path: 'plan.md',
  reply_target: { session_id: 'e95c3f3b-be3b-4724-9ea5-138b24aaf4ea', agent: 'antigravity' },
};
assert.strictEqual(isChatThreadBubble(popInDoc), false);
syncDoneChatButton(popInDoc);
assert.strictEqual(doneChatBtn.style.display, 'none', 'done with chat must remain chat-only on .md artifacts');
assert.strictEqual(skipChatBtn.style.display, 'none', 'skip chat must remain chat-only on .md artifacts');
assert.strictEqual(jumpEditorBtn.style.display, 'inline-flex', 'jump to stays visible on pop-in artifacts');
dockRouteMode = 'doc';
syncDockModeUI(popInDoc, true, []);
assert.strictEqual(dockRouteMode, 'doc', 'editable pop-in .md doc still honors manual doc mode');
assert.strictEqual(sendBtn.textContent, 'ask / edit');

// 4. surrounding-hub (no session_id): not a dismissible chat thread
const hubBubble = { id: 'surrounding-hub', title: 'Surrounding Chats', category: 'chat', chat_threads: [] };
assert.strictEqual(isChatThreadBubble(hubBubble), false);
syncDoneChatButton(hubBubble);
assert.strictEqual(doneChatBtn.style.display, 'none');
assert.strictEqual(skipChatBtn.style.display, 'none');
"""
        )

        proc = subprocess.run(
            [node_bin, "-e", harness],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"Node check failed:\n{proc.stdout}\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
