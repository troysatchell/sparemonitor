"""Regression tests for chat media/MP4 recency, deduplication, cross-chat mtime isolation, and live drawer sync."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from mindboard.context import (
    _extract_media_mentions,
    _parse_antigravity_transcript,
    discover_chat_visuals,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_JS = REPO_ROOT / "web" / "app.js"


def _write_fake_mp4(path: Path, seed: bytes, size: int = 20_000, mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = b"\x00\x00\x00\x18ftypmp42"
    body = (seed * ((size // max(1, len(seed))) + 1))[: max(0, size - len(header))]
    path.write_bytes(header + body)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def _write_fake_img(path: Path, size: int = 12_000, mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xd8\xff\xe0" + b"J" * max(0, size - 4))
    if mtime is not None:
        os.utime(path, (mtime, mtime))


class TestChatVisualRecency(unittest.TestCase):
    def test_extract_media_mentions_sliding_window_keeps_latest_mp4_beyond_cap(self) -> None:
        seen: set[str] = set()
        touched: list[str] = []
        ts_map: dict[str, float] = {}
        base_ts = 1797530000.0

        # Simulate 40 earlier images/stills overflowing max_media=32
        for i in range(40):
            p = f"/Users/dev/repos/demo/stills/frame_{i:02d}.png"
            _extract_media_mentions(
                f"rendered {p}",
                seen,
                touched,
                max_media=32,
                mention_ts=base_ts + i,
                mention_ts_map=ts_map,
            )

        # Late turn renders v16 MP4 (mentioned in tool output only, NOT final reply)
        v16_abs = "/Users/dev/repos/demo/out/SpareMonitor-Launch-v16.mp4"
        _extract_media_mentions(
            f"muxed {v16_abs} successfully",
            seen,
            touched,
            max_media=32,
            mention_ts=base_ts + 500.0,
            mention_ts_map=ts_map,
        )

        self.assertLessEqual(len(touched), 32)
        self.assertIn(v16_abs, touched)
        self.assertEqual(touched[-1], v16_abs)
        self.assertEqual(ts_map.get(v16_abs), base_ts + 500.0)
        # Oldest frame_00 was evicted so late media is never starved
        self.assertNotIn("/Users/dev/repos/demo/stills/frame_00.png", touched)

    def test_v16_beats_hijacked_old_files_dedupes_copies_and_beats_companion_contact_sheet(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repos" / "mindboard"
            downloads = root / "Downloads"
            conv_dir = root / "brain" / "sess-v16-test"
            transcript = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
            transcript.parent.mkdir(parents=True, exist_ok=True)

            now = time.time()
            turn1_ts = now - 3600.0
            turn2_ts = now - 60.0

            # Turn 1 touched shared repo files (og-image.png + site/index.html)
            og_img = repo / "site" / "brand" / "og-image.png"
            site_html = repo / "site" / "index.html"
            site_html.parent.mkdir(parents=True, exist_ok=True)
            site_html.write_text("<!doctype html><html><body><h1>Site</h1></body></html>" + " " * 300, encoding="utf-8")
            _write_fake_img(og_img, size=18_000)

            # Turn 2 produced v16 MP4 (saved to out/ AND copied identically to Downloads/)
            # plus a verification contact sheet generated 3 seconds AFTER the MP4
            v16_out = repo / "build" / "out" / "Demo-Launch-v16.mp4"
            v16_dl = downloads / "Demo-Launch-v16.mp4"
            v16_sheet = conv_dir / "scratch" / "v16_contact_sheet.jpg"
            _write_fake_mp4(v16_out, b"v16data", size=28_000, mtime=turn2_ts + 10.0)
            _write_fake_mp4(v16_dl, b"v16data", size=28_000, mtime=turn2_ts + 10.5)
            _write_fake_img(v16_sheet, size=16_000, mtime=turn2_ts + 13.0)

            # Another parallel chat later edits og-image.png and site/index.html AFTER Turn 2!
            os.utime(site_html, (now - 5.0, now - 5.0))
            os.utime(og_img, (now - 2.0, now - 2.0))

            def _iso(ts: float) -> str:
                return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))

            lines = [
                json.dumps({
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": _iso(turn1_ts),
                    "content": f"<USER_REQUEST>Update {site_html} and {og_img}</USER_REQUEST>",
                }),
                json.dumps({
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso(turn1_ts + 30.0),
                    "content": f"Updated [site](file://{site_html}) and ![og](file://{og_img}).",
                }),
                json.dumps({
                    "step_index": 2,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": _iso(turn2_ts),
                    "content": "<USER_REQUEST>Fix the audio glitch and render v16</USER_REQUEST>",
                }),
                json.dumps({
                    "step_index": 3,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso(turn2_ts + 15.0),
                    "content": (
                        f"Rendered [Demo-Launch-v16.mp4](file://{v16_dl}) "
                        f"and [Demo-Launch-v16.mp4](file://{v16_out}) "
                        f"with contact sheet ![sheet](file://{v16_sheet})."
                    ),
                }),
            ]
            transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.utime(transcript, (turn2_ts + 16.0, turn2_ts + 16.0))

            sess = _parse_antigravity_transcript(transcript)
            self.assertIsNotNone(sess)
            assert sess is not None
            sess.created_at = turn1_ts - 60.0

            vis = discover_chat_visuals(sess, max_items=8)
            names = [v["name"] for v in vis]

            # 1. Playable v16 MP4 MUST be slot #1 (beats hijacked og-image/index.html AND companion scratch contact sheet!)
            self.assertGreaterEqual(len(vis), 2)
            self.assertEqual(vis[0]["name"], "Demo-Launch-v16.mp4")
            self.assertEqual(vis[0]["kind"], "video")
            # 2. Byte-identical Downloads + out/ copies collapse into a single filmstrip entry (preferring repo copy)
            self.assertEqual(names.count("Demo-Launch-v16.mp4"), 1)
            self.assertEqual(Path(vis[0]["path"]).resolve(), v16_out.resolve())
            # 3. Companion v16_contact_sheet sits cleanly right after v16.mp4, ahead of old Turn-1 files
            self.assertEqual(vis[1]["name"], "v16_contact_sheet.jpg")

    def test_frontend_visual_sig_tracks_all_slots_and_syncs_canvas_chat_nodes(self) -> None:
        src = APP_JS.read_text(encoding="utf-8")
        # 1. visualSigFor inspects all up to 8 slots, not only visuals[0]
        script = r"""
const fs = require("fs");
const assert = require("assert");
const src = fs.readFileSync("web/app.js", "utf8");
const m = src.match(/function visualSigFor\(b\) \{[\s\S]*?\n  \}/);
assert(m, "visualSigFor not found");
const visualSigFor = new Function(m[0] + "\nreturn visualSigFor;")();

const b1 = { chat_digest: { visuals: [
  { path: "/a/sheet.jpg", mtime: 1000 },
  { path: "/a/v12.mp4", mtime: 900 },
] } };
const b2 = { chat_digest: { visuals: [
  { path: "/a/sheet.jpg", mtime: 1000 },
  { path: "/a/v16.mp4", mtime: 995 },
] } };
assert.notStrictEqual(visualSigFor(b1), visualSigFor(b2));
"""
        res = subprocess.run(["node", "-e", script], cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, f"Node visualSigFor check failed:\n{res.stdout}\n{res.stderr}")

        # 2. Selection key includes top visual mtime so in-place overwrites jump back to slot 0
        self.assertIn("data-visual-selection-key", src)
        # 3. syncVirtualThreadBubbles refreshes visuals + latest_turn on canvas nodes even when previous latest_turn was ready
        self.assertIn("nb.chat_digest.visuals = vcd.visuals;", src)
        self.assertIn("(!nbLt.ready || vLtNewer)", src)
        # 4. Cross-board universe patches update matching chat nodes on non-universe boards (e.g. live)
        self.assertIn("patch.board_id === 'universe' && b.category === 'chat' && b.chat_digest && nodes.has(b.id)", src)


if __name__ == "__main__":
    unittest.main()
