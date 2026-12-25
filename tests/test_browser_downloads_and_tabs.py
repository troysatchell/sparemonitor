"""Regression tests for SpareMonitor native browser downloads and focused-tab highlight."""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
SWIFT_SRC = ROOT / "macos" / "MindboardApp.swift"
HTML_SRC = ROOT / "web" / "index.html"
CSS_SRC = ROOT / "web" / "styles.css"
JS_SRC = ROOT / "web" / "app.js"


def test_swift_native_download_manager_and_wkdownload_delegate() -> None:
    src = SWIFT_SRC.read_text(encoding="utf-8")

    assert "import UniformTypeIdentifiers" in src
    assert "final class NativeDownloadManager: NSObject, WKDownloadDelegate" in src
    assert "decideDestinationUsing response: URLResponse" in src
    assert "func downloadDidFinish(_ download: WKDownload)" in src
    assert "didFailWithError error: Error, resumeData: Data?" in src
    assert "willPerformHTTPRedirection response: HTTPURLResponse" in src
    assert "com.apple.DownloadFileFinished" in src
    assert "NSWorkspace.shared.activateFileViewerSelecting" in src
    # Must generate unique non-colliding filenames because WKDownload fails if destination exists
    assert "reservedPaths" in src
    assert r'"\(parts.stem) (\(idx))\(parts.ext)"' in src
    assert '".tar.gz"' in src


def test_swift_real_browser_handles_all_download_paths() -> None:
    src = SWIFT_SRC.read_text(encoding="utf-8")

    # Locate NativeRealBrowserController section
    rb_start = src.index("final class NativeRealBrowserController:")
    rb_end = src.index("final class WeakScriptMessageHandler:")
    rb = src[rb_start:rb_end]

    # shouldPerformDownload must be checked BEFORE targetFrame == nil so <a download target="_blank"> downloads directly
    dl_action_pos = rb.index("navigationAction.shouldPerformDownload")
    target_frame_pos = rb.index("if navigationAction.targetFrame == nil")
    assert dl_action_pos < target_frame_pos
    assert "decisionHandler(.download, preferences)" in rb

    # navigationResponse must handle both Content-Disposition: attachment AND !canShowMIMEType
    assert "NativeDownloadManager.isAttachmentDisposition(resp)" in rb
    assert "if !navigationResponse.canShowMIMEType" in rb
    assert "decisionHandler(.download)" in rb

    # Both didBecome download callbacks must attach to downloadManager
    assert "navigationAction: WKNavigationAction, didBecome download: WKDownload" in rb
    assert "navigationResponse: WKNavigationResponse, didBecome download: WKDownload" in rb
    assert "downloadManager?.attach(download" in rb

    # Transient target="_blank" download tabs should auto-close once download starts
    assert "var hasCommittedNavigation: Bool = false" in src
    assert "func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!)" in rb
    assert "func closeTransientDownloadTabIfUncommitted(id: String)" in rb

    # Tab switches & closes should emit state immediately so focused-tab highlight is instant
    act_start = rb.index("func activateTab(")
    act_end = rb.index("func closeTab(")
    assert "emitState(immediate: true)" in rb[act_start:act_end]


def test_swift_main_delegate_wires_downloads_and_bridge_actions() -> None:
    src = SWIFT_SRC.read_text(encoding="utf-8")

    del_start = src.index("final class MindboardDelegate:")
    md = src[del_start:]

    assert "private let downloadManager = NativeDownloadManager()" in md
    assert "realBrowser.downloadManager = downloadManager" in md
    assert 'pushJSResult("mindboardBrowserDownloadsUpdate", payload: payload)' in md
    assert "navigationAction.shouldPerformDownload" in md
    assert "NativeDownloadManager.isAttachmentDisposition(navigationResponse.response)" in md
    assert "navigationAction: WKNavigationAction, didBecome download: WKDownload" in md
    assert "navigationResponse: WKNavigationResponse, didBecome download: WKDownload" in md

    for action in (
        'case "getDownloads":',
        'case "revealDownload":',
        'case "openDownload":',
        'case "cancelDownload":',
        'case "openDownloadsFolder":',
        'case "clearDownloads":',
    ):
        assert action in md


def test_web_downloads_ui_and_native_cutout_registration() -> None:
    html = HTML_SRC.read_text(encoding="utf-8")
    js = JS_SRC.read_text(encoding="utf-8")
    css = CSS_SRC.read_text(encoding="utf-8")

    assert 'id="btn-web-downloads"' in html
    assert 'id="web-downloads-popover"' in html
    assert 'id="web-dl-list"' in html

    # Must punch a rounded cutout through native WKWebView so popover stays clickable above page
    assert "document.getElementById('web-downloads-popover')" in js
    assert "'web-downloads-popover'" in js
    assert "window.mindboardBrowserDownloadsUpdate =" in js
    assert "action: 'revealDownload'" in js
    assert "action: 'openDownload'" in js
    assert "action: 'cancelDownload'" in js
    assert "action: 'openDownloadsFolder'" in js
    assert "action: 'clearDownloads'" in js

    assert ".web-downloads-btn" in css
    assert ".web-downloads-popover" in css


def test_focused_browser_tab_highlight_uses_presence_tokens_and_optimistic_sync() -> None:
    css = CSS_SRC.read_text(encoding="utf-8")
    js = JS_SRC.read_text(encoding="utf-8")

    active_match = re.search(r"\.web-tab-pill\.active\s*\{([^}]*)\}", css)
    assert active_match, ".web-tab-pill.active rule missing"
    active_body = active_match.group(1)
    assert "--presence-title-bg" in active_body or "--presence-fill" in active_body
    assert "--presence-ink" in active_body
    assert "var(--surface-solid)" not in active_body

    # Active hover must preserve presence fill instead of washing out to neutral surface
    active_hover = re.search(r"\.web-tab-pill\.active:hover\s*\{([^}]*)\}", css)
    assert active_hover, ".web-tab-pill.active:hover rule missing"
    assert "--presence-title-bg" in active_hover.group(1) or "--presence-fill" in active_hover.group(1)

    # Close button and local dev indicator inside active tab must have contrast overrides
    assert ".web-tab-pill.active .web-tab-close" in css
    assert ".web-tab-pill.active .web-tab-local-dot" in css
    assert ".web-tab-pill:focus-visible" in css

    # JS must guarantee single-active resolution, aria-current, and optimistic click highlight
    assert "hasExplicitActive" in js
    assert 'aria-current="page"' in js
    assert "webState.active_tab_id = tid;" in js


def test_minimized_browser_tab_click_expands_and_restores_previous_height() -> None:
    js = JS_SRC.read_text(encoding="utf-8")

    # Tab click handler must detect minimized/shaded state, switch tab if needed before expanding, and call toggleMinimizeWebBrowser(false)
    assert "const wasMinimized = Boolean(webBrowserWin && webBrowserWin.classList.contains('minimized'));" in js
    assert "if (wasMinimized) {" in js
    assert "toggleMinimizeWebBrowser(false);" in js

    # Minimize must snapshot pre-minimize bounds (height, width, position, dragged, fillMiddle)
    assert "let webPreMinBounds = null;" in js
    assert "webPreMinBounds = {" in js
    assert "function restoreWebPreMinBounds()" in js
    assert "preferredHeight = 0" in js
    assert "const restoredMin = (wasMinimized || Boolean(webPreMinBounds)) ? restoreWebPreMinBounds() : null;" in js
    assert "preferredHeight: restoredH" in js


def test_docked_vs_detached_browser_shrink_and_close_semantics() -> None:
    js = JS_SRC.read_text(encoding="utf-8")
    css = CSS_SRC.read_text(encoding="utf-8")
    html = HTML_SRC.read_text(encoding="utf-8")
    swift = SWIFT_SRC.read_text(encoding="utf-8")

    # Docked − tucks cleanly back into the Globe (preserving tabs & pre-min bounds); docked × resets all tabs to a fresh slate
    assert 'title="Minimize to Globe (⌘B)"' in html
    assert 'title="Close &amp; Reset All Tabs"' in html
    assert "closeWebBrowser({ resetTabs: true })" in js
    assert "closeWebBrowser({ keepPreMinBounds: true })" in js
    assert "postToNativeBrowser({ action: 'resetTabs' })" in js
    assert 'case "resetTabs":' in swift
    assert "func resetAllTabs()" in swift

    # Compact floating tab bar is exclusive to detached browser mode (yellow − / performMiniaturize -> shaded 46px bar)
    assert "final class DetachedBrowserWindow: NSWindow" in swift
    assert "override func performMiniaturize(_ sender: Any?)" in swift
    assert "private func setDetachedBrowserShaded(_ shaded: Bool)" in swift
    assert 'case "setDetachedBrowserShaded":' in swift
    assert "html.detached-browser.detached-shaded #web-browser-popout" in css
    assert "postToNativeWindow({ action: 'setDetachedBrowserShaded', shaded: shouldShade })" in js

    # Detached × (windowShouldClose & last-tab ⌘W) closes back to the globe WITHOUT popping open in the main window
    assert "if let bw = detachedBrowserWindow, sender === bw {\n            redockBrowser(reopenInMain: false)" in swift
    assert "window.mindboardBrowserClosedFromDetached" in swift
    assert "window.mindboardBrowserClosedFromDetached = () =>" in js


def test_expanded_browser_mode_allows_edge_drag_resize() -> None:
    css = CSS_SRC.read_text(encoding="utf-8")
    js = JS_SRC.read_text(encoding="utf-8")

    # Resize edges and corners must stay enabled in .fullscreen mode (only hidden when .minimized or detached)
    assert ".web-browser-popout:not(.minimized) .preview-resize-edge" in css
    assert ".web-browser-popout:not(.minimized) .preview-resize-corner" in css
    assert ".web-browser-popout:not(.fullscreen):not(.minimized) .preview-resize-edge" not in css

    # Native WKWebView viewport must keep perimeter rim in .fullscreen so it never swallows edge/corner drags
    full_vp_match = re.search(r"\.web-browser-popout\.fullscreen\s+\.web-native-viewport\s*\{([^}]*)\}", css)
    assert full_vp_match, ".web-browser-popout.fullscreen .web-native-viewport rule missing"
    assert "margin: 0 9px 10px 9px" in full_vp_match.group(1)

    # JS must transition .fullscreen -> .expanded-custom using full-window safe zone without snapping back into the middle slot
    assert ".web-browser-popout.expanded-custom" in css
    assert "const startedInFull = webBrowserWin.classList.contains('fullscreen') || webBrowserWin.classList.contains('expanded-custom');" in js
    assert "webBrowserWin.classList.add('expanded-custom');" in js
    assert "if (st.startedInFull) {" in js
