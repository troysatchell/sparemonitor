"""Regression tests for collapsible chat upload/visual stage without a live age timer."""
from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_JS = REPO_ROOT / "web" / "app.js"
STYLES_CSS = REPO_ROOT / "web" / "styles.css"


class TestChatVisualCollapse(unittest.TestCase):
    def test_chat_hero_label_has_no_live_timer_and_includes_collapse_button(self) -> None:
        src = APP_JS.read_text(encoding="utf-8")

        m_stage = re.search(
            r'<div class="visual-priority-stage\$\{isStageCollapsed[\s\S]*?<div class="popin-visual-cap" id="chat-hero-cap">[\s\S]*?</div>\s*</div>',
            src,
        )
        self.assertIsNotNone(m_stage, "Expected collapsible chat visual-priority-stage markup")
        stage_markup = m_stage.group(0)

        # No ticking age timer on the chat visual caption bar
        self.assertNotIn("data-live-mtime", stage_markup)
        self.assertNotIn("formatLiveAge", stage_markup)

        # Header content (label + Browser + Reveal in Finder + ×/Show collapse toggle) stays present
        self.assertIn('id="chat-hero-label"', stage_markup)
        self.assertIn('id="chat-hero-browser"', stage_markup)
        self.assertIn('id="chat-hero-reveal"', stage_markup)
        self.assertIn('id="chat-hero-collapse"', stage_markup)

        # Filmstrip switch also omits live timer
        m_strip = re.search(
            r"if \(chatHeroLabel\) \{[\s\S]*?\}",
            src,
        )
        self.assertIsNotNone(m_strip)
        self.assertNotIn("data-live-mtime", m_strip.group(0))
        self.assertNotIn("formatLiveAge", m_strip.group(0))

    def test_collapsed_css_hides_media_and_strip_while_keeping_caption(self) -> None:
        css = STYLES_CSS.read_text(encoding="utf-8")
        self.assertIn(".visual-priority-stage.is-collapsed #chat-hero-media", css)
        self.assertIn(".visual-priority-stage.is-collapsed .visual-strip", css)
        self.assertIn(".visual-priority-stage.is-collapsed .popin-visual-cap", css)
        self.assertIn(".visual-collapse-btn", css)

    def test_collapse_state_helpers_persist_and_reset_on_new_visual_in_node(self) -> None:
        script = r"""
const fs = require("fs");
const assert = require("assert");
const src = fs.readFileSync("web/app.js", "utf8");
const m = src.match(/const COLLAPSED_CHAT_VISUALS_KEY[\s\S]*?function setChatVisualStageCollapsed\([\s\S]*?\n  \}/);
assert(m, "Collapse helper block not found in web/app.js");

const store = new Map();
const localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
};

const api = new Function("localStorage", m[0] + "\nreturn { chatVisualStageKey, isChatVisualStageCollapsed, setChatVisualStageCollapsed };")(localStorage);

const key1 = api.chatVisualStageKey("sess-1", [{ path: "/tmp/.user_uploaded/a.png", label: "Your Upload" }]);
const key2 = api.chatVisualStageKey("sess-1", [{ path: "/tmp/.user_uploaded/b.png", label: "Your Upload #2" }]);
assert.strictEqual(key1, "sess-1::/tmp/.user_uploaded/a.png");
assert.strictEqual(api.isChatVisualStageCollapsed(key1), false);

// Collapsing key1 hides it and persists to localStorage
api.setChatVisualStageCollapsed(key1, true);
assert.strictEqual(api.isChatVisualStageCollapsed(key1), true);
assert(JSON.parse(store.get("mindboard_collapsed_chat_visuals_v1")).includes(key1));

// A brand-new upload in the same chat gets a fresh key and starts expanded
assert.strictEqual(api.isChatVisualStageCollapsed(key2), false);

// Re-expanding key1 clears it cleanly
api.setChatVisualStageCollapsed(key1, false);
assert.strictEqual(api.isChatVisualStageCollapsed(key1), false);
assert(!JSON.parse(store.get("mindboard_collapsed_chat_visuals_v1")).includes(key1));
"""
        res = subprocess.run(
            ["node", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"Node test failed:\n{res.stdout}\n{res.stderr}")


if __name__ == "__main__":
    unittest.main()
