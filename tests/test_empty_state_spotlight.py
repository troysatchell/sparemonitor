"""Regression tests ensuring the 'seems quiet...' empty pane stays calm while agents are still
working, and immediately opens any thread ready for the user even while its results/summary are still loading."""
from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_JS = REPO_ROOT / "web" / "app.js"


class TestEmptyStateSpotlightGuard(unittest.TestCase):
    def test_app_js_wires_empty_pane_guards_across_spotlight_and_pending_sync(self) -> None:
        src = APP_JS.read_text(encoding="utf-8")
        self.assertIn("function isDrawerEmptyStateOpen()", src)
        self.assertIn("function isEmptyStateAutoOpenBlocked()", src)
        self.assertIn("const emptyPaneOpen = isDrawerEmptyStateOpen();", src)
        self.assertIn("const pendingEmptyPane = isDrawerEmptyStateOpen();", src)
        self.assertIn("&& curLoadingSummary\n          && incomingLoadingSummary", src)
        self.assertIn("&& pendingCurLoading\n        && pendingIncomingLoading", src)
        self.assertIn("(curLoadingSummary || isEmptyPane)", src)

    def test_empty_pane_stays_open_while_working_or_loading_and_opens_when_ready_in_node(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")

        app_js = APP_JS.read_text(encoding="utf-8")

        # Extract live production helpers from web/app.js
        s_idx = app_js.index("  function isBubbleLoadingSummary(b) {")
        e_idx = app_js.index("  function markChatBubbleWorkingLive(", s_idx)
        prod_helpers = app_js[s_idx:e_idx]

        # Extract live production chat_spotlight listener body
        cs_marker = "    es.addEventListener('chat_spotlight', (ev) => {"
        cs_end_marker = "\n    es.addEventListener('doc_spotlight', (ev) => {"
        cs_start = app_js.index(cs_marker)
        cs_end = app_js.index(cs_end_marker, cs_start)
        chat_spotlight_src = app_js[cs_start:cs_end]

        # Extract live production hasActiveUnsentDraft
        draft_start = app_js.index("  function hasActiveUnsentDraft() {")
        draft_end = app_js.index("\n  // =========================================================================\n  // COMPOSER IMAGE DROP", draft_start)
        has_draft_src = app_js[draft_start:draft_end]

        harness = (
            r"""
const assert = require('assert');
const nowSec = Math.floor(Date.now() / 1000);
const currentBoardId = 'universe';
const nodes = new Map();
const virtualThreadBubbles = new Map();
const expInflightSessions = new Set();
const closedPickBubbleUntil = new Map();
const pendingSentBySession = new Map();
const userPinnedWaitingByBubble = new Map();
let selectedId = null;
let drawerLocked = false;
let docDirty = false;
let typingLocked = false;
let lockedSpotlightQueue = [];
let pendingChatSpotlight = null;
let briefData = { active: [] };
let emptyBodyRenders = 0;
let briefRefreshes = 0;
const toasts = [];
const pulses = [];
const skippedIds = new Set();

const drawerClasses = new Set(['open', 'is-empty-state']);
const drawer = {
  dataset: {},
  classList: {
    contains: (c) => drawerClasses.has(c),
    add: (...cs) => cs.forEach((c) => drawerClasses.add(c)),
    remove: (...cs) => cs.forEach((c) => drawerClasses.delete(c)),
  },
};

// Simulate leftover hidden text in the right-pane prompt input from a previous chat!
const aiPromptInputEl = { value: 'leftover hidden draft from previous chat' };
const document = {
  activeElement: null,
  getElementById: (id) => (id === 'cal-f-title' ? { value: '' } : null),
};

function getComposerImages() { return []; }
function hasDrawerChatDraftOrFocus() { return false; }
function resolveSessionTurnLifecycle(b) {
  const d = (b && b.chat_digest) || {};
  if (d.is_working) return { state: 'working' };
  if (d.turn_stopped) return { state: 'stopped' };
  return { state: 'idle' };
}
function isClientThreadDismissed() { return false; }
function isWalkthroughPaneSuppressed() { return false; }
function isBubbleInTypedSendBeat() { return false; }
function isBubbleWaitingForAgent(b) {
  const d = (b && b.chat_digest) || {};
  return Boolean(d.is_working || (d.exp_future && d.exp_future.agent_responding));
}
function isChatReadyForUser(b) {
  if (!b || b.category !== 'chat' || !b.chat_digest) return false;
  if (isBubbleWaitingForAgent(b)) return false;
  const d = b.chat_digest;
  const lt = d.latest_turn || {};
  const hasCompleted = (d.exchanges || []).some((ex) => String((ex && ex.outcome) || '').trim().length > 20);
  return Boolean(lt.ready || hasCompleted || d.needs_user_input);
}
function getSelectedBubbleData(id = selectedId) {
  if (!id) return null;
  if (nodes.has(id)) return nodes.get(id).data;
  return virtualThreadBubbles.get(id) || null;
}
function getParkedThreadMap() { return {}; }
function isDrawerTypingLocked() { return typingLocked; }
function getChatDisplayTitle(b) { return (b && (b.full_title || b.title)) || 'Active chat'; }
function getThreadSkipSeq(bid) { return skippedIds.has(bid) ? 1 : 0; }
function shouldHoldChatSpotlight() { return false; }
function findNextReadyChatBubble() { return { id: 'chat-unrelated-other', skipTier: 0 }; }
function markChatBubbleWorkingLive(bid) {
  const b = getSelectedBubbleData(bid);
  if (b && b.chat_digest) {
    b.chat_digest.is_working = true;
    if (b.chat_digest.latest_turn) b.chat_digest.latest_turn.ready = false;
  }
}
let briefRailOpen = false;
function renderBriefRail() {}
function updateBriefChrome() {}
function renderDrawerEmptyStateBody() { emptyBodyRenders += 1; }
function renderDrawer() {}
function renderExpAutocompleteUI() {}
function closeFocusedPaneForExternalSend() { return false; }
function maybeAutoSwitchFromWaitingPane() { return false; }
function deferOpenDrawerRefresh() {}
function openChatBubbleById(bid) {
  if (!nodes.has(bid) && !virtualThreadBubbles.has(bid)) return false;
  selectedId = bid;
  drawerClasses.delete('is-empty-state');
  drawerClasses.add('open');
  pendingLoadingSpotlights.delete(bid);
  lockedSpotlightQueue = lockedSpotlightQueue.filter((q) => q.bubble_id !== bid);
  return true;
}
function triggerPulse(bid) { pulses.push(bid); }
function showToast(msg) { toasts.push(msg); }
function scheduleBriefRefresh() { briefRefreshes += 1; }
function enqueueLockedSpotlight(entry) {
  if (!entry || !entry.bubble_id || entry.bubble_id === selectedId) return;
  lockedSpotlightQueue.push(entry);
}

"""
            + prod_helpers
            + "\n"
            + has_draft_src
            + r"""

const listeners = {};
const es = {
  addEventListener: (name, fn) => { listeners[name] = fn; },
};
"""
            + chat_spotlight_src
            + r"""

function fireSpotlight(payload) {
  listeners['chat_spotlight']({ data: JSON.stringify({ board_id: 'universe', ...payload }) });
}

function makeChat(id, title, { ready = false, synthesizing = false, working = false, needsInput = false, outcome = 'Done with plenty of implementation details here.', mtime = nowSec } = {}) {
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
      needs_user_input: needsInput,
      pending_questions: needsInput ? [{ question: 'Pick one', options: ['A', 'B'] }] : [],
      turn_stopped: false,
      ai_status: synthesizing ? 'synthesizing' : (ready ? 'ready' : 'local'),
      exchanges: outcome ? [{ turn: 2, ask: 'Do X', outcome }] : [{ turn: 2, ask: 'Do X', outcome: '' }],
      latest_turn: { ready, synthesizing, mtime, what_happened: ready ? 'Finished ' + title : '' },
      exp_future: {},
    },
  };
}

// 0. Hidden leftover draft text must NOT register as an active unsent draft while on empty state!
assert.strictEqual(isDrawerEmptyStateOpen(), true);
assert.strictEqual(hasActiveUnsentDraft(), false, 'Hidden prompt input on empty state must not count as active draft');

// 1. User sends a prompt in the IDE on an EXISTING chat while on "Nothing to look at right now"
nodes.set('chat-ide', { data: makeChat('chat-ide', 'IDE Prompt Chat', { working: true, ready: false, synthesizing: false, outcome: '' }) });
fireSpotlight({
  bubble_id: 'chat-ide',
  title: 'IDE Prompt Chat',
  turn: 3,
  mtime: nowSec,
  is_user_prompt: true,
  is_working: true,
  needs_user_input: false,
  is_new_visual: false,
  summary_loading: false,
  summary_ready: false,
});
assert.strictEqual(selectedId, null, 'Sending a prompt in the IDE must keep selectedId null');
assert.strictEqual(isDrawerEmptyStateOpen(), true, 'Must remain on the empty state screen while agent works');
assert.strictEqual(pendingChatSpotlight, null, 'Must not queue pendingChatSpotlight for a working prompt');
assert.ok(emptyBodyRenders >= 1, 'Should refresh empty state background agents list');

// 2. User starts a BRAND-NEW chat in the IDE (not in nodes or virtualThreadBubbles yet!)
fireSpotlight({
  bubble_id: 'chat-brand-new',
  title: 'Brand New IDE Chat',
  repo: 'mindboard',
  turn: 1,
  mtime: nowSec + 1,
  is_user_prompt: true,
  is_working: true,
  needs_user_input: false,
  is_new_visual: false,
  summary_loading: false,
  summary_ready: false,
});
assert.strictEqual(selectedId, null, 'Brand-new IDE prompt must keep selectedId null');
assert.strictEqual(isDrawerEmptyStateOpen(), true, 'Must remain on empty state for brand-new IDE prompt');
assert.strictEqual(pendingChatSpotlight, null, 'Must not set pendingChatSpotlight for brand-new working IDE prompt');
assert.strictEqual(emptyStateWorkingByBubble.has('chat-brand-new'), true, 'Brand-new IDE prompt must register in bottom Working in background tracker');

// 2b. User uploads a screenshot in their Antigravity prompt (from_user: true) -> MUST NOT close empty state!
fireSpotlight({
  bubble_id: 'chat-brand-new',
  title: 'Your Upload',
  mtime: nowSec + 2,
  is_new_visual: true,
  from_user: true,
});
assert.strictEqual(selectedId, null, 'User-uploaded prompt image must not hijack empty state');
assert.strictEqual(isDrawerEmptyStateOpen(), true, 'Must stay on All caught up when user attaches an image in Antigravity');

// 3. Agent finishes writing its reply in the IDE, and summary ("What Just Changed") is STILL LOADING:
// Because the user is on the "seems quiet..." screen with nothing else to look at, it MUST auto-open immediately!
nodes.get('chat-ide').data = makeChat('chat-ide', 'IDE Prompt Chat', { working: false, ready: false, synthesizing: true, outcome: 'Done.', mtime: nowSec + 5 });
fireSpotlight({
  bubble_id: 'chat-ide',
  title: 'IDE Prompt Chat',
  turn: 3,
  mtime: nowSec + 5,
  is_user_prompt: false,
  is_working: false,
  finished_working: true,
  needs_user_input: false,
  is_new_visual: false,
  summary_loading: true,
  summary_ready: false,
});
assert.strictEqual(selectedId, 'chat-ide', 'Finished chat with loading results MUST immediately open from seems quiet screen');
assert.strictEqual(isDrawerEmptyStateOpen(), false, 'Must leave empty state immediately once a thread is ready for the user');
assert.strictEqual(pendingLoadingSpotlights.has('chat-ide'), false, 'Opened loading chat should not stay in pendingLoadingSpotlights');

// 3b. While viewing that first loading chat, a SECOND chat also starts loading -> MUST stay on first loading chat & race in background!
nodes.set('chat-second-load', { data: makeChat('chat-second-load', 'Second Loading Chat', { working: false, ready: false, synthesizing: true, mtime: nowSec + 5.5 }) });
fireSpotlight({
  bubble_id: 'chat-second-load',
  title: 'Second Loading Chat',
  turn: 2,
  mtime: nowSec + 5.5,
  is_user_prompt: false,
  is_working: false,
  finished_working: true,
  needs_user_input: false,
  is_new_visual: false,
  summary_loading: true,
  summary_ready: false,
});
assert.strictEqual(selectedId, 'chat-ide', 'Second loading chat must NOT flicker away from already-open loading chat');
assert.strictEqual(pendingLoadingSpotlights.has('chat-second-load'), true, 'Second loading chat must race in pendingLoadingSpotlights');

// 3c. Second chat finishes summarizing first (with clean composer on chat-ide) -> promotes cleanly as Ready first!
aiPromptInputEl.value = '';
nodes.get('chat-second-load').data = makeChat('chat-second-load', 'Second Loading Chat', { working: false, ready: true, synthesizing: false, mtime: nowSec + 6 });
assert.strictEqual(handleSummaryReadyContenders(['chat-second-load']), true);
assert.strictEqual(selectedId, 'chat-second-load', 'Ready-first sibling must take stage from loading chat');
assert.ok(toasts[toasts.length - 1].startsWith('Ready first · '), 'Expected Ready first toast when racing two loading chats');

// 4. Back on empty state: an untracked skipped thread finishing in the background must NOT hijack the empty pane
selectedId = null;
drawerClasses.add('is-empty-state');
pendingLoadingSpotlights.clear();
skippedIds.add('chat-skipped');
nodes.set('chat-skipped', { data: makeChat('chat-skipped', 'Skipped Chat', { working: false, ready: true, synthesizing: false, mtime: nowSec + 4 }) });
assert.strictEqual(handleSummaryReadyContenders(['chat-skipped']), false);
assert.strictEqual(selectedId, null, 'Untracked skipped chat must not open from empty state');
assert.strictEqual(isDrawerEmptyStateOpen(), true);

// 5. Back on empty state: a tracked chat finishing summarizing opens cleanly!
recordPendingLoadingSpotlight('chat-ide', { title: 'IDE Prompt Chat', turn: 3, mtime: nowSec + 6 });
nodes.get('chat-ide').data = makeChat('chat-ide', 'IDE Prompt Chat', { working: false, ready: true, synthesizing: false, mtime: nowSec + 6 });
assert.strictEqual(handleSummaryReadyContenders(['chat-ide']), true);
assert.strictEqual(selectedId, 'chat-ide', 'Ready chat must auto-open once summary finishes');
assert.strictEqual(isDrawerEmptyStateOpen(), false);
assert.ok(toasts[toasts.length - 1].startsWith('Just happened · '), 'Expected Just happened toast when opening from empty state');

// 6. Back on empty state: agent asks a question (needs_user_input: true) -> opens immediately!
selectedId = null;
drawerClasses.add('is-empty-state');
nodes.set('chat-q', { data: makeChat('chat-q', 'Question Chat', { working: false, ready: false, synthesizing: false, needsInput: true, mtime: nowSec + 8 }) });
fireSpotlight({
  bubble_id: 'chat-q',
  title: 'Question Chat',
  turn: 2,
  mtime: nowSec + 8,
  is_user_prompt: false,
  is_working: false,
  needs_user_input: true,
  is_new_visual: false,
  summary_loading: false,
  summary_ready: false,
});
assert.strictEqual(selectedId, 'chat-q', 'Pending question requires user action and should open immediately');

// 7. Back on empty state: stale targetBubble.is_working=true MUST NOT swallow an explicit finished chat_spotlight!
selectedId = null;
drawerClasses.add('is-empty-state');
nodes.set('chat-stale-w', { data: makeChat('chat-stale-w', 'Stale Working Chat', { working: true, ready: true, synthesizing: false, mtime: nowSec + 9 }) });
fireSpotlight({
  bubble_id: 'chat-stale-w',
  title: 'Stale Working Chat',
  turn: 2,
  mtime: nowSec + 10,
  is_user_prompt: false,
  is_working: false,
  finished_working: true,
  needs_user_input: false,
  is_new_visual: false,
  summary_loading: false,
  summary_ready: true,
});
assert.strictEqual(selectedId, 'chat-stale-w', 'Explicit finished_working spotlight must clear stale local working flag and open immediately');
assert.strictEqual(isDrawerEmptyStateOpen(), false);

// 8. Back on empty state after reload/sync:
// - Skipped-only & still-working threads keep empty state open.
// - A thread that is ready for user EVEN WHILE results/summary are still loading MUST auto-open!
// - Active empty-state composer focus is still respected until blurred.
selectedId = null;
drawerClasses.add('is-empty-state');
nodes.clear();
virtualThreadBubbles.clear();
nodes.set('chat-skipped-only', { data: makeChat('chat-skipped-only', 'Skipped Only', { working: false, ready: true, synthesizing: false, mtime: nowSec + 11 }) });
skippedIds.add('chat-skipped-only');
nodes.set('chat-still-working', { data: makeChat('chat-still-working', 'Still Working', { working: true, ready: false, synthesizing: false, outcome: '', mtime: nowSec + 11.5 }) });
assert.strictEqual(maybeAutoOpenReadyChatFromEmptyState({ reason: 'restore_reload' }), false, 'Only skipped/working threads must keep empty state open');
assert.strictEqual(isDrawerEmptyStateOpen(), true);

// Add a finished thread whose summary is STILL LOADING while composer is focused -> must NOT hijack focus
nodes.set('chat-still-loading', { data: makeChat('chat-still-loading', 'Still Loading', { working: false, ready: false, synthesizing: true, outcome: 'Short ok', mtime: nowSec + 12 }) });
document.activeElement = aiPromptInputEl;
assert.strictEqual(maybeAutoOpenReadyChatFromEmptyState({ reason: 'briefing_sync' }), false, 'Must not hijack while user is focused in new-chat composer');
assert.strictEqual(selectedId, null);

// Blur composer -> even with ONLY a loading-summary thread ready for user, MUST auto-open immediately!
document.activeElement = null;
assert.strictEqual(maybeAutoOpenReadyChatFromEmptyState({ reason: 'briefing_sync' }), true, 'Loading-summary ready thread must auto-open from empty state');
assert.strictEqual(selectedId, 'chat-still-loading', 'Expected loading-summary thread to open immediately from seems quiet screen');
assert.strictEqual(isDrawerEmptyStateOpen(), false);

// 9. When BOTH a summary-ready thread and a still-loading thread exist on empty state, prefer the summary-ready one!
selectedId = null;
drawerClasses.add('is-empty-state');
virtualThreadBubbles.set('chat-ready-wait', makeChat('chat-ready-wait', 'Production Audit Decisions', { working: false, ready: true, synthesizing: false, mtime: nowSec + 11.8 }));
assert.strictEqual(maybeAutoOpenReadyChatFromEmptyState({ reason: 'briefing_sync' }), true, 'Ready unskipped thread must auto-open from empty state');
assert.strictEqual(selectedId, 'chat-ready-wait', 'Summary-ready thread should rank ahead of still-loading thread when both exist');
assert.strictEqual(isDrawerEmptyStateOpen(), false);

console.log('ALL_EMPTY_STATE_SPOTLIGHT_SCENARIOS_OK');
"""
        )

        proc = subprocess.run(
            [node_bin, "-e", harness],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node empty-state spotlight harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("ALL_EMPTY_STATE_SPOTLIGHT_SCENARIOS_OK", proc.stdout)

    def test_empty_state_dark_search_bar_filters_threads_and_docs_in_node(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")

        app_js = APP_JS.read_text(encoding="utf-8")
        s_idx = app_js.index("  let emptySearchResults = [];")
        e_idx = app_js.index("  function runDocSearch(", s_idx)
        search_block = app_js[s_idx:e_idx]

        harness = (
            r"""
const assert = require('assert');
const nowSec = Math.floor(Date.now() / 1000);
const nodes = new Map([
  ['doc-auth', { data: { id: 'doc-auth', title: 'Auth Spec', full_title: 'Auth Spec', category: 'platform', why: 'JWT refresh rules', doc_path: 'docs/auth.md', mtime: nowSec - 100 } }],
  ['chat-1', { data: { id: 'chat-1', title: 'Auth Flow Fix', full_title: 'Auth Flow Fix', category: 'chat', mtime: nowSec - 10, chat_digest: { repo: 'mindboard' } } }],
]);
let briefData = {
  active: [
    { bubble_id: 'chat-1', plain_title: 'Auth Flow Fix', repo_label: 'mindboard', glance: 'Fixed token expiry', mtime: nowSec - 10, is_working: false },
    { bubble_id: 'chat-2', plain_title: 'Dark Search Bar', repo_label: 'mindboard', glance: 'Added empty state search', mtime: nowSec, is_working: true },
  ],
  expired: [
    { bubble_id: 'chat-3', plain_title: 'Old Billing Notes', repo_label: 'acme', glance: 'Stripe auth webhook', mtime: nowSec - 3600, is_working: false },
  ],
  cleared: [],
};
function splitActiveAndExpiredThreads(d) { return d; }
function resolveThreadTurnStatus(t) { return { kind: t.is_working ? 'waiting' : 'ready' }; }
function getChatDisplayTitle(b) { return (b && (b.full_title || b.title)) || ''; }
function escapeHtml(s) { return String(s || ''); }
function updateSearchCounterUI() {}
function resetDocSearch() {}
function selectBubble() {}
function openChatBubbleById() { return true; }
const document = { getElementById: () => null, querySelector: () => null };
"""
            + search_block
            + r"""
const authHits = collectEmptyStateSearchResults('auth');
assert.strictEqual(authHits.length, 3, 'Should match chat-1, doc-auth, and chat-3 without duplicates');
const ids = authHits.map((r) => r.bubbleId);
assert.strictEqual(new Set(ids).size, 3, 'Must dedupe chat-1 across briefData and nodes');
assert.strictEqual(ids[0], 'chat-1', 'Active chat with title match should rank first');
assert.ok(ids.includes('doc-auth'), 'Board docs must be searchable from empty state');

const darkHits = collectEmptyStateSearchResults('dark search');
assert.strictEqual(darkHits.length, 1);
assert.strictEqual(darkHits[0].bubbleId, 'chat-2');
assert.strictEqual(darkHits[0].kind, 'waiting');

assert.strictEqual(collectEmptyStateSearchResults('').length, 0);
console.log('EMPTY_STATE_SEARCH_OK');
"""
        )

        proc = subprocess.run(
            [node_bin, "-e", harness],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node empty-state search harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("EMPTY_STATE_SEARCH_OK", proc.stdout)

    def test_last_prompt_has_no_left_border_accent_and_server_skips_user_upload_spotlight(self) -> None:
        css = (REPO_ROOT / "web" / "styles.css").read_text(encoding="utf-8")
        start = css.index(".rp-you-asked-line.is-expanded {")
        end = css.index(".rp-you-asked-eyebrow {", start)
        expanded_block = css[start:end]
        self.assertNotIn("border-left", expanded_block, "Last prompt expanded card must not have a colored left border bar")

        app_js = APP_JS.read_text(encoding="utf-8")
        self.assertIn("mindboard_restore_empty_state", app_js)
        self.assertIn("recordEmptyStateWorkingBubble(", app_js)

        server_py = (REPO_ROOT / "mindboard" / "server.py").read_text(encoding="utf-8")
        self.assertIn("agent_new_visuals = [", server_py)

        # Stale previous turn must NEVER be emitted as a ready reply when a newer user prompt has no reply yet
        from mindboard.server import _pick_chat_spotlight_update

        picked = _pick_chat_spotlight_update(
            cur_turn_sigs={"s-stale": (1, 240, 1000.0)},
            last_turn_sigs={},
            cur_user_counts={"s-stale": (2, 1000.0)},
            last_user_counts={"s-stale": (1, 900.0)},
            cur_working_sids=set(),
            last_working_sids={"s-stale"},
        )
        self.assertIsNotNone(picked)
        self.assertTrue(picked["is_user_prompt"])
        self.assertFalse(picked["finished_working"])

    def test_empty_state_new_chat_composer_dock_and_endpoint_contract(self) -> None:
        html = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
        css = (REPO_ROOT / "web" / "styles.css").read_text(encoding="utf-8")
        app_js = APP_JS.read_text(encoding="utf-8")
        server_py = (REPO_ROOT / "mindboard" / "server.py").read_text(encoding="utf-8")
        dispatch_py = (REPO_ROOT / "mindboard" / "dispatch.py").read_text(encoding="utf-8")

        self.assertIn('id="empty-new-chat-bar"', html)
        self.assertIn('id="btn-empty-new-chat-agent"', html)
        self.assertIn('id="empty-new-chat-repo"', html)
        # Composer sits directly below #d-body so #drawer-empty-waiting-slot ("Working in background") renders on top of it
        self.assertLess(html.index('id="d-body"'), html.index('id="ai-prompt-dock"'))
        self.assertNotIn("#drawer.peek-window.is-empty-state .ai-prompt-dock {", css)
        self.assertNotIn("#drawer.peek-window.is-empty-state .ai-input-row {", css)
        self.assertIn("#drawer.peek-window.is-empty-state .empty-new-chat-bar {", css)
        self.assertIn("function syncEmptyNewChatDockUI()", app_js)
        self.assertIn("fetch('/api/new-chat'", app_js)
        self.assertIn('if parsed.path == "/api/new-chat":', server_py)
        self.assertIn("def dispatch_new_chat(", dispatch_py)
        self.assertIn('if autoFlag == "5" {', dispatch_py)


if __name__ == "__main__":
    unittest.main()
