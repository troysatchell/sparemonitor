"""Regression tests for the macOS menu bar SpareMonitor template logo."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class StatusBarIconTests(unittest.TestCase):
    def test_make_icon_defines_monochrome_status_bar_template(self) -> None:
        spec = importlib.util.spec_from_file_location("sm_make_icon", REPO_ROOT / "macos" / "make_icon.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        self.assertNotIn("#DF2B20", mod.ICON_SVG_LIGHT)
        self.assertNotIn("#DF2B20", mod.ICON_SVG_DARK)
        self.assertNotIn("#DF2B20", mod.ICON_SVG_STATUS_BAR)
        self.assertIn('fill="#000000"', mod.ICON_SVG_STATUS_BAR)
        self.assertEqual((mod._STATUS_BAR_PT_W, mod._STATUS_BAR_PT_H), (21, 19))

    def test_macos_app_uses_status_bar_logo_template_not_dot_hexagon(self) -> None:
        swift_src = (REPO_ROOT / "macos" / "MindboardApp.swift").read_text(encoding="utf-8")
        self.assertIn("StatusBarIconTemplate", swift_src)
        self.assertIn("composed.isTemplate = true", swift_src)
        self.assertNotIn("circle.hexagongrid.fill", swift_src)


if __name__ == "__main__":
    unittest.main()
