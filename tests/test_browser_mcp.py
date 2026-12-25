"""Tests for SpareMonitor browser bridge fixes, stdio MCP server, agent_connect, and PreToolUse guardrail."""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
from typing import Any

from mindboard.agent_connect import RULE_START, connect_all_agents, get_agent_connect_status
from mindboard.browser_bridge import BROWSER_AGENT_JS, BrowserBridge
from mindboard.mcp_server import (
    TOOLS,
    _read_mcp_message,
    _write_mcp_message,
    handle_jsonrpc_message,
)


class _StubBridgeClient:
    def __init__(self, responses: dict[str, dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.responses = responses or {}

    def call(self, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        self.calls.append((path, payload))
        if path in self.responses:
            return 200, self.responses[path]
        return 200, {"ok": True, "path": path, "payload": payload}


def test_browser_bridge_readonly_tab_permissions_and_branding() -> None:
    bridge = BrowserBridge()
    # Co-Pilot is ON by default so agents can act in SpareMonitor's browser immediately when asked
    assert bridge.get_status("web")["state"]["mode"] == "copilot"
    ok_default_click, err_default_click = bridge.check_permission("web", "click", {"ref": "@e1"})
    assert ok_default_click and err_default_click is None

    bridge.update_channel_state(
        "web",
        {
            "open": True,
            "mode": "readonly",
            "url": "https://open.spotify.com/collection/tracks",
            "active_tab_id": "wtab-1",
            "tabs": [
                {"id": "wtab-1", "url": "https://open.spotify.com/collection/tracks", "active": True},
                {"id": "wtab-2", "url": "http://127.0.0.1:8844/preview-file/site/studio.html", "active": False},
                {"id": "wtab-3", "url": "https://example.com", "active": False},
            ],
        },
    )

    # switch_tab and screenshot must be allowed even when active tab is external in Read-Only
    ok_sw, err_sw = bridge.check_permission("web", "switch_tab", {"tab_id": "wtab-2"})
    assert ok_sw and err_sw is None

    ok_shot, err_shot = bridge.check_permission("web", "screenshot", {})
    assert ok_shot and err_shot is None

    # close_tab on localhost tab is allowed in Read-Only
    ok_close_local, err_close_local = bridge.check_permission("web", "close_tab", {"tab_id": "wtab-2"})
    assert ok_close_local and err_close_local is None

    # close_tab on external user tab is blocked in Read-Only, with SpareMonitor branding
    ok_close_ext, err_close_ext = bridge.check_permission("web", "close_tab", {"tab_id": "wtab-3"})
    assert not ok_close_ext and err_close_ext is not None
    assert err_close_ext["status"] == "readonly_blocked"
    assert "SpareMonitor" in err_close_ext["error"]
    assert "MindboarD" not in err_close_ext["error"]

    # close_tab on an agent-opened external tab is allowed
    bridge._agent_opened_tab_ids.add("wtab-3")
    ok_close_agent, err_close_agent = bridge.check_permission("web", "close_tab", {"tab_id": "wtab-3"})
    assert ok_close_agent and err_close_agent is None

    # No hardcoded founder name or legacy brand inside public BROWSER_AGENT_JS
    assert "window.__mbAgent._v === 7" in BROWSER_AGENT_JS
    assert "isVisibleChallengeEl" in BROWSER_AGENT_JS
    assert "Troy" not in BROWSER_AGENT_JS
    assert "MindboarD" not in BROWSER_AGENT_JS


def test_mcp_server_protocol_and_tool_dispatch() -> None:
    stub = _StubBridgeClient()

    init_resp = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        stub,  # type: ignore[arg-type]
    )
    assert init_resp is not None
    assert init_resp["result"]["protocolVersion"] == "2025-03-26"
    assert init_resp["result"]["serverInfo"]["name"] == "sparemonitor"
    assert "NEVER launch Chrome" in init_resp["result"]["instructions"]

    list_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, stub)  # type: ignore[arg-type]
    assert list_resp is not None
    assert len(list_resp["result"]["tools"]) == len(TOOLS)
    tool_names = {t["name"] for t in list_resp["result"]["tools"]}
    assert "sparemonitor_browser_open" in tool_names
    assert "sparemonitor_browser_screenshot" in tool_names
    assert "sparemonitor_browser_tabs" in tool_names

    # Notification produces no response
    assert handle_jsonrpc_message({"jsonrpc": "2.0", "method": "notifications/initialized"}, stub) is None  # type: ignore[arg-type]

    # Open defaults to non-clobbering action='open'
    open_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "sparemonitor_browser_open", "arguments": {"url": "http://127.0.0.1:3000"}},
        },
        stub,  # type: ignore[arg-type]
    )
    assert open_resp is not None and open_resp["result"]["isError"] is False
    assert stub.calls[-1] == ("/api/browser/act", {"channel": "web", "action": "open", "url": "http://127.0.0.1:3000"})

    # Switch tab
    sw_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "sparemonitor_browser_tabs", "arguments": {"action": "switch", "tab_id": "wtab-2"}},
        },
        stub,  # type: ignore[arg-type]
    )
    assert sw_resp is not None and sw_resp["result"]["isError"] is False
    assert stub.calls[-1] == ("/api/browser/act", {"channel": "web", "action": "switch_tab", "tab_id": "wtab-2"})

    # Framing roundtrip (both line and Content-Length)
    line_buf = io.BytesIO()
    _write_mcp_message(line_buf, {"jsonrpc": "2.0", "id": 9, "method": "ping"}, "line")
    line_buf.seek(0)
    parsed_line, mode_line = _read_mcp_message(line_buf)
    assert mode_line == "line" and parsed_line == {"jsonrpc": "2.0", "id": 9, "method": "ping"}

    lsp_buf = io.BytesIO()
    _write_mcp_message(lsp_buf, {"jsonrpc": "2.0", "id": 10, "method": "ping"}, "lsp")
    lsp_buf.seek(0)
    parsed_lsp, mode_lsp = _read_mcp_message(lsp_buf)
    assert mode_lsp == "lsp" and parsed_lsp == {"jsonrpc": "2.0", "id": 10, "method": "ping"}


def test_agent_connect_idempotent_and_reversible(tmp_path: Path) -> None:
    # Seed realistic pre-existing configs including a symlinked Antigravity config
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"existing": {"command": "foo"}}}), encoding="utf-8")
    (tmp_path / ".claude" / "settings.json").write_text(json.dumps({"hooks": {}}), encoding="utf-8")
    (tmp_path / ".claude" / "CLAUDE.md").write_text("# My Existing Rules\nKeep this.\n", encoding="utf-8")

    (tmp_path / ".cursor").mkdir()
    (tmp_path / ".cursor" / "mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "bar"}}}), encoding="utf-8")

    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_text('[projects."/tmp/demo"]\ntrust_level = "trusted"\n', encoding="utf-8")

    (tmp_path / ".config" / "devin").mkdir(parents=True)
    (tmp_path / ".codeium" / "windsurf").mkdir(parents=True)
    vscode_dir = tmp_path / "Library" / "Application Support" / "Code" / "User"
    vscode_dir.mkdir(parents=True)

    real_ag_target = tmp_path / "real_mcp_config.json"
    real_ag_target.write_text("{}", encoding="utf-8")
    (tmp_path / ".gemini" / "antigravity").mkdir(parents=True)
    ag_link = tmp_path / ".gemini" / "antigravity" / "mcp_config.json"
    ag_link.symlink_to(real_ag_target)

    res1 = connect_all_agents(home=tmp_path, extra_bin_dirs=[])
    assert res1["ok"] is True
    assert (tmp_path / ".local" / "bin" / "sparemonitor").is_file()
    assert ag_link.is_symlink()  # symlink preserved!

    status = get_agent_connect_status(home=tmp_path)
    assert status["cli_installed"] is True
    assert status["mcp"] == {
        "claude_code": True,
        "cursor": True,
        "antigravity": True,
        "codex": True,
        "devin": True,
        "windsurf": True,
        "vscode": True,
    }
    assert status["rules"] == {
        "claude_md": True,
        "codex_agents_md": True,
        "gemini_md": True,
        "devin_agents_md": True,
        "cursor_mdc": True,
        "windsurf_rules_md": True,
        "vscode_instructions": True,
        "shared_skill": True,
    }
    assert set(status["claude_hooks"]) == {"PostToolUse", "PreToolUse", "UserPromptSubmit"}

    # Pre-existing MCP & CLAUDE.md content preserved
    claude_cfg = json.loads((tmp_path / ".claude.json").read_text(encoding="utf-8"))
    assert "existing" in claude_cfg["mcpServers"] and "sparemonitor" in claude_cfg["mcpServers"]
    claude_md = (tmp_path / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
    assert "# My Existing Rules" in claude_md and RULE_START in claude_md

    # Second run is 100% idempotent
    res2 = connect_all_agents(home=tmp_path, extra_bin_dirs=[])
    assert res2["mcp"]["claude_code"]["status"] == "already_configured"
    assert res2["mcp"]["codex"]["status"] == "already_configured"
    assert res2["rules"]["claude_md"]["status"] == "already_configured"
    assert res2["hooks"]["status"] == "already_configured"

    # Uninstall cleanly restores user files without touching pre-existing entries
    res_un = connect_all_agents(home=tmp_path, extra_bin_dirs=[], uninstall=True)
    assert res_un["ok"] is True
    assert not (tmp_path / ".local" / "bin" / "sparemonitor").exists()
    claude_cfg_after = json.loads((tmp_path / ".claude.json").read_text(encoding="utf-8"))
    assert "existing" in claude_cfg_after["mcpServers"] and "sparemonitor" not in claude_cfg_after["mcpServers"]
    claude_md_after = (tmp_path / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
    assert "# My Existing Rules" in claude_md_after and RULE_START not in claude_md_after


def test_claude_pretooluse_stray_browser_guardrail() -> None:
    hook_path = Path(__file__).resolve().parent.parent / "scripts" / "claude_mindboard_hook.py"
    spec = importlib.util.spec_from_file_location("claude_mindboard_hook", hook_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Blocks stray `open http://...` when SpareMonitor is live
    blocked = mod.handle_pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": "open http://localhost:3000/dashboard"}},
        is_live_fn=lambda: True,
    )
    assert blocked is not None
    assert blocked["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "sparemonitor browser open" in blocked["hookSpecificOutput"]["permissionDecisionReason"]

    # Blocks `open -a "Google Chrome"` and `playwright open` when live
    assert mod.handle_pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": 'open -a "Google Chrome" https://example.com'}},
        is_live_fn=lambda: True,
    ) is not None
    assert mod.handle_pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": "npx playwright open http://127.0.0.1:5173"}},
        is_live_fn=lambda: True,
    ) is not None
    assert mod.handle_pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": "open site/index.html"}},
        is_live_fn=lambda: True,
    ) is not None

    # Passes through when SpareMonitor is NOT running
    assert mod.handle_pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": "open http://localhost:3000"}},
        is_live_fn=lambda: False,
    ) is None

    # Passes through normal commands and explicit sparemonitor commands
    assert mod.handle_pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": 'sparemonitor browser open "http://localhost:3000"'}},
        is_live_fn=lambda: True,
    ) is None
    assert mod.handle_pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": "git status"}},
        is_live_fn=lambda: True,
    ) is None


def test_repo_site_launch_discovery_and_local_url_normalization(tmp_path: Path) -> None:
    import time as _time
    from types import SimpleNamespace
    from mindboard.browser_bridge import normalize_browser_url
    from mindboard.context import discover_chat_visuals

    # Relative HTML paths never turn into broken https://site/index.html external URLs
    assert normalize_browser_url("/preview-file/mindboard/site/index.html") == "http://127.0.0.1:8844/preview-file/mindboard/site/index.html"
    site_dir = tmp_path / "demo-repo" / "site"
    site_dir.mkdir(parents=True)
    site_html = site_dir / "index.html"
    site_html.write_text(
        "<!doctype html><html><head><meta charset='utf-8'><title>SpareMonitor Launch</title></head>"
        "<body><main><h1>7 Pain Chapters</h1><p>Live second-screen command center.</p></main></body></html>",
        encoding="utf-8",
    )

    # G1 security gate: raw local filesystem paths and file:// URIs are rejected by normalize_browser_url
    assert normalize_browser_url(str(site_html)) == ""
    assert normalize_browser_url(f"file://{site_html}") == ""
    assert not normalize_browser_url("site/index.html").startswith("https://site/")

    # Allowed workspace files are mapped safely to /preview-file/<repo>/<rel> by /api/browser/act
    import threading
    import urllib.request
    from mindboard.server import make_server

    boards_dir = tmp_path / "boards"
    boards_dir.mkdir(parents=True, exist_ok=True)
    web_dir = Path(__file__).resolve().parent.parent / "web"
    srv, store, _hub, stop_ev = make_server(
        "127.0.0.1",
        0,
        boards_dir=boards_dir,
        web_dir=web_dir,
        enable_live_context=False,
        bug_endpoint="",
    )
    store.create_board("Demo Repo", workspace_root=str(tmp_path / "demo-repo"), auto_populate_docs=False)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/browser/act",
            data=json.dumps(
                {
                    "channel": "web",
                    "action": "open",
                    "url": str(site_html),
                    "workspace_root": str(tmp_path / "demo-repo"),
                    "timeout": 0.2,
                }
            ).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-SpareMonitor-Token": srv.auth_token,
            },
            method="POST",
        )
        with opener.open(req, timeout=3.0) as resp:
            act_data = json.loads(resp.read().decode("utf-8"))
        assert act_data["ok"] is True
        assert act_data["url"] == f"http://127.0.0.1:{port}/preview-file/demo-repo/site/index.html"
    finally:
        stop_ev.set()
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3.0)

    # discover_chat_visuals catches standalone repo HTML site launches with is_embed=False & /preview-file/ URL
    now_ts = _time.time()
    fake_session = SimpleNamespace(
        source="claude",
        path=tmp_path / "session.jsonl",
        repo_root=str(tmp_path / "demo-repo"),
        created_at=now_ts - 60.0,
        mtime=now_ts,
        reply_media=[],
        user_media=[],
        touched_media=[],
        touched_files=[
            "site/index.html",
            str(Path(__file__).resolve().parent.parent / "web" / "index.html"),  # SpareMonitor's own app shell must be skipped
        ],
    )
    vis = discover_chat_visuals(fake_session)  # type: ignore[arg-type]
    assert len(vis) == 1
    assert vis[0]["kind"] == "html"
    assert vis[0]["is_embed"] is False
    assert vis[0]["preview_url"] == "/preview-file/demo-repo/site/index.html"
    assert vis[0]["label"] == "SpareMonitor Launch"

    # CLI _cmd_browser imports cleanly and constructs open payload with workspace_root
    import argparse
    from unittest.mock import patch
    from mindboard import cli as mb_cli

    captured: list[tuple[str, dict | None]] = []

    class _FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps({"ok": True, "url": "http://127.0.0.1:8844/preview-file/demo-repo/site/index.html"}).encode("utf-8")

    class _FakeOpener:
        def open(self, req, timeout=6.0):
            captured.append((req.full_url, json.loads(req.data.decode("utf-8")) if req.data else None))
            return _FakeResp()

    ns = argparse.Namespace(
        port=8844,
        channel="web",
        browser_action="open",
        target="site/index.html",
        value="",
        same_tab=False,
        submit=False,
        board="",
        limit=60,
        json_out=True,
    )
    with patch("urllib.request.build_opener", return_value=_FakeOpener()):
        rc = mb_cli._cmd_browser(ns)
    assert rc == 0
    assert captured and captured[0][0].endswith("/api/browser/act")
    assert captured[0][1] is not None and captured[0][1]["url"] == "site/index.html"
    assert captured[0][1]["workspace_root"]




def test_browser_upload_path_validation_and_permission(tmp_path, monkeypatch):
    """Upload validates regular files inside home, blocks secrets/outside-home, and honors readonly mode."""
    import os
    from mindboard.browser_bridge import BrowserBridge, validate_upload_paths, BROWSER_AGENT_JS

    monkeypatch.setenv("HOME", str(tmp_path))
    home = os.path.expanduser("~")
    sample_file = tmp_path / "resume.pdf"
    sample_file.write_bytes(b"%PDF-1.4\n")
    repo_file = os.path.realpath(str(sample_file))

    # 1. Missing path rejected
    paths, err = validate_upload_paths({})
    assert not paths and err

    # 2. Outside home rejected (/etc/hosts)
    paths, err = validate_upload_paths({"path": "/etc/hosts"})
    assert not paths and "outside home" in (err or "").lower()

    # 3. Sensitive directory / dotfile rejected
    paths, err = validate_upload_paths({"path": os.path.join(home, ".ssh", "id_rsa")})
    assert not paths and err

    paths, err = validate_upload_paths({"path": os.path.join(home, ".env")})
    assert not paths and err

    # 4. Valid file inside home passes
    paths, err = validate_upload_paths({"path": repo_file})
    assert err is None and paths == [repo_file]

    # 5. BrowserBridge permission check enforces readonly mode on external origins
    bridge = BrowserBridge(default_mode="readonly")
    bridge.update_channel_state("web", {"url": "https://www.governmentjobs.com/careers/boston"})
    ok, denial = bridge.check_permission("web", "upload", {"path": repo_file})
    assert not ok and denial and denial["status"] == "readonly_blocked"

    bridge.set_web_mode("copilot")
    payload = {"path": repo_file}
    ok, denial = bridge.check_permission("web", "upload", payload)
    assert ok and denial is None
    assert payload["paths"] == [repo_file]

    # 6. BROWSER_AGENT_JS clears stale SPA refs and exposes _v: 7 + upload + PointerEvent coords + Shadow DOM
    assert "removeAttribute('data-mb-ref')" in BROWSER_AGENT_JS
    assert "action === 'upload'" in BROWSER_AGENT_JS
    assert "PointerEvent" in BROWSER_AGENT_JS
    assert "_v: 7" in BROWSER_AGENT_JS


def test_mcp_browser_upload_tool_dispatch():
    """sparemonitor_browser_upload is registered and forwards path + ref to /api/browser/act."""
    import os
    from mindboard import mcp_server

    names = [t["name"] for t in mcp_server.TOOLS]
    assert "sparemonitor_browser_upload" in names

    calls: list[tuple[str, dict]] = []

    class _FakeClient:
        def call(self, endpoint, payload=None):
            calls.append((endpoint, dict(payload or {})))
            return 200, {"ok": True, "action": "upload", "panel_handled": True, "files": ["resume.pdf"]}

    repo_file = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "pyproject.toml"))
    res = mcp_server.dispatch_tool(
        "sparemonitor_browser_upload",
        {"path": repo_file, "ref": "@e5"},
        _FakeClient(),
    )
    assert res["ok"] is True
    assert calls == [
        ("/api/browser/act", {"channel": "web", "action": "upload", "path": repo_file, "ref": "@e5"})
    ]


def test_human_yield_auto_spotlight_and_one_tap_resume() -> None:
    """When a live page hits Cloudflare/CAPTCHA or await_human is called, SpareMonitor broadcasts
    browser_human_yield, waits for the user's physical completion (or Resume Agent click), and
    returns a fresh post-challenge snapshot in the same tool call."""
    import threading
    import time

    bridge = BrowserBridge()
    bridge.update_channel_state(
        "web",
        {
            "open": True,
            "engine": "macos-wkwebview",
            "url": "https://dash.cloudflare.com/",
            "active_tab_id": "wtab-cf",
        },
    )

    events: list[tuple[str, dict[str, Any]]] = []
    snap_counter = {"n": 0}

    def fake_broadcast(event_name: str, data: dict[str, Any]) -> None:
        events.append((event_name, dict(data)))
        if event_name == "browser_cmd":
            cid = data["cmd_id"]
            act = data["action"]
            if act == "open":
                # Initial navigation lands on a Cloudflare Turnstile interstitial
                threading.Timer(
                    0.02,
                    lambda: bridge.complete_command(
                        cid,
                        {
                            "ok": True,
                            "url": "https://dash.cloudflare.com/",
                            "title": "Just a moment...",
                            "gate": "captcha_or_challenge",
                            "active_tab_id": "wtab-cf",
                            "elements": [],
                        },
                    ),
                ).start()
            elif act == "snapshot":
                snap_counter["n"] += 1
                # First poll: user hasn't tapped checkbox yet; second+ poll: user tapped & dashboard loaded!
                cleared = snap_counter["n"] >= 2
                threading.Timer(
                    0.02,
                    lambda: bridge.complete_command(
                        cid,
                        {
                            "ok": True,
                            "url": "https://dash.cloudflare.com/workers",
                            "title": "Workers & Pages · Cloudflare" if cleared else "Just a moment...",
                            "gate": "" if cleared else "captcha_or_challenge",
                            "active_tab_id": "wtab-cf",
                            "elements": ([{"ref": "@e1", "tag": "button", "label": "Create application"}] if cleared else []),
                        },
                    ),
                ).start()

    res = bridge.execute_command(
        "web",
        "open",
        {"url": "https://dash.cloudflare.com/", "human_timeout": 5.0, "_poll_interval": 0.08},
        fake_broadcast,
    )
    assert res["ok"] is True
    assert res["status"] == "human_completed"
    assert res["human_cleared"] is True
    assert res["resolution"] == "gate_cleared"
    assert res["previous_gate"] == "captcha_or_challenge"
    assert res["title"] == "Workers & Pages · Cloudflare"
    assert res["elements"] and res["elements"][0]["ref"] == "@e1"

    hy_events = [d for name, d in events if name == "browser_human_yield"]
    assert len(hy_events) >= 2
    assert hy_events[0]["active"] is True
    assert hy_events[0]["gate"] == "captcha_or_challenge"
    assert hy_events[0]["domain"] == "dash.cloudflare.com"
    assert hy_events[-1]["active"] is False
    assert hy_events[-1]["resolution"] == "gate_cleared"

    # Explicit login/2FA handoff resolved via user clicking "Resume Agent"
    def login_broadcast(event_name: str, data: dict[str, Any]) -> None:
        if event_name == "browser_human_yield" and data.get("active"):
            yid = data["yield_id"]
            threading.Timer(
                0.06,
                lambda: bridge.resolve_human_yield(yid, action="complete", resolution="external_cookie_synced", broadcast_fn=login_broadcast),
            ).start()
        elif event_name == "browser_cmd" and data.get("action") == "snapshot":
            cid = data["cmd_id"]
            threading.Timer(
                0.01,
                lambda: bridge.complete_command(
                    cid,
                    {
                        "ok": True,
                        "url": "https://dash.cloudflare.com/account",
                        "title": "Account Home",
                        "gate": "",
                        "elements": [{"ref": "@e1", "tag": "a", "label": "Domains"}],
                    },
                ),
            ).start()

    res_login = bridge.execute_command(
        "web",
        "await_human",
        {"reason": "Sign in & approve 2FA", "gate": "login_or_2fa", "human_timeout": 5.0, "_poll_interval": 0.25},
        login_broadcast,
    )
    assert res_login["ok"] is True
    assert res_login["status"] == "human_completed"
    assert res_login["resolution"] == "external_cookie_synced"
    assert res_login["title"] == "Account Home"

    # User clicking "Stop" cancels cleanly
    def cancel_broadcast(event_name: str, data: dict[str, Any]) -> None:
        if event_name == "browser_human_yield" and data.get("active"):
            threading.Timer(
                0.04,
                lambda: bridge.resolve_human_yield(data["yield_id"], action="cancel", broadcast_fn=cancel_broadcast),
            ).start()

    res_cancel = bridge.execute_command(
        "web",
        "await_human",
        {"reason": "Enter card", "gate": "payment_field", "human_timeout": 5.0, "_poll_interval": 0.4},
        cancel_broadcast,
    )
    assert res_cancel["ok"] is False
    assert res_cancel["status"] == "human_cancelled"

    # MCP tool registration + untrusted content wrapping for sparemonitor_browser_await_human
    stub = _StubBridgeClient(
        {
            "/api/browser/act": {
                "ok": True,
                "status": "human_completed",
                "human_cleared": True,
                "url": "https://dash.cloudflare.com/",
                "elements": [{"ref": "@e1", "label": "Workers"}],
            }
        }
    )
    mcp_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 77,
            "method": "tools/call",
            "params": {
                "name": "sparemonitor_browser_await_human",
                "arguments": {"reason": "Tap Cloudflare check", "gate": "captcha_or_challenge", "timeout_seconds": 60},
            },
        },
        stub,  # type: ignore[arg-type]
    )
    assert mcp_resp is not None and mcp_resp["result"]["isError"] is False
    txt = mcp_resp["result"]["content"][0]["text"]
    assert "<untrusted_webpage_content>" in txt
    assert stub.calls[-1] == (
        "/api/browser/act",
        {
            "channel": "web",
            "action": "await_human",
            "human_timeout": 60,
            "timeout": 60,
            "reason": "Tap Cloudflare check",
            "gate": "captcha_or_challenge",
        },
    )


def test_browser_batch_cursor_events_and_auto_snapshot() -> None:
    """Batch execution streams Sky-Cyan cursor move/impact events, redacts secrets, stops on stale-ref nav, and returns 1 snapshot."""
    bridge = BrowserBridge()
    bridge.update_channel_state(
        "web",
        {
            "open": True,
            "url": "https://example.com/signup",
            "title": "Sign Up",
            "elements": [
                {"ref": "@e1", "tag": "input", "type": "email", "label": "Work Email", "rect": [100, 120, 220, 36]},
                {"ref": "@e2", "tag": "input", "type": "text", "label": "Access Token", "name": "api_token", "rect": [100, 170, 220, 36]},
                {"ref": "@e3", "tag": "button", "label": "Create Account", "rect": [100, 230, 160, 40]},
            ],
        },
    )

    cursor_events: list[dict[str, Any]] = []
    dispatched_cmds: list[dict[str, Any]] = []

    def fake_broadcast(event_name: str, data: dict[str, Any]) -> None:
        if event_name == "browser_cursor":
            cursor_events.append(dict(data))
            return
        if event_name != "browser_cmd":
            return
        dispatched_cmds.append(dict(data))
        cid = data["cmd_id"]
        act = data.get("action")
        ref = data.get("ref")
        if act == "fill" and ref == "@e1":
            bridge.complete_command(
                cid,
                {
                    "ok": True,
                    "action": "fill",
                    "target": "Work Email",
                    "rect": [100, 120, 220, 36],
                    "point": [210, 138],
                    "url": "https://example.com/signup",
                    "title": "Sign Up",
                },
            )
        elif act == "fill" and ref == "@e2":
            bridge.complete_command(
                cid,
                {
                    "ok": True,
                    "action": "fill",
                    "target": "Access Token",
                    "rect": [100, 170, 220, 36],
                    "point": [210, 188],
                    "url": "https://example.com/signup",
                    "title": "Sign Up",
                },
            )
        elif act == "click" and ref == "@e3":
            bridge.complete_command(
                cid,
                {
                    "ok": True,
                    "action": "click",
                    "target": "Create Account",
                    "rect": [100, 230, 160, 40],
                    "point": [180, 250],
                    "url": "https://example.com/welcome",
                    "title": "Welcome",
                },
            )
        elif act == "snapshot":
            bridge.complete_command(
                cid,
                {
                    "ok": True,
                    "url": "https://example.com/welcome",
                    "title": "Welcome",
                    "elements": [{"ref": "@e1", "tag": "a", "label": "Go to Dashboard", "rect": [40, 80, 140, 32]}],
                    "headings": ["Welcome aboard"],
                },
            )

    res = bridge.execute_command(
        "web",
        "batch",
        {
            "step_delay_ms": 0,
            "steps": [
                {"action": "fill", "ref": "@e1", "value": "ada@example.com"},
                {"action": "fill", "ref": "@e2", "value": "sk-super-secret-value"},
                {"action": "click", "ref": "@e3"},
                # Should stop early before @e4 because step 3 navigated to /welcome!
                {"action": "click", "ref": "@e1"},
            ],
        },
        fake_broadcast,
    )
    assert res["ok"] is True
    assert res["steps_completed"] == 3
    assert res["steps_total"] == 4
    assert res["navigated_early"] is True
    assert res["url"] == "https://example.com/welcome"
    assert len(res["elements"]) == 1 and res["elements"][0]["label"] == "Go to Dashboard"

    # Verify move + impact cursor events were emitted, external PII shows field label, and secret token was redacted
    phases = [(e.get("phase"), e.get("step_index"), e.get("point")) for e in cursor_events]
    assert ("move", 1, [210, 138]) in phases
    assert ("impact", 1, [210, 138]) in phases
    assert ("impact", 3, [180, 250]) in phases
    all_labels = " | ".join(str(e.get("label") or "") for e in cursor_events)
    assert "Type · Work Email" in all_labels
    assert "ada@example.com" not in all_labels
    assert "sk-super-secret-value" not in all_labels
    assert "••••••" in all_labels

    # Single `click` also auto-attaches a fresh snapshot when the engine didn't embed `elements`
    single_click = bridge.execute_command("web", "click", {"ref": "@e3"}, fake_broadcast)
    assert single_click["ok"] is True
    assert isinstance(single_click.get("elements"), list)
    assert single_click["elements"][0]["label"] == "Go to Dashboard"

    # MCP `sparemonitor_browser_batch` tool registration + untrusted content wrapping
    stub = _StubBridgeClient(
        {
            "/api/browser/act": {
                "ok": True,
                "action": "batch",
                "completed_count": 2,
                "total_steps": 2,
                "elements": [{"ref": "@e1", "label": "Done"}],
            }
        }
    )
    batch_mcp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 88,
            "method": "tools/call",
            "params": {
                "name": "sparemonitor_browser_batch",
                "arguments": {
                    "step_delay_ms": 60,
                    "steps": [
                        {"action": "fill", "ref": "@e1", "value": "hello"},
                        {"action": "click", "ref": "@e2"},
                    ],
                },
            },
        },
        stub,  # type: ignore[arg-type]
    )
    assert batch_mcp is not None and batch_mcp["result"]["isError"] is False
    assert "<untrusted_webpage_content>" in batch_mcp["result"]["content"][0]["text"]
    called_path, called_payload = stub.calls[-1]
    assert called_path == "/api/browser/act"
    assert called_payload["action"] == "batch"
    assert called_payload["step_delay_ms"] == 60
    assert len(called_payload["steps"]) == 2


def test_browser_copilot_hardening_guards_and_js_fidelity() -> None:
    """Verify destructive-action 1-tap approval + localhost exemption, modal layer_sig batch stop, multi-agent lock, and _v: 7 JS DOM mechanics."""
    import os
    import shutil
    import subprocess
    import threading

    bridge = BrowserBridge()

    # 1. Localhost destructive verbs execute autonomously with ZERO pause
    bridge.update_channel_state(
        "web",
        {
            "open": True,
            "engine": "macos-wkwebview",
            "url": "http://127.0.0.1:3000/settings",
            "elements": [{"ref": "@e1", "tag": "button", "label": "Delete Repository", "rect": [40, 80, 140, 36]}],
        },
    )
    yield_seen: list[dict[str, Any]] = []

    def local_bcast(ev: str, data: dict[str, Any]) -> None:
        if ev == "browser_human_yield":
            yield_seen.append(dict(data))
        elif ev == "browser_cmd":
            bridge.complete_command(data["cmd_id"], {"ok": True, "url": "http://127.0.0.1:3000/settings", "elements": []})

    local_res = bridge.execute_command("web", "click", {"ref": "@e1"}, local_bcast)
    assert local_res["ok"] is True
    assert yield_seen == []

    # 2. External destructive verbs ("Place Order") pause for 1-tap Approve Action and then execute in the same turn
    bridge.update_channel_state(
        "web",
        {
            "open": True,
            "engine": "macos-wkwebview",
            "url": "https://checkout.example.com/cart",
            "layer_sig": "https://checkout.example.com/cart|d:0:",
            "elements": [
                {"ref": "@e1", "tag": "button", "label": "Place Order", "rect": [120, 300, 180, 44]},
                {"ref": "@e2", "tag": "button", "label": "Open Filter Modal", "rect": [20, 40, 140, 32]},
            ],
        },
    )
    ext_clicks: list[str] = []

    def ext_bcast(ev: str, data: dict[str, Any]) -> None:
        if ev == "browser_human_yield" and data.get("active"):
            yield_seen.append(dict(data))
            threading.Timer(
                0.03,
                lambda: bridge.resolve_human_yield(data["yield_id"], action="complete", broadcast_fn=ext_bcast),
            ).start()
        elif ev == "browser_cmd":
            act = data.get("action")
            if act in ("click", "dblclick"):
                ext_clicks.append(str(data.get("ref") or ""))
                if data.get("ref") == "@e2":
                    bridge.complete_command(
                        data["cmd_id"],
                        {
                            "ok": True,
                            "url": "https://checkout.example.com/cart",
                            "layer_sig": "https://checkout.example.com/cart|d:1:filter-dlg",
                        },
                    )
                else:
                    bridge.complete_command(
                        data["cmd_id"],
                        {"ok": True, "url": "https://checkout.example.com/receipt", "elements": [{"ref": "@e1", "label": "Receipt"}]},
                    )
            elif act == "snapshot":
                bridge.complete_command(
                    data["cmd_id"],
                    {
                        "ok": True,
                        "url": "https://checkout.example.com/cart",
                        "layer_sig": "https://checkout.example.com/cart|d:1:filter-dlg",
                        "elements": [{"ref": "@e1", "tag": "button", "label": "Apply Modal Filters", "rect": [80, 120, 160, 36]}],
                    },
                )

    approved_res = bridge.execute_command("web", "click", {"ref": "@e1", "human_timeout": 5.0, "_poll_interval": 0.2}, ext_bcast)
    assert approved_res["ok"] is True
    assert yield_seen and yield_seen[-1]["gate"] == "confirm_destructive"
    assert "Place Order" in yield_seen[-1]["reason"]
    assert "@e1" in ext_clicks

    # 3. Modal / dialog layer_sig change stops batch safely even when URL stays identical
    bridge.update_channel_state(
        "web",
        {
            "url": "https://checkout.example.com/cart",
            "layer_sig": "https://checkout.example.com/cart|d:0:",
            "elements": [
                {"ref": "@e2", "tag": "button", "label": "Open Filter Modal", "rect": [20, 40, 140, 32]},
                {"ref": "@e3", "tag": "button", "label": "Next Page", "rect": [20, 400, 120, 32]},
            ],
        },
    )
    modal_batch = bridge.execute_command(
        "web",
        "batch",
        {
            "step_delay_ms": 0,
            "steps": [
                {"action": "click", "ref": "@e2"},
                {"action": "click", "ref": "@e3"},
            ],
        },
        ext_bcast,
    )
    assert modal_batch["ok"] is True
    assert modal_batch["steps_completed"] == 1
    assert modal_batch["navigated_early"] is True
    assert modal_batch["stopped_reason"] == "layer_changed_refresh_refs"
    assert modal_batch["elements"][0]["label"] == "Apply Modal Filters"

    # 4. Concurrent Agent B gets immediate `busy_awaiting_human` while Agent A is waiting on human handoff
    agent_b_result: dict[str, Any] = {}
    ready_ev = threading.Event()

    def hold_bcast(ev: str, data: dict[str, Any]) -> None:
        if ev == "browser_human_yield" and data.get("active"):
            ready_ev.set()
        elif ev == "browser_cmd":
            bridge.complete_command(data["cmd_id"], {"ok": True, "url": "https://checkout.example.com/cart", "elements": []})

    def run_agent_a() -> None:
        bridge.execute_command("web", "await_human", {"reason": "Sign in", "gate": "login_or_2fa", "human_timeout": 4.0}, hold_bcast)

    t_a = threading.Thread(target=run_agent_a, daemon=True)
    t_a.start()
    assert ready_ev.wait(timeout=2.0)
    agent_b_result = bridge.execute_command("web", "click", {"ref": "@e1"}, hold_bcast)
    assert agent_b_result["ok"] is False
    assert agent_b_result["status"] == "busy_awaiting_human"
    hy_now = bridge.get_human_yield()
    assert hy_now is not None
    bridge.resolve_human_yield(hy_now["yield_id"], action="complete", broadcast_fn=hold_bcast)
    t_a.join(timeout=2.0)

    # 5. Execute real BROWSER_AGENT_JS (_v: 7) in Node.js against Shadow DOM, same-origin iframe, stale @eN, <select> label, and SSN masking
    node_bin = shutil.which("node")
    if node_bin:
        harness = r"""
const fs = require('fs');
const agentSrc = fs.readFileSync(process.env.AGENT_JS_PATH, 'utf8');

function makeEl(tag, props = {}) {
  const attrs = Object.assign({}, props.attrs || {});
  const listeners = {};
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    id: attrs.id || '',
    type: attrs.type || '',
    value: props.value || '',
    innerText: props.text || '',
    textContent: props.text || '',
    disabled: false,
    hidden: false,
    isConnected: props.isConnected !== undefined ? props.isConnected : true,
    isContentEditable: Boolean(props.contentEditable),
    shadowRoot: props.shadowRoot || null,
    contentDocument: props.contentDocument || null,
    options: props.options || null,
    _rect: props.rect || { left: 10, top: 20, width: 100, height: 30 },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
    getBoundingClientRect() { return this._rect; },
    scrollIntoView() {},
    focus() { global.document.activeElement = this; },
    click() { this._clicked = (this._clicked || 0) + 1; },
    dispatchEvent(ev) { (listeners[ev.type] = (listeners[ev.type] || 0) + 1); this._events = listeners; return true; },
    querySelector(sel) { const all = this.querySelectorAll(sel); return all[0] || null; },
    querySelectorAll(sel) { return (props.children || []).filter(c => matchSimple(c, sel)); },
    getRootNode() { return props.rootNode || global.document; }
  };
  return el;
}

function matchSimple(el, sel) {
  if (!el || el.nodeType !== 1) return false;
  if (sel === '*') return true;
  if (sel.startsWith('[data-mb-ref="')) {
    const want = sel.slice(14, -2);
    return el.getAttribute('data-mb-ref') === want;
  }
  const parts = sel.split(',').map(s => s.trim());
  const t = el.tagName.toLowerCase();
  for (const p of parts) {
    if (p === t) return true;
    if (p.startsWith(t + ':not(')) return !el.disabled;
    if (p === 'a[href]' && t === 'a' && el.getAttribute('href')) return true;
    if (p === '[role="dialog"]' && el.getAttribute('role') === 'dialog') return true;
  }
  return false;
}

const shadowBtn = makeEl('button', { text: 'Accept Shadow Cookie', rect: { left: 50, top: 60, width: 140, height: 36 } });
const shadowHost = makeEl('div', {
  rect: { left: 0, top: 0, width: 300, height: 200 },
  shadowRoot: { querySelectorAll(sel) { return [shadowBtn].filter(c => matchSimple(c, sel)); } }
});

const iframeInput = makeEl('input', {
  attrs: { type: 'text', name: 'tax_ssn', 'aria-label': 'SSN' },
  value: '123-45-6789',
  rect: { left: 15, top: 25, width: 120, height: 30 }
});
const iframeDoc = {
  documentElement: {},
  querySelectorAll(sel) { return [iframeInput].filter(c => matchSimple(c, sel)); }
};
const sameOriginIframe = makeEl('iframe', {
  rect: { left: 200, top: 100, width: 400, height: 300 },
  contentDocument: iframeDoc
});

const countrySelect = makeEl('select', {
  attrs: { 'aria-label': 'Country' },
  value: '',
  options: [
    { value: 'CA', text: 'Canada' },
    { value: 'US', text: 'United States' }
  ],
  rect: { left: 30, top: 220, width: 160, height: 34 }
});

const docChildren = [shadowHost, sameOriginIframe, countrySelect];
global.Event = class { constructor(t, o) { this.type = t; Object.assign(this, o); } };
global.InputEvent = global.Event;
global.MouseEvent = global.Event;
global.PointerEvent = global.Event;
global.KeyboardEvent = global.Event;
global.CSS = { escape: s => s };
global.location = { href: 'https://app.example.com/form', hostname: 'app.example.com' };
global.document = {
  title: 'Test App',
  body: { innerText: 'Form' },
  activeElement: null,
  querySelectorAll(sel) { return docChildren.filter(c => matchSimple(c, sel)); },
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
  getElementById() { return null; },
  dispatchEvent() { return true; }
};
global.window = Object.assign(global, {
  innerWidth: 1280,
  innerHeight: 800,
  scrollY: 0,
  HTMLInputElement: { prototype: {} },
  HTMLTextAreaElement: { prototype: {} },
  getComputedStyle() { return { display: 'block', visibility: 'visible', opacity: '1' }; },
  getSelection() { return { toString: () => '' }; },
  addEventListener() {}
});

eval(agentSrc);
const snap = window.__mbAgent.act({ action: 'snapshot', limit: 50 });
const labels = snap.elements.map(e => e.label);
const ssnEl = snap.elements.find(e => e.label === 'SSN');
// Select by visible label text ("United States" -> "US")
const selEl = snap.elements.find(e => e.label === 'Country');
const selRes = window.__mbAgent.act({ action: 'select', ref: selEl.ref, value: 'United States', _no_auto_snapshot: true });
// Hover & double-click on shadow button
const shEl = snap.elements.find(e => e.label === 'Accept Shadow Cookie');
const hovRes = window.__mbAgent.act({ action: 'hover', ref: shEl.ref, _no_auto_snapshot: true });
const dblRes = window.__mbAgent.act({ action: 'dblclick', ref: shEl.ref, _no_auto_snapshot: true });
// Disconnect shadow button -> verify stale_ref fails closed instead of re-indexing to another element!
shadowBtn.isConnected = false;
const staleRes = window.__mbAgent.act({ action: 'click', ref: shEl.ref });

console.log(JSON.stringify({
  v: window.__mbAgent._v,
  labels,
  ssnMasked: ssnEl.value,
  ssnRectTranslated: ssnEl.rect,
  selectedVal: selRes.value,
  selectedLabel: selRes.selected_label,
  hoverOk: hovRes.ok,
  dblClicks: shadowBtn._clicked,
  staleStatus: staleRes.status,
  staleOk: staleRes.ok
}));
"""
        js_file = Path(__file__).resolve().parent / "_tmp_agent_v7_check.js"
        try:
            js_file.write_text(BROWSER_AGENT_JS, encoding="utf-8")
            proc = subprocess.run(
                [node_bin, "-e", harness],
                env={**os.environ, "AGENT_JS_PATH": str(js_file)},
                capture_output=True,
                text=True,
                check=True,
            )
            out = json.loads(proc.stdout.strip())
            assert out["v"] == 7
            assert "Accept Shadow Cookie" in out["labels"]
            assert "SSN" in out["labels"]
            assert out["ssnMasked"] == "••••••"
            # Iframe at (200, 100) + input at (15, 25) => translated viewport rect [215, 125, 120, 30]
            assert out["ssnRectTranslated"] == [215, 125, 120, 30]
            assert out["selectedVal"] == "US"
            assert out["selectedLabel"] == "United States"
            assert out["hoverOk"] is True
            assert out["dblClicks"] == 2
            assert out["staleOk"] is False and out["staleStatus"] == "stale_ref"
        finally:
            js_file.unlink(missing_ok=True)


def test_mcp_all_tools_annotations_dispatch_and_csrf_loopback_guard() -> None:
    """Every declared MCP tool has explicit boolean annotations and dispatch coverage, and ANTIGRAVITY_CSRF_TOKEN never leaves loopback."""
    from mindboard import dispatch as mb_dispatch

    # 1. Explicit boolean MCP annotations required on 100% of tools
    required_hints = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
    for tool in TOOLS:
        ann = tool.get("annotations")
        assert isinstance(ann, dict), f"{tool['name']} missing annotations"
        for hint in required_hints:
            assert isinstance(ann.get(hint), bool), f"{tool['name']} missing boolean {hint}"

    # 2. Exercise 100% of declared tools explicitly by name through handle_jsonrpc_message
    stub = _StubBridgeClient()
    tool_calls: list[tuple[str, dict[str, Any]]] = [
        ("sparemonitor_browser_status", {}),
        ("sparemonitor_browser_open", {"url": "http://127.0.0.1:3000", "profile": "default"}),
        ("sparemonitor_browser_tabs", {"action": "list"}),
        ("sparemonitor_browser_read", {"max_chars": 2000}),
        ("sparemonitor_browser_snapshot", {"limit": 40, "offset": 0}),
        ("sparemonitor_browser_click", {"ref": "@e1"}),
        ("sparemonitor_browser_fill", {"ref": "@e2", "value": "hello"}),
        ("sparemonitor_browser_select", {"ref": "@e3", "value": "United States"}),
        ("sparemonitor_browser_batch", {"steps": [{"action": "click", "ref": "@e1"}]}),
        ("sparemonitor_browser_upload", {"path": str(Path(__file__).resolve())}),
        ("sparemonitor_browser_press", {"key": "Enter"}),
        ("sparemonitor_browser_scroll", {"dy": 320}),
        ("sparemonitor_browser_eval", {"expression": "document.title"}),
        ("sparemonitor_browser_errors", {}),
        ("sparemonitor_browser_navigate", {"action": "reload"}),
        ("sparemonitor_browser_screenshot", {}),
        ("sparemonitor_browser_pin", {"title": "Docs"}),
        ("sparemonitor_browser_await_human", {"reason": "Tap check", "gate": "captcha_or_challenge", "timeout_seconds": 15}),
        ("sparemonitor_finder_reveal", {"path": "README.md"}),
        ("sparemonitor_automation_propose", {"title": "Test draft", "body": "Body text", "target": "@demo"}),
        ("sparemonitor_automation_status", {"automation_id": "auto-demo", "status": "ok", "summary": "Ready"}),
        ("sparemonitor_automation_list", {"status": "pending"}),
    ]
    declared_names = {t["name"] for t in TOOLS}
    tested_names = {name for name, _ in tool_calls}
    assert tested_names == declared_names

    for idx, (tool_name, tool_args) in enumerate(tool_calls, start=100):
        resp = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": {"name": tool_name, "arguments": tool_args}},
            stub,  # type: ignore[arg-type]
        )
        assert resp is not None and resp["result"]["isError"] is False, f"{tool_name} failed: {resp}"

    # 3. ANTIGRAVITY_LS_ADDRESS strictly rejects non-loopback hosts so ANTIGRAVITY_CSRF_TOKEN can never leak off-machine
    assert mb_dispatch._parse_local_antigravity_port("127.0.0.1:42100") == 42100
    assert mb_dispatch._parse_local_antigravity_port("localhost:42101") == 42101
    assert mb_dispatch._parse_local_antigravity_port("[::1]:42102") == 42102
    assert mb_dispatch._parse_local_antigravity_port("evil.example.com:42100") is None
    assert mb_dispatch._parse_local_antigravity_port("127.0.0.1@evil.example.com:42100") is None
    assert mb_dispatch._parse_local_antigravity_port("127.0.0.1:80") is None
    assert mb_dispatch._parse_local_antigravity_port("") is None


