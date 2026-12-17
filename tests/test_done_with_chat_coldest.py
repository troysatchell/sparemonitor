"""Regression tests ensuring 'done with chat' advances to the coldest ready active thread and never opens a thread waiting on an agent."""
from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_JS = REPO_ROOT / "web" / "app.js"


class TestDoneWithChatColdestSelection(unittest.TestCase):
    def test_set_thread_dismissed_and_virtual_sync_route_to_coldest_ready_thread(self) -> None:
        src = APP_JS.read_text(encoding="utf-8")
        self.assertIn("function findColdestReadyActiveThread(", src)

        m_dismiss = re.search(
            r"async function setThreadDismissedState\([\s\S]*?\n    if \(briefData\) renderBriefRail\(briefData\);",
            src,
        )
        self.assertIsNotNone(m_dismiss)
        dismiss_block = m_dismiss.group(0)
        self.assertIn("findColdestReadyActiveThread(bid, briefData)", dismiss_block)
        self.assertNotIn("stableSortThreads(remaining)", dismiss_block)

        m_sync = re.search(
            r"function syncVirtualThreadBubbles\(data\) \{[\s\S]*?const newlyReadyVirtualIds = \[\];",
            src,
        )
        self.assertIsNotNone(m_sync)
        sync_block = m_sync.group(0)
        self.assertIn("findColdestReadyActiveThread(dismissedId, data)", sync_block)
        self.assertNotIn("const activeSame = activeThreads[0];", sync_block)

    def test_find_coldest_ready_active_thread_behavior_in_node(self) -> None:
        script = r"""
const fs = require("fs");
const assert = require("assert");
const src = fs.readFileSync("web/app.js", "utf8");
const m = src.match(/function findColdestReadyActiveThread\([\s\S]*?\n  \}\n\n  async function setThreadDismissedState/);
assert(m, "findColdestReadyActiveThread not found in web/app.js");
const fnBody = m[0].replace(/\n\n  async function setThreadDismissedState$/, "");

const nowSec = 200000;
Date.now = () => nowSec * 1000;

const ctx = {
  DEFAULT_CHAT_ACTIVE_TTL_SEC: 3600,
  THREAD_TEMP_RANK: { hot: 0, warm: 1, cooling: 2, cold: 3 },
  briefData: null,
  nodes: new Map(),
  virtualThreadBubbles: new Map(),
  threadSeenMap: {},
  getParkedThreadMap: () => ({ "chat-parked": true }),
  splitActiveAndExpiredThreads: (d) => ({ active: d.active || [], expired: d.expired || [], cleared: d.cleared || [] }),
  isClientThreadDismissed: (t) => Boolean(t && t.dismissed),
  isThreadExpired: (t, now, ttl) => (now - Number(t.mtime || 0)) > ttl,
  resolveThreadTurnStatus: (t) => ({ kind: t.turnKind || (t.is_working ? "waiting" : (t.is_done ? "done" : "ready")) }),
  isBubbleWaitingForAgent: (b) => Boolean(b && b.chat_digest && b.chat_digest.is_working),
  isWalkthroughPaneSuppressed: (bid) => bid === "chat-suppressed",
  isBubbleInTypedSendBeat: (bid) => bid === "chat-sending",
  computeThreadTemperatureInfo: (t) => ({ key: t.tempKey }),
  threadSeenKey: (t) => t.bubble_id,
};

const findColdest = new Function(...Object.keys(ctx), "return (" + fnBody + ");")(...Object.values(ctx));

const makeThread = (id, mtime, tempKey, extra = {}) => ({
  bubble_id: id,
  session_id: "sid-" + id,
  mtime,
  tempKey,
  virtual_bubble: {
    id,
    category: "chat",
    mtime,
    chat_digest: {
      session_id: "sid-" + id,
      mtime,
      is_working: Boolean(extra.bubbleWorking),
    },
  },
  ...extra,
});

// 1. Skips newest waiting chats & picks oldest Cold thread first, then Cooling -> Warm -> Hot
const threads = [
  makeThread("chat-waiting-newest", nowSec - 3, "warm", { is_working: true }),
  makeThread("chat-waiting-bubble", nowSec - 3500, "cold", { bubbleWorking: true }),
  makeThread("chat-suppressed", nowSec - 3400, "cold"),
  makeThread("chat-sending", nowSec - 3300, "cold"),
  makeThread("chat-parked", nowSec - 3200, "cold"),
  makeThread("chat-hot", nowSec - 90, "hot"),
  makeThread("chat-warm", nowSec - 400, "warm"),
  makeThread("chat-cooling", nowSec - 1300, "cooling"),
  makeThread("chat-cold-newer", nowSec - 2100, "cold"),
  makeThread("chat-cold-oldest", nowSec - 2900, "cold"),
];

let pool = threads.slice();
const pickedOrder = [];
for (let i = 0; i < 5; i++) {
  const res = findColdest("chat-open", { active: pool });
  assert(res, "Expected ready thread at step " + i);
  pickedOrder.push(res.id);
  pool = pool.filter((t) => t.bubble_id !== res.id);
}
assert.deepStrictEqual(pickedOrder, [
  "chat-cold-oldest",
  "chat-cold-newer",
  "chat-cooling",
  "chat-warm",
  "chat-hot",
]);

// 2. Only waiting / parked / suppressed threads left -> returns null (never opens a waiting thread!)
assert.strictEqual(findColdest("chat-open", { active: pool }), null);
"""
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"Node check failed:\n{proc.stdout}\n{proc.stderr}")

    def test_skip_chat_puts_thread_at_back_of_rotation(self) -> None:
        html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="btn-skip-chat"', html)
        self.assertIn(">skip chat</span>", html)
        self.assertLess(html.index('id="btn-done-chat"'), html.index('id="btn-skip-chat"'))

        script = r"""
const fs = require("fs");
const assert = require("assert");
const src = fs.readFileSync("web/app.js", "utf8");
const mSkip = src.match(/const SKIP_ROTATION_KEY = [\s\S]*?(?=\n  function skipCurrentChat)/);
assert(mSkip, "skip rotation helpers not found in web/app.js");
const mCold = src.match(/function findColdestReadyActiveThread\([\s\S]*?\n  \}\n\n  async function setThreadDismissedState/);
assert(mCold, "findColdestReadyActiveThread not found in web/app.js");
const fnColdBody = mCold[0].replace(/\n\n  async function setThreadDismissedState$/, "");

const nowSec = 200000;
Date.now = () => nowSec * 1000;
const storage = {};

const ctx = {
  localStorage: {
    getItem: (k) => (k in storage ? storage[k] : null),
    setItem: (k, v) => { storage[k] = String(v); },
  },
  DEFAULT_CHAT_ACTIVE_TTL_SEC: 3600,
  THREAD_TEMP_RANK: { hot: 0, warm: 1, cooling: 2, cold: 3 },
  briefData: null,
  nodes: new Map(),
  virtualThreadBubbles: new Map(),
  threadSeenMap: {},
  getParkedThreadMap: () => ({}),
  splitActiveAndExpiredThreads: (d) => ({ active: d.active || [], expired: d.expired || [], cleared: d.cleared || [] }),
  isClientThreadDismissed: (t) => Boolean(t && t.dismissed),
  isThreadExpired: (t, now, ttl) => (now - Number(t.mtime || 0)) > ttl,
  resolveThreadTurnStatus: (t) => ({ kind: t.turnKind || (t.is_working ? "waiting" : (t.is_done ? "done" : "ready")) }),
  isBubbleWaitingForAgent: (b) => Boolean(b && b.chat_digest && b.chat_digest.is_working),
  isWalkthroughPaneSuppressed: () => false,
  isBubbleInTypedSendBeat: () => false,
  computeThreadTemperatureInfo: (t) => ({ key: t.tempKey }),
  threadSeenKey: (t) => t.bubble_id,
};

const api = new Function(
  ...Object.keys(ctx),
  mSkip[0] + "\n" + fnColdBody + "\nreturn { findColdestReadyActiveThread, markThreadSkipped, clearThreadSkipped, getThreadSkipSeq };"
)(...Object.values(ctx));

const makeThread = (id, mtime, tempKey) => ({
  bubble_id: id,
  session_id: "sid-" + id,
  mtime,
  tempKey,
  virtual_bubble: {
    id,
    category: "chat",
    mtime,
    chat_digest: { session_id: "sid-" + id, mtime, is_working: false },
  },
});

const coldA = makeThread("chat-cold-a", nowSec - 3000, "cold");
const coldB = makeThread("chat-cold-b", nowSec - 2400, "cold");
const warmC = makeThread("chat-warm-c", nowSec - 400, "warm");
const hotD = makeThread("chat-hot-d", nowSec - 80, "hot");

// Skip the coldest thread (coldA), then clear a random thread (warmC) -> must NOT bounce back to coldA!
api.markThreadSkipped(coldA.bubble_id, coldA.session_id, coldA.mtime);
assert.strictEqual(
  api.findColdestReadyActiveThread(warmC.bubble_id, { active: [coldA, coldB, warmC, hotD] }).id,
  "chat-cold-b"
);

// Skip coldB too -> unskipped hotD still comes first, then FIFO skipped order: coldA before coldB!
api.markThreadSkipped(coldB.bubble_id, coldB.session_id, coldB.mtime);
assert.strictEqual(
  api.findColdestReadyActiveThread(warmC.bubble_id, { active: [coldA, coldB, warmC, hotD] }).id,
  "chat-hot-d"
);
assert.strictEqual(
  api.findColdestReadyActiveThread(hotD.bubble_id, { active: [coldA, coldB, hotD] }).id,
  "chat-cold-a"
);

// Fresh reply on coldB (newer mtime) automatically clears its skip penalty
const coldBUpdated = makeThread("chat-cold-b", coldB.mtime + 30, "hot");
assert.strictEqual(api.getThreadSkipSeq(coldBUpdated.bubble_id, coldBUpdated.session_id, coldBUpdated.mtime), 0);
assert.strictEqual(
  api.findColdestReadyActiveThread(hotD.bubble_id, { active: [coldA, coldBUpdated, hotD] }).id,
  "chat-cold-b"
);
"""
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"Node skip rotation check failed:\n{proc.stdout}\n{proc.stderr}")

    def test_done_with_chat_shows_empty_state_in_pane_instead_of_closing(self) -> None:
        src = APP_JS.read_text(encoding="utf-8")
        css = (REPO_ROOT / "web" / "styles.css").read_text(encoding="utf-8")
        self.assertIn("function showDrawerEmptyState(", src)
        self.assertIn("function renderDrawerEmptyStateBody(", src)
        self.assertIn("seems quiet...", src)
        self.assertIn("drawer.classList.add('open', 'is-empty-state');", src)
        self.assertIn("function startEmptyWhiteFirePlume(", src)
        self.assertIn("function stopEmptyWhiteFirePlume(", src)
        self.assertIn("function renderPicksDualSpeedBrailleHtml(", src)
        self.assertIn("const MAC_ICON_XY_RATIO = 9.0 / 13.65;", src)
        self.assertIn(".drawer-empty-state {", css)
        self.assertIn("#drawer.peek-window.is-empty-state .doc-search-bar", css)
        self.assertIn(".drawer-empty-fire-canvas {", css)
        self.assertIn(".rp-picks-hw-stage {", css)

        m_dismiss = re.search(
            r"async function setThreadDismissedState\([\s\S]*?\n    if \(briefData\) renderBriefRail\(briefData\);",
            src,
        )
        self.assertIsNotNone(m_dismiss)
        dismiss_block = m_dismiss.group(0)
        self.assertIn("showDrawerEmptyState({ reason: 'done_with_chat' })", dismiss_block)
        self.assertNotIn("closeDrawer();", dismiss_block)

        m_sync = re.search(
            r"function syncVirtualThreadBubbles\(data\) \{[\s\S]*?const newlyReadyVirtualIds = \[\];",
            src,
        )
        self.assertIsNotNone(m_sync)
        sync_block = m_sync.group(0)
        self.assertIn("showDrawerEmptyState({ reason: 'cleared' })", sync_block)
        self.assertNotIn("closeDrawer();", sync_block)

        m_adv = re.search(
            r"function advanceAfterChatSend\([\s\S]*?\n  \}",
            src,
        )
        self.assertIsNotNone(m_adv)
        adv_block = m_adv.group(0)
        self.assertIn("showDrawerEmptyState({ reason: 'sent' })", adv_block)

    def test_skip_chat_shows_nothing_to_look_at_screen_when_no_other_ready_chats(self) -> None:
        script = r"""
const fs = require("fs");
const assert = require("assert");
const src = fs.readFileSync("web/app.js", "utf8");
const mSkip = src.match(/const SKIP_ROTATION_KEY = [\s\S]*?(?=\n  function findColdestReadyActiveThread)/);
assert(mSkip, "skipCurrentChat block not found in web/app.js");

const storage = {};
const opened = [];
const emptyCalls = [];
const toasts = [];
let drawerHistory = ["chat-only", { id: "chat-only" }, "doc-1"];
let lockedSpotlightQueue = [{ bubble_id: "chat-only" }];

const ctx = {
  localStorage: {
    getItem: (k) => (k in storage ? storage[k] : null),
    setItem: (k, v) => { storage[k] = String(v); },
  },
  briefData: { active: [] },
  lockedSpotlightQueue,
  drawerHistory,
  soundEnabled: false,
  syncDrawerLockUI: () => {},
  syncBackButton: () => {},
  findColdestReadyActiveThread: () => null,
  openChatBubbleById: (id, opts) => { opened.push({ id, opts }); return true; },
  showDrawerEmptyState: (opts) => { emptyCalls.push(opts); },
  showToast: (msg, opts) => { toasts.push({ msg, opts }); },
  playTactileTone: () => {},
};

const api = new Function(
  ...Object.keys(ctx),
  mSkip[0] + "\nreturn { skipCurrentChat, getThreadSkipSeq, getHistory: () => drawerHistory, getQueue: () => lockedSpotlightQueue };"
)(...Object.values(ctx));

api.skipCurrentChat({ bubbleId: "chat-only", sessionId: "sid-only", mtime: 1000, title: "Only Ready Thread" });

assert.strictEqual(opened.length, 0, "Should not reopen any chat when none are ready");
assert.deepStrictEqual(emptyCalls, [{ reason: "skipped" }]);
assert.strictEqual(api.getThreadSkipSeq("chat-only", "sid-only", 1000) > 0, true);
assert.deepStrictEqual(api.getHistory(), ["doc-1"]);
assert.deepStrictEqual(api.getQueue(), []);
assert.strictEqual(toasts.length, 1);
assert.strictEqual(toasts[0].opts.actionLabel, "Undo");

// Clicking Undo clears skip state and reopens the skipped chat
toasts[0].opts.onAction();
assert.strictEqual(api.getThreadSkipSeq("chat-only", "sid-only", 1000), 0);
assert.deepStrictEqual(opened, [{ id: "chat-only", opts: { skipAck: true } }]);
"""
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"Node skip empty-state check failed:\n{proc.stdout}\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
