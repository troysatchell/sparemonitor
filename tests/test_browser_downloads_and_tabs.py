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
