import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"


class TestReadyCorridorNotification(unittest.TestCase):
    def test_css_and_html_support_ready_and_needs_input_corridor_popup(self):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

        # Inline toolbar center notification slot: #cold-chat-popup and #toolbar-toast live inside #tool-pill-scroll
        tool_start = html.find('id="tool-pill-scroll"')
        tool_end = html.find('id="tool-pill-grip"', tool_start)
        self.assertGreater(tool_start, 0)
        self.assertGreater(tool_end, tool_start)
        tool_block = html[tool_start:tool_end]
        self.assertIn('id="toolbar-notif-slot"', tool_block)
        self.assertIn('id="cold-chat-popup"', tool_block)
        self.assertIn('id="toolbar-toast"', tool_block)
        for center_id in ('id="btn-sync-docs"', 'id="topbar-layout-switch"', 'id="btn-recluster"', 'id="btn-fit"'):
            self.assertIn(center_id, tool_block)
        self.assertEqual(tool_block.count('data-toolbar-yield="center"'), 4)
        for sel in (
            ".tool-pill.has-inline-notif",
            ".toolbar-notif-slot",
            ".toolbar-toast",
            ".tool-pill.has-inline-toast .cold-chat-popup.show",
            ".cold-chat-popup.is-ready",
            ".cold-chat-popup.is-needs-input",
            ".cold-chat-popup.is-ready .cold-popup-badge",
            ".cold-chat-popup.is-needs-input .cold-popup-badge",
            ".cold-chat-popup.is-ready .cold-popup-dot",
            ".cold-chat-popup.is-needs-input .cold-popup-dot",
            ".cold-chat-popup.is-ready .cold-popup-timer-fill",
            ".cold-chat-popup.is-needs-input .cold-popup-timer-fill",
        ):
            self.assertIn(sel, css)

        # All ready-for-you spotlight paths should route to showReadyCorridorNotification
        self.assertIn("function showReadyCorridorNotification(", js)
        self.assertIn("function detectNewlyReadyThreadsFromBrief(", js)
        self.assertNotIn("showToast(`Just happened · ${csp.title}`)", js)
        self.assertNotIn("showToast(`New report landed: ${info.title}`)", js)
        self.assertNotIn("showToast(info.section_title ? `Updated: ${info.section_title}` : `Auto-opened: ${info.title}`)", js)

    def test_js_unified_corridor_popup_ready_priority_dedupe_and_click_behavior(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is required for JS behavior test")

        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        start_marker = "  // Unified Top-Center Corridor Notification Pop-Up"
        end_marker = "  if (!IS_DETACHED_WINDOW) {\n    setInterval(() => {"
        s_idx = js.find(start_marker)
        e_idx = js.find(end_marker, s_idx)
        self.assertGreater(s_idx, 0, "Could not locate unified corridor popup section in web/app.js")
        self.assertGreater(e_idx, s_idx, "Could not locate end of unified corridor popup section in web/app.js")
        popup_block = js[s_idx:e_idx]

        harness = r"""
const assert = require('assert');

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...cls) { cls.forEach((c) => set.add(c)); },
    remove(...cls) { cls.forEach((c) => set.delete(c)); },
    toggle(c, force) {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    },
    contains(c) { return set.has(c); },
    toArray() { return Array.from(set); },
  };
}

const listeners = {};
const popupAttrs = {};
const popupStyleProps = {};
const coldChatPopupElMock = {
  classList: makeClassList(),
  innerHTML: '',
  title: '',
  style: { setProperty(k, v) { popupStyleProps[k] = v; } },
  setAttribute(k, v) { popupAttrs[k] = String(v); },
  getAttribute(k) { return popupAttrs[k]; },
  matches() { return false; },
  contains() { return false; },
  addEventListener(ev, fn) { listeners[ev] = fn; },
};

const rootStyleProps = {};
const scrollCalls = [];
const dBodyMock = { scrollTo(opts) { scrollCalls.push(opts); } };

global.document = {
  documentElement: { style: { setProperty(k, v) { rootStyleProps[k] = v; } } },
  activeElement: null,
  getElementById(id) {
    if (id === 'cold-chat-popup') return coldChatPopupElMock;
    if (id === 'd-body') return dBodyMock;
    return null;
  },
};
global.window = { innerWidth: 1600, mindboardSyncNativeBrowserCutouts() {} };
const storage = {};
global.sessionStorage = {
  getItem(k) { return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; },
  setItem(k, v) { storage[k] = String(v); },
};

const IS_DETACHED_WINDOW = false;
const IS_DETACHED_THREADS = false;
const IS_DETACHED_BROWSER = false;
const detachedState = { threads: false, browser: false };
const webBrowserWin = null;
const toolbarScalePref = 1;
const briefRail = { classList: makeClassList() };
const drawer = { classList: makeClassList(['open']) };
let briefRailOpen = false;
let cachedBriefRailW = 0;
let cachedDrawerW = 480;
let panelSide = 'right';
let selectedId = 'chat-open';
let briefData = null;
let soundEnabled = true;
let reduceMotionPref = false;
let briefSearchQuery = '';
let briefSearchInput = null;
let briefStatusFilter = 'you';
let briefEffectiveLane = 'you';
const briefRailBody = null;

const nodes = new Map();
const virtualThreadBubbles = new Map();
const openedChats = [];
const selectedBubbles = [];
const focusedInRail = [];
const pulses = [];
const tones = [];

function escapeHtml(s) {
  return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}
function getSelectedBubbleData(bid) {
  if (nodes.has(bid)) return nodes.get(bid).data;
  if (virtualThreadBubbles.has(bid)) return virtualThreadBubbles.get(bid);
  return null;
}
function resolveActiveThreadTitle({ bubble, thread } = {}) {
  return (thread && (thread.plain_title || thread.title)) || (bubble && (bubble.full_title || bubble.title)) || '';
}
function getParkedThreadMap() { return {}; }
function isClientThreadDismissed() { return false; }
function splitActiveAndExpiredThreads(data) { return { active: (data && data.active) || [], expired: [], cleared: [] }; }
function resolveThreadTurnStatus(t) {
  if (t.is_working) return { kind: 'waiting', needsInput: false };
  if (t.needs_user_input) return { kind: 'ready', needsInput: true, questionText: t.question_text || 'Pick A or B?' };
  return { kind: 'ready', needsInput: false };
}
function computeThreadTemperatureInfo(t) { return { key: t.temp_key || 'hot' }; }
function isWalkthroughPaneSuppressed() { return false; }
function openChatBubbleById(bid, opts) {
  openedChats.push({ bid, opts });
  selectedId = bid;
  return true;
}
function selectBubble(bid, opts) {
  selectedBubbles.push({ bid, opts });
  selectedId = bid;
}
function triggerPulse(bid) { pulses.push(bid); }
function playTactileTone(args) { tones.push(args); }
function syncBriefFilterUI() {}
function renderBriefRail() {}
function openOvernightBrief() { return Promise.resolve(); }
function postToNativeWindow() {}
function getActiveLeftRailState() {
  const open = Boolean(briefRail && briefRail.classList.contains('open'));
  const mode = panelSide === 'left' ? 'dock-right' : 'dock-left';
  const width = open ? Math.max(0, (cachedBriefRailW || 384) - 16) : 0;
  return { open, isAuto: false, el: open ? briefRail : null, mode, width, edgeOffset: 16 };
}
const detachChannel = null;

""" + popup_block + r"""

// Override focusThreadInThreadsRail spy after block definition
focusThreadInThreadsRail = (bid) => { focusedInRail.push(bid); };

const nowSec = Math.floor(Date.now() / 1000);
nodes.set('chat-1', { data: { id: 'chat-1', title: 'Auth Flow Fix', category: 'chat', mtime: nowSec, chat_digest: { repo: 'mindboard', mtime: nowSec } } });
nodes.set('chat-2', { data: { id: 'chat-2', title: 'Billing Copy', category: 'chat', mtime: nowSec, chat_digest: { repo: 'acme', mtime: nowSec } } });
nodes.set('doc-1', { data: { id: 'doc-1', title: 'Launch Plan', category: 'doc', mtime: nowSec, project: 'mindboard' } });

// 1) Initial briefData load seeds tracker WITHOUT firing Ready popup, while cold thread triggers cold popup
briefData = {
  active: [
    { bubble_id: 'chat-cold', title: 'Old One-Shot', repo_label: 'mindboard', mtime: nowSec - 900, is_working: false, temp_key: 'cold' },
    { bubble_id: 'chat-1', title: 'Auth Flow Fix', repo_label: 'mindboard', mtime: nowSec - 20, is_working: true, temp_key: 'hot' },
  ],
};
checkColdChatReminder(briefData);
assert.strictEqual(corridorPopupMode, 'cold', 'Initial load should only surface cold reminder, not seed-spam Ready');
assert.strictEqual(coldChatPopupElMock.classList.contains('is-cold'), true);
assert.strictEqual(coldChatPopupElMock.classList.contains('show'), true);
assert.strictEqual(coldChatPopupElMock.innerHTML.includes('cold-popup-sub'), false, 'Cold notification must omit bottom subtitle');

// 2) Chat 1 finishes working -> transitions waiting->ready in briefData -> Ready takes over cleanly!
briefData = {
  active: [
    { bubble_id: 'chat-cold', title: 'Old One-Shot', repo_label: 'mindboard', mtime: nowSec - 900, is_working: false, temp_key: 'cold' },
    { bubble_id: 'chat-1', title: 'Auth Flow Fix', repo_label: 'mindboard', mtime: nowSec, is_working: false, temp_key: 'hot' },
  ],
};
checkColdChatReminder(briefData);
assert.strictEqual(corridorPopupMode, 'ready', 'Waiting->Ready transition must use the corridor popup in ready mode');
assert.strictEqual(coldChatPopupElMock.classList.contains('is-ready'), true);
assert.strictEqual(coldChatPopupElMock.classList.contains('is-cold'), false);
assert.strictEqual(coldChatPopupElMock.innerHTML.includes('cold-popup-badge'), false, 'Ready notification must omit Ready badge pill');
assert.strictEqual(/\bready\b/i.test(coldChatPopupElMock.innerHTML), false, 'Ready notification must omit the word Ready');
assert.ok(coldChatPopupElMock.innerHTML.includes('Auth Flow Fix'), 'Headline should include thread title');
assert.ok(coldChatPopupElMock.innerHTML.includes('cold-popup-timer-fill'), 'Should keep countdown bar');

// 3) Deduplication: same turn arriving via chat_spotlight immediately after does NOT double-fire
const dupRes = showReadyCorridorNotification({ bubbleId: 'chat-1', kind: 'chat', mtime: nowSec });
assert.strictEqual(dupRes, false, 'Same bubble + mtime should dedupe cleanly');

// 4) Periodic checkColdChatReminder tick MUST NOT clobber active Ready notification
checkColdChatReminder(briefData);
assert.strictEqual(corridorPopupMode, 'ready', 'Cold reminder tick must not overwrite active Ready popup');
assert.strictEqual(coldChatPopupElMock.classList.contains('is-ready'), true);

// 5) Second thread asks a question (needsInput) -> accumulates & promotes Choice (orange) to top!
const qRes = showReadyCorridorNotification({
  bubbleId: 'chat-2',
  kind: 'chat',
  mtime: nowSec + 1,
  needsInput: true,
  questionText: 'Use Option A or B?',
});
assert.strictEqual(qRes, true);
assert.strictEqual(coldChatPopupElMock.classList.contains('is-needs-input'), true, 'Needs-input must use orange variant');
assert.strictEqual(coldChatPopupElMock.classList.contains('is-ready'), false);
assert.ok(coldChatPopupElMock.innerHTML.includes('Choice'), 'Badge should say Choice');
assert.ok(coldChatPopupElMock.innerHTML.includes('Billing Copy'), 'Top item should be the needs-input chat');
assert.strictEqual(coldChatPopupElMock.innerHTML.includes('cold-popup-sub'), false, 'Choice notification must omit bottom subtitle');

// 6) Clicking the Ready popup dismisses it and opens the top item directly (chat-2)
listeners.click({ preventDefault() {}, stopPropagation() {} });
assert.strictEqual(openedChats[openedChats.length - 1].bid, 'chat-2', 'Clicking Ready popup should open top ready chat');
assert.strictEqual(corridorPopupMode, 'idle');
assert.strictEqual(coldChatPopupElMock.classList.contains('show'), false);

// 7) Doc ready notification uses the same popup with Doc badge and opens doc on click
const docRes = showReadyCorridorNotification({
  bubbleId: 'doc-1',
  kind: 'doc',
  title: 'Launch Plan',
  sectionTitle: 'Checklist',
  scrollToId: 'sec-checklist',
  mtime: nowSec + 5,
});
assert.strictEqual(docRes, true);
assert.strictEqual(coldChatPopupElMock.classList.contains('is-ready'), true);
assert.ok(coldChatPopupElMock.innerHTML.includes('Doc'));
assert.ok(coldChatPopupElMock.innerHTML.includes('Launch Plan'));
assert.strictEqual(coldChatPopupElMock.innerHTML.includes('cold-popup-sub'), false, 'Doc notification must omit bottom subtitle');
listeners.click({ preventDefault() {}, stopPropagation() {} });
assert.strictEqual(selectedBubbles[selectedBubbles.length - 1].bid, 'doc-1');
assert.strictEqual(selectedBubbles[selectedBubbles.length - 1].opts.scrollToId, 'sec-checklist');

// 8) Manually viewing a ready chat clears it cleanly without jarring instant swap; cold returns on next tick
showReadyCorridorNotification({ bubbleId: 'chat-1', kind: 'chat', mtime: nowSec + 10 });
assert.strictEqual(corridorPopupMode, 'ready');
markThreadViewedForColdReminder('chat-1', { mtime: nowSec + 10 });
assert.strictEqual(corridorPopupMode, 'idle', 'Clearing Ready popup should stay cleanly dismissed on that click');
assert.strictEqual(coldChatPopupElMock.classList.contains('show'), false);
checkColdChatReminder(briefData);
assert.strictEqual(corridorPopupMode, 'cold', 'Cold reminder should still be available on the next check once Ready popup clears');

// 9) Queued Next-ready update pops up as a floating notification with Ready badge + click to open
const queuedRes = showReadyCorridorNotification({
  bubbleId: 'chat-2',
  kind: 'chat',
  mtime: nowSec + 20,
  queued: true,
});
assert.strictEqual(queuedRes, true, 'Queued Next-ready update must pop up as floating notification');
assert.strictEqual(coldChatPopupElMock.innerHTML.includes('cold-popup-badge'), false, 'Queued notification must omit Ready badge pill');
assert.strictEqual(/\bready\b/i.test(coldChatPopupElMock.innerHTML), false, 'Queued notification must omit the word Ready');
assert.strictEqual(coldChatPopupElMock.title, 'Click to open', 'Queued notification should invite click to open');
listeners.click({ preventDefault() {}, stopPropagation() {} });
assert.strictEqual(openedChats[openedChats.length - 1].bid, 'chat-2', 'Clicking Next-ready notification opens queued chat');

clearTimeout(coldPopupAutoHideTimer);

// 10) Shrinking viewport on a smaller screen with Active Threads open must never let the popup intrude on Active Threads
briefRail.classList.add('open');
cachedBriefRailW = 384; // 368px rail + 16px left gutter
cachedDrawerW = 484;    // 460px right pane + 24px clearance
global.window.innerWidth = 980;
syncColdChatPopupPosition();
const smallCenterX = parseFloat(rootStyleProps['--cold-popup-center-x']);
const smallMaxW = parseFloat(rootStyleProps['--cold-popup-max-w']);
assert.ok(
  (smallCenterX - smallMaxW / 2) >= (cachedBriefRailW + 10),
  `Popup left edge (${smallCenterX - smallMaxW / 2}) must stay clear of Active Threads (${cachedBriefRailW})`
);

panelSide = 'left'; // Active Threads on right
syncColdChatPopupPosition();
const leftModeCenterX = parseFloat(rootStyleProps['--cold-popup-center-x']);
const leftModeMaxW = parseFloat(rootStyleProps['--cold-popup-max-w']);
assert.ok(
  (leftModeCenterX + leftModeMaxW / 2) <= (980 - cachedBriefRailW - 10),
  `Popup right edge (${leftModeCenterX + leftModeMaxW / 2}) must stay clear of right-side Active Threads (${980 - cachedBriefRailW})`
);

console.log('ALL_CORRIDOR_READY_TESTS_PASSED');
"""

        proc = subprocess.run(
            [node_bin, "-e", harness],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("ALL_CORRIDOR_READY_TESTS_PASSED", proc.stdout)

    def test_minimized_browser_popout_respects_active_threads_on_smaller_screens(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is required for JS behavior test")

        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        c_start = js.find("  function getActiveLeftRailState(")
        c_end = js.find("  function getSettingsLayoutPlan(", c_start)
        self.assertGreater(c_start, 0)
        self.assertGreater(c_end, c_start)

        z_start = js.find("  function getWebBrowserSafeZone(")
        z_end = js.find("  function measureWebViewportChromeInsets(", z_start)
        self.assertGreater(z_start, 0)
        self.assertGreater(z_end, z_start)

        harness = (
            r"""
const assert = require('assert');
function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...cls) { cls.forEach((c) => set.add(c)); },
    remove(...cls) { cls.forEach((c) => set.delete(c)); },
    toggle(c, force) {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    },
    contains(c) { return set.has(c); },
  };
}
global.window = { innerWidth: 1120, innerHeight: 760 };
let railWidth = 368;
let drawerWidth = 480;
const briefRail = {
  classList: makeClassList(['open']),
  style: { width: '368px' },
  getBoundingClientRect() { return { width: railWidth, left: 16, right: 16 + railWidth }; },
};
const briefRailHandle = { classList: makeClassList(['hidden']) };
const drawer = {
  classList: makeClassList(['open']),
  getBoundingClientRect() { return { width: drawerWidth }; },
};
const webBrowserWin = {
  classList: makeClassList(['open', 'minimized']),
  style: {
    left: '280px', // previously docked when Active Threads was narrower!
    top: '66px',
    maxWidth: '',
    right: '',
    bottom: '',
    setProperty(k, v) { this[k] = v; },
    removeProperty(k) { delete this[k]; },
  },
  getBoundingClientRect() {
    const cap = parseFloat(this.style.maxWidth) || 9999;
    return { left: parseFloat(this.style.left) || 0, top: parseFloat(this.style.top) || 66, width: Math.min(360, cap), height: 46 };
  },
};
global.document = {
  getElementById() { return null; },
  querySelector(sel) {
    if (sel === '.topbar') return { getBoundingClientRect() { return { bottom: 56, width: 720 }; } };
    return null;
  },
};
let panelSide = 'right';
let briefRailWidth = 368;
let toolbarScalePref = 1;
let _cachedTopbarBottom = 66;
let settingsDraggedManually = false;
let webDraggedManually = false;
const BROWSER_MIN_COEXIST_W = 360;
const SETTINGS_GUTTER = 12;
function isSettingsPanelOpenNow() { return false; }
function getSettingsLayoutPlan() { return { coexist: false }; }
function getTopbarDesiredGeometry() { return { left: 16, right: 760, bottom: 66 }; }
function doesSpanOverlapTopbar(l, r, tb) { return l < tb.right + 12 && r > tb.left - 12; }
function syncTopbarClearance() {}
function syncColdChatPopupPosition() {}
global.requestAnimationFrame = () => {};
"""
            + js[c_start:c_end]
            + "\n"
            + js[z_start:z_end]
            + r"""
// Minimized pill had old left=280px while Active Threads expanded to 368px (right edge 384px):
positionMinimizedWebBrowser();
const nextLeft = parseFloat(webBrowserWin.style.left);
assert.ok(nextLeft >= 16 + railWidth + 12, `Expected minimized pop-out left (${nextLeft}) >= ${16 + railWidth + 12}`);
assert.strictEqual(webBrowserWin.classList.contains('is-tight-pill'), true, 'Narrow corridor should enable tight pill chrome');

// Even when viewport shrinks further to 880px, Active Threads space remains strictly respected:
global.window.innerWidth = 880;
positionMinimizedWebBrowser();
const shrunkLeft = parseFloat(webBrowserWin.style.left);
assert.ok(shrunkLeft >= 16 + railWidth + 12, `Expected shrunk-screen pop-out left (${shrunkLeft}) >= ${16 + railWidth + 12}`);

// Left-handed layout (Active Threads on right): pill right edge must never intrude on Active Threads
panelSide = 'left';
webBrowserWin.style.left = '620px';
positionMinimizedWebBrowser();
const lhLeft = parseFloat(webBrowserWin.style.left);
const lhWidth = webBrowserWin.getBoundingClientRect().width;
assert.ok(lhLeft + lhWidth <= 880 - (16 + railWidth + 12), `Expected right edge (${lhLeft + lhWidth}) <= ${880 - (16 + railWidth + 12)}`);
console.log('MINIMIZED_POPOUT_CORRIDOR_PASSED');
"""
        )

        proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)
        self.assertEqual(
            proc.returncode,
            0,
            f"Node minimized pop-out test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("MINIMIZED_POPOUT_CORRIDOR_PASSED", proc.stdout)

    def test_inline_toolbar_toast_and_corridor_arbitration(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is required for JS behavior test")

        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        s_idx = js.find("  let toastTimer = null;")
        e_idx = js.find("  function applyCamera() {", s_idx)
        self.assertGreater(s_idx, 0)
        self.assertGreater(e_idx, s_idx)
        toast_block = js[s_idx:e_idx]

        harness = (
            r"""
const assert = require('assert');
function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...cls) { cls.forEach((c) => set.add(c)); },
    remove(...cls) { cls.forEach((c) => set.delete(c)); },
    toggle(c, force) {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    },
    contains(c) { return set.has(c); },
  };
}
function makeEl(id) {
  const attrs = {};
  const listeners = {};
  return {
    id,
    classList: makeClassList(),
    innerHTML: '',
    textContent: '',
    title: '',
    children: [],
    style: { setProperty() {}, removeProperty() {} },
    appendChild(child) { this.children.push(child); return child; },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k]; },
    addEventListener(ev, fn) { listeners[ev] = fn; },
    _listeners: listeners,
    matches() { return false; },
    contains() { return false; },
    scrollLeft: 0,
  };
}
const toastEl = makeEl('toast');
const toolbarToastEl = makeEl('toolbar-toast');
const toolPillEl = makeEl('tool-pill');
const coldChatPopupEl = makeEl('cold-chat-popup');
const scrollerEl = makeEl('tool-pill-scroll');
const IS_DETACHED_WINDOW = false;
let clearanceCalls = 0;
function syncTopbarClearance() { clearanceCalls++; }
global.requestAnimationFrame = (fn) => fn();
global.document = {
  documentElement: { classList: makeClassList(), style: { setProperty() {} } },
  activeElement: null,
  querySelector() { return null; },
  getElementById(id) {
    if (id === 'cold-chat-popup') return coldChatPopupEl;
    if (id === 'tool-pill-scroll') return scrollerEl;
    return null;
  },
  createElement(tag) { return makeEl(tag); },
};
"""
            + toast_block
            + r"""
// 1) Cooling/Ready corridor notification activates inline center slot
coldChatPopupEl.classList.add('show', 'is-cooling');
syncToolbarNotifState();
assert.strictEqual(toolPillEl.classList.contains('has-inline-notif'), true);
assert.strictEqual(toolPillEl.classList.contains('has-inline-corridor'), true);
assert.strictEqual(toolPillEl.classList.contains('has-inline-toast'), false);

// 2) Update/Refresh toast takes over inline center slot cleanly (yielding corridor without stacking)
let refreshed = false;
showToast('Update ready — paused while focused on the right pane', {
  actionIcon: 'refresh',
  actionAriaLabel: 'Refresh now',
  onAction: () => { refreshed = true; },
  durationMs: 5000,
});
assert.strictEqual(toolbarToastEl.classList.contains('show'), true);
assert.strictEqual(toastEl.classList.contains('show'), false, 'Non-center toast must render inline in toolbar, not floating under logo');
assert.strictEqual(toolPillEl.classList.contains('has-inline-toast'), true);
assert.strictEqual(toolPillEl.classList.contains('has-inline-corridor'), false);
assert.strictEqual(toolPillEl.classList.contains('has-inline-notif'), true);

// Clicking the inline refresh button fires action, hides inline toast, and restores corridor notification cleanly
const btn = toolbarToastEl.children.find((c) => c.id === 'button');
assert.ok(btn, 'Inline toast should render refresh action button');
btn._listeners.click({ stopPropagation() {} });
assert.strictEqual(refreshed, true);
assert.strictEqual(toolbarToastEl.classList.contains('show'), false);
assert.strictEqual(toolPillEl.classList.contains('has-inline-toast'), false);
assert.strictEqual(toolPillEl.classList.contains('has-inline-corridor'), true, 'Active corridor pill should glide right back');

// 3) Center Sent toast still uses floating #toast.is-center
showToast('Sent', { center: true, tone: 'sent', durationMs: 1200 });
assert.strictEqual(toastEl.classList.contains('show'), true);
assert.strictEqual(toastEl.classList.contains('is-center'), true);
assert.strictEqual(toolbarToastEl.classList.contains('show'), false);
clearTimeout(toastTimer);
clearTimeout(inlineToastTimer);
console.log('INLINE_TOOLBAR_NOTIF_PASSED');
"""
        )

        proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"Inline toolbar notif test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("INLINE_TOOLBAR_NOTIF_PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
