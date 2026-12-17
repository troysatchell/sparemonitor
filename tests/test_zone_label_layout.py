import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"


class TestZoneLabelLayout(unittest.TestCase):
    def test_zone_labels_center_across_full_width_and_repel_overlaps(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is required for JS behavior test")

        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        self.assertIn(".zone-label.zone-label-repo", css)
        self.assertIn(".zone-label.zone-label-cat", css)
        self.assertIn("color: #ffffff;", css[css.find(".zone-label.zone-label-cat"):css.find(".zone-label.zone-label-cat") + 400])
        cal_pill_block = css[css.find(".cal-pill {"):css.find(".cal-pill:hover")]
        self.assertNotIn("border: 1.5px solid var(--ink)", cal_pill_block)

        s_idx = js.find("  function _measureZoneLabelBase(")
        e_idx = js.find("  function createBubbleEl(", s_idx)
        self.assertGreater(s_idx, 0, "Could not locate zone label layout functions in web/app.js")
        self.assertGreater(e_idx, s_idx)
        zone_block = js[s_idx:e_idx]

        harness = (
            r"""
const assert = require('assert');
const ZONES = {
  growth:    { x: 200,  y: -260, label: 'GROWTH & CLIPS' },
  now:       { x: 240,  y: -140, label: 'NOW · EXECUTION' },
  platform:  { x: 0,    y: 200,  label: 'PLATFORM & SPECS' },
  guardrail: { x: 0,    y: 220,  label: 'GUARDRAILS' },
  chat:      { x: 0,    y: 260,  label: 'LIVE CHATS' },
  product:   { x: -300, y: 120,  label: 'PRODUCT & GUIDES' },
};
const cam = { scale: 0.65 };
const board = {
  clusters: [],
  links: [
    { from: 'r1', to: 'g1' }, { from: 'r1', to: 'n1' },
    { from: 'r2', to: 'n2' }, { from: 'r2', to: 'p1' }, { from: 'r2', to: 'gr1' }, { from: 'r2', to: 'c1' }, { from: 'r2', to: 'c2' },
    { from: 'r3', to: 'g2' }, { from: 'r3', to: 'g3' }, { from: 'r3', to: 'g4' }, { from: 'r3', to: 'n3' },
  ],
};
function isVisible() { return true; }
const createdEls = [];
function makeLabelEl() {
  const el = {
    className: '',
    dataset: {},
    attrs: {},
    children: [],
    textContent: '',
    style: {},
    offsetWidth: 0,
    offsetHeight: 0,
    setAttribute(k, v) { this.attrs[k] = String(v); },
    appendChild(child) {
      this.children.push(child);
      if (child && child.textContent) {
        this.textContent = (this.textContent || '') + child.textContent;
      }
      return child;
    },
  };
  createdEls.push(el);
  return el;
}
const zonesLayer = {
  innerHTML: '',
  appendChild(el) {
    // Simulate realistic unscaled DOM widths for uppercase bold labels
    el.offsetWidth = Math.round(el.textContent.length * 12 + 36);
    el.offsetHeight = 34;
    return el;
  },
};
global.document = {
  createElement() { return makeLabelEl(); },
  createTextNode(txt) { return { textContent: String(txt || '') }; },
};
let zoneEls = new Map();
let lastZonesKey = '';

// Multi-repo layout mirroring 3 constellations: Fieldnotes (left), Kestrel (center), Solstice (right)
// Skew bubble counts heavily on the right for 'growth' so sumX/count would drift right,
// while (minX + maxX) / 2 stays strictly in the geometric middle of both repos!
const nodes = new Map([
  ['r1', { id: 'r1', x: -700, y: 0,    r: 68, data: { id: 'r1', title: 'Fieldnotes · Ops', size: 'xl', category: 'repo' } }],
  ['r2', { id: 'r2', x: 0,    y: 0,    r: 68, data: { id: 'r2', title: 'Kestrel', size: 'xl', category: 'repo' } }],
  ['r3', { id: 'r3', x: 800,  y: 0,    r: 68, data: { id: 'r3', title: 'Solstice · Growth', size: 'xl', category: 'repo' } }],

  // Growth: 1 bubble on left repo (-820) + 3 bubbles on right repo (+880, +940, +960)
  // Full bounding width: minX = -820 - 44 = -864, maxX = 960 + 44 = 1004 -> exact midpoint = +70
  ['g1', { id: 'g1', x: -820, y: -110, r: 44, data: { id: 'g1', size: 'md', category: 'growth' } }],
  ['g2', { id: 'g2', x: 880,  y: -80,  r: 44, data: { id: 'g2', size: 'md', category: 'growth' } }],
  ['g3', { id: 'g3', x: 940,  y: 90,   r: 44, data: { id: 'g3', size: 'md', category: 'growth' } }],
  ['g4', { id: 'g4', x: 960,  y: -20,  r: 44, data: { id: 'g4', size: 'md', category: 'growth' } }],

  // Now: spans left & center right next to Growth vertically
  ['n1', { id: 'n1', x: -780, y: -90,  r: 44, data: { id: 'n1', size: 'md', category: 'now' } }],
  ['n2', { id: 'n2', x: 180,  y: -110, r: 44, data: { id: 'n2', size: 'md', category: 'now' } }],
  ['n3', { id: 'n3', x: 920,  y: -90,  r: 44, data: { id: 'n3', size: 'md', category: 'now' } }],

  // Platform & Guardrail stacked right under Kestrel (previously collided 100%)
  ['p1', { id: 'p1', x: 0,    y: 170,  r: 48, data: { id: 'p1', size: 'md', category: 'platform' } }],
  ['gr1', { id: 'gr1', x: -10, y: 210,  r: 42, data: { id: 'gr1', size: 'md', category: 'guardrail' } }],
  ['c1', { id: 'c1', x: -120, y: 220,  r: 46, data: { id: 'c1', size: 'md', category: 'chat' } }],
  ['c2', { id: 'c2', x: 140,  y: 230,  r: 46, data: { id: 'c2', size: 'md', category: 'chat' } }],
]);

"""
            + zone_block
            + r"""
renderZoneLabels();

function parseTf(tf) {
  const m = /translate3d\(([-\d.]+)px,\s*([-\d.]+)px,\s*0\).*scale\(([-\d.]+)\)/.exec(tf || '');
  assert.ok(m, `Invalid transform: ${tf}`);
  return { x: parseFloat(m[1]), y: parseFloat(m[2]), scale: parseFloat(m[3]) };
}

const boxes = [];
for (const [key, el] of zoneEls) {
  const p = parseTf(el.style.transform);
  const hw = (el._baseW * p.scale) / 2;
  const hh = (el._baseH * p.scale) / 2;
  boxes.push({ key, el, x: p.x, y: p.y, hw, hh, scale: p.scale });
}

// 0) Both Repo labels (pink zone-label-repo) AND Category labels (black zone-label-cat) must render separately
const repoBoxes = boxes.filter((b) => b.key.startsWith('repo:'));
const catBoxes = boxes.filter((b) => b.key.startsWith('cat:'));
assert.strictEqual(repoBoxes.length, 3, 'All 3 repo hubs must get separate pink repo labels');
assert.ok(repoBoxes.every((b) => b.el.className.includes('zone-label-repo')), 'Repo labels must have zone-label-repo class');
assert.ok(catBoxes.length >= 5, 'Category labels must render alongside repo labels');
assert.ok(
  catBoxes.every((b) => b.key === 'cat:chat'
    ? b.el.className.includes('zone-label-chat')
    : b.el.className.includes('zone-label-cat')),
  'Category labels must have zone-label-cat (or zone-label-chat for chat) class'
);

// 1) Multi-repo Growth label must center at exact width midpoint (+70), NOT skewed mean (+490)
const growthBox = boxes.find((b) => b.key === 'cat:growth');
assert.ok(growthBox, 'Growth label must exist');
assert.ok(
  Math.abs(growthBox.x - 70) < 2,
  `Expected Growth label centered across full multi-repo width (~70), got ${growthBox.x}`
);

// 1b) Repo label centers over its own repo hub orb (r2 at x=0) and stays proportionate when zoomed all the way out
const kestrelBox = boxes.find((b) => b.key === 'repo:r2');
assert.ok(kestrelBox, 'Kestrel repo label must exist');
assert.ok(Math.abs(kestrelBox.x - 0) < 2, `Expected Kestrel repo label centered over hub x=0, got ${kestrelBox.x}`);
cam.scale = 0.2;
updateZoneLabelPositions();
const zoomedOutTf = parseTf(zoneEls.get('repo:r2').style.transform);
assert.ok(zoomedOutTf.scale <= 2.2, `Zoomed-out label scale should be <= 2.2, got ${zoomedOutTf.scale}`);
cam.scale = 0.65;
updateZoneLabelPositions();

// 2) Zero label-to-label overlap across every pair
for (let i = 0; i < boxes.length; i++) {
  for (let j = i + 1; j < boxes.length; j++) {
    const A = boxes[i], B = boxes[j];
    const overlapX = (A.hw + B.hw) - Math.abs(A.x - B.x);
    const overlapY = (A.hh + B.hh) - Math.abs(A.y - B.y);
    assert.ok(
      !(overlapX > 0 && overlapY > 0),
      `Labels "${A.key}" and "${B.key}" overlapped! overlapX=${overlapX.toFixed(1)}, overlapY=${overlapY.toFixed(1)}`
    );
  }
}

// 3) Zero label-to-bubble overlap across every label x bubble pair
for (const L of boxes) {
  for (const B of nodes.values()) {
    const qx = Math.max(L.x - L.hw, Math.min(L.x + L.hw, B.x));
    const qy = Math.max(L.y - L.hh, Math.min(L.y + L.hh, B.y));
    const dx = B.x - qx;
    const dy = B.y - qy;
    assert.ok(
      dx * dx + dy * dy >= B.r * B.r - 1,
      `Label "${L.key}" overlapped bubble "${B.data.id}"!`
    );
  }
}

console.log('ZONE_LABEL_LAYOUT_PASSED');
"""
        )

        proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)
        self.assertEqual(
            proc.returncode,
            0,
            f"Zone label layout test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("ZONE_LABEL_LAYOUT_PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
