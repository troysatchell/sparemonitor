from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_native_web_extensions_swift_wiring():
    swift = (ROOT / "macos" / "MindboardApp.swift").read_text(encoding="utf-8")
    assert "final class NativeWebExtensionsManager" in swift
    assert "WKWebExtensionController" in swift
    assert "ghmbeldphafepmbegfdlkpapadhbakde" in swift
    assert "makeProtonAuthBridgeScript" in swift
    assert "toggleWebExtensionPopup" in swift
    assert "setWebExtensionEnabled" in swift
    assert "openWebExtensionOptions" in swift
    assert "importWebExtension" in swift
    assert "refreshWebExtensions" in swift
    # Verify macOS 13 deployment target availability guards are intact
    assert "@available(macOS 15.4, *)" in swift
    assert "if #available(macOS 15.4, *)" in swift


def test_web_extensions_toolbar_and_sheet_ui():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "web" / "styles.css").read_text(encoding="utf-8")

    assert 'id="web-ext-toolbar"' in html
    assert 'id="web-webext-section"' in html
    assert 'id="web-webext-list"' in html
    assert 'id="btn-web-webext-add"' in html
    assert 'id="btn-web-webext-rescan"' in html

    assert "function renderWebExtToolbar()" in js
    assert "toggleWebExtensionPopup" in js
    assert "setWebExtensionEnabled" in js
    assert "openWebExtensionOptions" in js
    assert "importWebExtension" in js
    assert "refreshWebExtensions" in js

    assert ".web-ext-toolbar" in css
    assert ".web-ext-btn" in css
    assert ".web-ext-badge" in css
    assert ".web-webext-row" in css
