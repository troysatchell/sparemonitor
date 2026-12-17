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
    assert "window.__mbAgent._v === 3" in BROWSER_AGENT_JS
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


