"""Tests for smarter Chromium profile metadata discovery & isolated multi-profile browser tabs."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

from mindboard.browser_bridge import BrowserBridge, list_local_chrome_profiles
from mindboard.mcp_server import TOOLS, dispatch_tool


_WIN_EPOCH_OFFSET = 11_644_473_600.0


def _to_chrome_utc(unix_sec: float) -> int:
    return int((unix_sec + _WIN_EPOCH_OFFSET) * 1_000_000)


def _create_chromium_cookies_db(db_path: Path, rows: list[tuple[str, str, str, int, str]]) -> None:
    """Create a minimal Chrome v24-style Cookies SQLite DB (non-secret test fixtures only)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    cur = con.cursor()
    cur.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    cur.execute("INSERT INTO meta VALUES ('version', '24')")
    cur.execute(
        """CREATE TABLE cookies (
            host_key TEXT NOT NULL,
            top_frame_site_key TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL,
            value TEXT NOT NULL DEFAULT '',
            encrypted_value BLOB NOT NULL DEFAULT X'',
            path TEXT NOT NULL DEFAULT '/',
            expires_utc INTEGER NOT NULL DEFAULT 0
        )"""
    )
    for host, name, path, expires_utc, top_frame in rows:
        cur.execute(
            "INSERT INTO cookies (host_key, top_frame_site_key, name, path, expires_utc) VALUES (?, ?, ?, ?, ?)",
            (host, top_frame, name, path, expires_utc),
        )
    con.commit()
    con.close()


def test_list_local_chrome_profiles_rich_metadata_wal_and_sorting(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "mindboard.browser_bridge.detect_default_browser_bundle_id",
        lambda home=None: "com.vivaldi.Vivaldi",
    )
    now = time.time()
    future = _to_chrome_utc(now + 86400 * 30)
    past = _to_chrome_utc(now - 86400 * 30)

    # 1. Active Vivaldi profile (default browser, WAL newer than Cookies, 3 Gmail slots, multi-X, Reddit, GitHub)
    viv_root = tmp_path / "Library/Application Support/Vivaldi"
    viv_def = viv_root / "Default"
    viv_def.mkdir(parents=True)
    (viv_root / "Local State").write_text(
        json.dumps({"profile": {"info_cache": {"Default": {"name": "Work", "active_time": now - 120}}}}),
        encoding="utf-8",
    )
    viv_db = viv_def / "Cookies"
    _create_chromium_cookies_db(
        viv_db,
        [
            (".x.com", "auth_token", "/", future, ""),
            (".x.com", "auth_multi", "/", future, ""),
            (".google.com", "SID", "/", future, ""),
            ("mail.google.com", "COMPASS", "/mail/u/0", future, ""),
            ("mail.google.com", "COMPASS", "/mail/u/1", future, ""),
            ("mail.google.com", "COMPASS", "/mail/u/2", future, ""),
            (".reddit.com", "reddit_session", "/", future, ""),
            ("github.com", "user_session", "/", future, ""),
            # Partitioned & expired rows must be excluded from active_cookies
            (".x.com", "guest_part", "/", future, "https://embed.example"),
            (".google.com", "OLD_SID", "/", past, ""),
        ],
    )
    # Set Cookies mtime to 2 days ago, but Cookies-wal mtime to right now
    old_ts = now - 86400 * 2
    os.utime(viv_db, (old_ts, old_ts))
    viv_wal = Path(f"{viv_db}-wal")
    viv_wal.write_bytes(b"")
    os.utime(viv_wal, (now - 5, now - 5))

    # 2. Chrome Default profile with multiple emails in Preferences.account_info + stale Profile 3
    chr_root = tmp_path / "Library/Application Support/Google/Chrome"
    chr_def = chr_root / "Default"
    chr_p3 = chr_root / "Profile 3"
    chr_def.mkdir(parents=True)
    chr_p3.mkdir(parents=True)
    (chr_root / "Local State").write_text(
        json.dumps(
            {
                "profile": {
                    "info_cache": {
                        "Default": {
                            "name": "Person 1",
                            "gaia_name": "Alex",
                            "user_name": "alex@example.com",
                            "active_time": old_ts,
                        },
                        "Profile 3": {
                            "name": "Old Work",
                            "user_name": "old@example.edu",
                            "active_time": now - 86400 * 400,
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (chr_def / "Preferences").write_text(
        json.dumps(
            {
                "account_info": [
                    {"email": "alex@example.com"},
                    {"email": "second@example.com"},
                ]
            }
        ),
        encoding="utf-8",
    )
    _create_chromium_cookies_db(
        chr_def / "Cookies",
        [
            (".google.com", "__Secure-1PSID", "/", future, ""),
            ("mail.google.com", "COMPASS", "/mail/u/0", future, ""),
            ("mail.google.com", "COMPASS", "/mail/u/1", future, ""),
            (".x.com", "auth_token", "/", future, ""),
        ],
    )
    os.utime(chr_def / "Cookies", (old_ts, old_ts))

    _create_chromium_cookies_db(
        chr_p3 / "Cookies",
        [
            (".google.com", "SID", "/", past, ""),
        ],
    )

    profiles = list_local_chrome_profiles(home=tmp_path)
    assert len(profiles) == 3

    # Vivaldi Default should sort #1 (active + default browser + freshest WAL mtime)
    first = profiles[0]
    assert first["id"] == "vivaldi::Default"
    assert first["is_default_browser"] is True
    assert first["cookies_mtime"] >= now - 10
    assert first["active_cookies"] == 8
    assert first["gmail_slots"] == 3
    assert first["x_multi_account"] is True
    assert first["has_x"] is True
    assert first["has_reddit"] is True
    assert first["has_github"] is True
    assert first["has_google"] is True

    # Chrome Default should sort #2 with both emails discovered from Preferences
    second = profiles[1]
    assert second["id"] == "chrome::Default"
    assert second["emails"] == ["alex@example.com", "second@example.com"]
    assert second["gmail_slots"] == 2
    assert second["x_multi_account"] is False
    assert second["active_cookies"] == 4

    # Expired Profile 3 sorts last
    third = profiles[2]
    assert third["id"] == "chrome::Profile 3"
    assert third["active_cookies"] == 0


def test_browser_bridge_profile_state_and_offline_profiles_action() -> None:
    bridge = BrowserBridge()
    bridge.update_channel_state(
        "web",
        {
            "open": True,
            "engine": "macos-wkwebview",
            "active_profile_id": "prof-brand",
            "supports_isolated_profiles": True,
            "profiles": [
                {"id": "default", "name": "Main", "color": "sky", "is_default": True},
                {"id": "prof-brand", "name": "Brand", "color": "periwinkle", "is_default": False},
            ],
        },
    )
    status = bridge.get_status("web")["state"]
    assert status["active_profile_id"] == "prof-brand"
    assert len(status["profiles"]) == 2

    res = bridge.execute_command("web", "profiles", {}, broadcast_fn=lambda _ev, _d: None, timeout=0.05)
    assert res["ok"] is True
    assert res["active_profile_id"] == "prof-brand"
    assert [p["name"] for p in res["profiles"]] == ["Main", "Brand"]


def test_mcp_browser_open_forwards_profile_argument() -> None:
    open_tool = next(t for t in TOOLS if t["name"] == "sparemonitor_browser_open")
    assert "profile" in open_tool["inputSchema"]["properties"]

    seen: list[tuple[str, dict]] = []

    class _FakeClient:
        def call(self, path: str, body: dict | None = None, timeout: float = 10.0):
            seen.append((path, dict(body or {})))
            return 200, {"ok": True, "url": (body or {}).get("url", "")}

    out = dispatch_tool(
        "sparemonitor_browser_open",
        {"url": "https://x.com/home", "profile": "Brand"},
        _FakeClient(),  # type: ignore[arg-type]
    )
    assert out["ok"] is True
    assert seen and seen[0][0] == "/api/browser/act"
    assert seen[0][1]["profile"] == "Brand"


def test_swift_and_frontend_multi_profile_wiring_contracts() -> None:
    root = Path(__file__).resolve().parents[1]
    swift_src = (root / "macos/MindboardApp.swift").read_text(encoding="utf-8")
    html_src = (root / "web/index.html").read_text(encoding="utf-8")
    js_src = (root / "web/app.js").read_text(encoding="utf-8")

    # Swift macOS 14+ guard around WKWebsiteDataStore(forIdentifier:) & WAL mtime check
    assert "WKWebsiteDataStore(forIdentifier:" in swift_src
    assert "if #available(macOS 14.0, *)" in swift_src
    assert 'dbURL.path + "-wal"' in swift_src
    assert 'case "createBrowserProfile":' in swift_src
    assert 'case "reopenTabInProfile":' in swift_src

    # Popover exists in HTML and is registered in native WKWebView overlay cutouts
    assert 'id="web-profile-popover"' in html_src
    assert 'id="web-chrome-freshness"' in html_src
    assert "'web-profile-popover'" in js_src
    assert "computeFreshnessRecommendation" in js_src
