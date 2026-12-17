"""Tests for multi-monitor screenshot coordinate resolution in capture-preview."""
from __future__ import annotations

import sys
import pytest

from mindboard.dispatch import (
    _macos_active_display_bounds,
    _macos_find_sparemonitor_window_bounds,
    _rect_intersects_any_display,
    _resolve_capture_rect,
)


def test_native_mac_uses_cg_window_bounds_on_upper_secondary_display() -> None:
    displays = [
        (0.0, 0.0, 1728.0, 1117.0),
        (-467.0, -1440.0, 2560.0, 1440.0),
    ]
    # Simulate WKWebView reporting Cocoa bottom-left screenY=1117 -> sy=1237 (off all displays)
    rx, ry, rw, rh = _resolve_capture_rect(
        x=733,
        y=1237,
        w=920,
        h=680,
        native_mac=True,
        detached_role="",
        rel_x=1200,
        rel_y=120,
        viewport_w=2560,
        viewport_h=1440,
        screen_y=1117,
        displays=displays,
        window_bounds=(-467.0, -1440.0, 2560.0, 1440.0),
    )
    assert (rx, ry, rw, rh) == (733, -1320, 920, 680)
    assert _rect_intersects_any_display(rx, ry, rw, rh, displays)


def test_native_mac_detached_browser_with_chrome_offset() -> None:
    displays = [
        (0.0, 0.0, 1728.0, 1117.0),
        (-1920.0, 0.0, 1920.0, 1080.0),
    ]
    rx, ry, rw, rh = _resolve_capture_rect(
        x=10,
        y=20,
        w=900,
        h=650,
        native_mac=True,
        detached_role="browser",
        rel_x=20,
        rel_y=52,
        viewport_w=980,
        viewport_h=740,
        displays=displays,
        window_bounds=(-1500.0, 100.0, 980.0, 740.0),
    )
    assert (rx, ry, rw, rh) == (-1480, 152, 900, 650)
    assert _rect_intersects_any_display(rx, ry, rw, rh, displays)


def test_non_native_browser_flips_cocoa_y_when_outside_displays() -> None:
    displays = [
        (0.0, 0.0, 1728.0, 1117.0),
        (-467.0, -1440.0, 2560.0, 1440.0),
    ]
    # Non-native browser sent Cocoa origin.y=1117 + rel_y=120 = 1237, which misses all displays
    rx, ry, rw, rh = _resolve_capture_rect(
        x=200,
        y=1237,
        w=800,
        h=600,
        native_mac=False,
        rel_x=667,
        rel_y=120,
        viewport_w=2560,
        viewport_h=1440,
        screen_y=1117,
        displays=displays,
    )
    assert (rx, ry, rw, rh) == (200, -1320, 800, 600)
    assert _rect_intersects_any_display(rx, ry, rw, rh, displays)


def test_primary_display_coords_unchanged() -> None:
    displays = [(0.0, 0.0, 1728.0, 1117.0)]
    rx, ry, rw, rh = _resolve_capture_rect(
        x=400,
        y=150,
        w=800,
        h=600,
        native_mac=False,
        displays=displays,
    )
    assert (rx, ry, rw, rh) == (400, 150, 800, 600)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS CoreGraphics/AppKit display query requires macOS")
def test_live_macos_display_query_returns_valid_rects() -> None:
    displays = _macos_active_display_bounds()
    assert len(displays) >= 1
    for _x, _y, w, h in displays:
        assert w > 0 and h > 0
    # Smoke-test window query never raises even if app is or isn't running
    win = _macos_find_sparemonitor_window_bounds()
    if win is not None:
        assert win[2] >= 200 and win[3] >= 200
