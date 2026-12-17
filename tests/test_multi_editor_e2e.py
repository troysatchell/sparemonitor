"""End-to-end verification tests for multi-editor support and swappable main-browser pane pop-out."""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from unittest.mock import patch

from mindboard.agent_connect import connect_all_agents, get_agent_connect_status
from mindboard.browser_bridge import (
    compute_pane_quartz_bounds,
    list_external_browsers,
    list_local_chrome_profiles,
    popout_in_external_browser,
    resolve_external_browser,
)
from mindboard.context import discover_recent_chats
from mindboard.dispatch import dispatch_chat_reply
from mindboard.server import make_server


def test_real_mcp_subprocess_stdio_newline_and_lsp_framing(tmp_path: Path) -> None:
    """Spawn a real `python3 -m mindboard mcp` subprocess and drive full JSON-RPC over stdio pipes."""
    boards_dir = tmp_path / "boards"
    boards_dir.mkdir(parents=True, exist_ok=True)
    repo_root = Path(__file__).resolve().parent.parent
    srv, store, _hub, stop_ev = make_server(
        "127.0.0.1",
        0,
        boards_dir=boards_dir,
        web_dir=repo_root / "web",
        enable_live_context=False,
        bug_endpoint="",
    )
    demo_ws = tmp_path / "demo-ws"
    (demo_ws / "site").mkdir(parents=True)
    (demo_ws / "site" / "index.html").write_text("<html><title>MCP E2E</title><body>Hi</body></html>", encoding="utf-8")
    store.create_board("MCP E2E", workspace_root=str(demo_ws), auto_populate_docs=False)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(repo_root)
        env["SPAREMONITOR_TOKEN"] = srv.auth_token
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "mindboard", "mcp", "--port", str(port)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(demo_ws),
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None
        try:
            # 1. Newline-delimited JSON-RPC (used by Claude Code, Cursor, Codex, Windsurf)
            init_req = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "cursor-e2e", "version": "1.0"}},
            }) + "\n"
            proc.stdin.write(init_req.encode("utf-8"))
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode("utf-8"))
            proc.stdin.flush()

            init_line = proc.stdout.readline().decode("utf-8")
            init_resp = json.loads(init_line)
            assert init_resp["id"] == 1
            assert init_resp["result"]["serverInfo"]["name"] == "sparemonitor"

            # 2. LSP Content-Length framed JSON-RPC (used by VS Code / strict LSP MCP hosts)
            list_body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode("utf-8")
            proc.stdin.write(f"Content-Length: {len(list_body)}\r\n\r\n".encode("ascii") + list_body)
            proc.stdin.flush()

            hdr = proc.stdout.readline().decode("ascii")
            assert hdr.lower().startswith("content-length:")
            clen = int(hdr.split(":", 1)[1].strip())
            blank = proc.stdout.readline()
            assert blank in (b"\r\n", b"\n")
            payload = json.loads(proc.stdout.read(clen).decode("utf-8"))
            assert payload["id"] == 2
            tool_names = {tool["name"] for tool in payload["result"]["tools"]}
            assert "sparemonitor_browser_open" in tool_names
            assert "sparemonitor_browser_snapshot" in tool_names

            # 3. Real tools/call hitting the live HTTP server bridge
            call_req = json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "sparemonitor_browser_status", "arguments": {}},
            }) + "\n"
            proc.stdin.write(call_req.encode("utf-8"))
            proc.stdin.flush()
            call_resp = json.loads(proc.stdout.readline().decode("utf-8"))
            assert call_resp["id"] == 3
            assert call_resp["result"]["isError"] is False
            status_json = json.loads(call_resp["result"]["content"][0]["text"])
            assert status_json["ok"] is True
            assert status_json["state"]["mode"] == "copilot"
        finally:
            proc.stdin.close()
            proc.wait(timeout=4.0)
    finally:
        stop_ev.set()
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3.0)


def test_vscode_servers_key_and_six_editor_connect(tmp_path: Path) -> None:
    """Verify VS Code uses top-level `servers` key while Claude/Cursor/Antigravity/Windsurf use `mcpServers`."""
    for rel in (
        ".claude",
        ".cursor",
        ".codex",
        ".gemini/antigravity",
        ".config/devin",
        ".codeium/windsurf",
        "Library/Application Support/Code/User",
    ):
        (tmp_path / rel).mkdir(parents=True, exist_ok=True)

    res = connect_all_agents(home=tmp_path, extra_bin_dirs=[])
    assert res["ok"] is True

    vscode_mcp = json.loads((tmp_path / "Library/Application Support/Code/User/mcp.json").read_text(encoding="utf-8"))
    assert "servers" in vscode_mcp and "mcpServers" not in vscode_mcp
    assert vscode_mcp["servers"]["sparemonitor"]["type"] == "stdio"
    assert vscode_mcp["servers"]["sparemonitor"]["args"] == ["mcp"]

    devin_mcp = json.loads((tmp_path / ".config/devin/mcp_config.json").read_text(encoding="utf-8"))
    assert "sparemonitor" in devin_mcp["mcpServers"]
    devin_rules = (tmp_path / ".config/devin/AGENTS.md").read_text(encoding="utf-8")
    assert "sparemonitor_browser_open" in devin_rules

    windsurf_mcp = json.loads((tmp_path / ".codeium/windsurf/mcp_config.json").read_text(encoding="utf-8"))
    assert "sparemonitor" in windsurf_mcp["mcpServers"]

    cursor_rule = (tmp_path / ".cursor/rules/sparemonitor-browser.mdc").read_text(encoding="utf-8")
    assert "alwaysApply: true" in cursor_rule and "sparemonitor_browser_open" in cursor_rule

    st = get_agent_connect_status(home=tmp_path)
    assert all(st["mcp"].values())
    assert all(st["rules"].values())


def test_codex_and_cursor_live_transcript_discovery_and_codex_resume(tmp_path: Path) -> None:
    """Verify Codex rollout JSONLs and Cursor agent-transcript JSONLs parse cleanly into ChatSessions."""
    repo_dir = tmp_path / "my-hyphen-repo"
    repo_dir.mkdir(parents=True)

    # 1. Seed a realistic Codex session with synthetic system user blocks + real event_msg turns + apply_patch
    codex_dir = tmp_path / "codex_sessions" / "2026" / "12" / "17"
    codex_dir.mkdir(parents=True)
    codex_sid = "01a00ae3-d9a6-7471-9d9a-2c14f34ee107"
    codex_file = codex_dir / f"rollout-2026-12-17T10-00-00-{codex_sid}.jsonl"
    codex_lines = [
        {
            "timestamp": "2026-12-17T15:00:00Z",
            "type": "session_meta",
            "payload": {"session_id": codex_sid, "cwd": str(repo_dir)},
        },
        {
            "timestamp": "2026-12-17T15:00:01Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "<recommended_plugins>\nIgnore synthetic block\n</recommended_plugins>"}],
            },
        },
        {
            "timestamp": "2026-12-17T15:00:02Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "Audit auth middleware in ROADMAP.md"},
        },
        {
            "timestamp": "2026-12-17T15:00:05Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "apply_patch",
                "arguments": "*** Begin Patch\n*** Update File: ROADMAP.md\n@@\n+Shipped auth check\n*** End Patch",
            },
        },
        {
            "timestamp": "2026-12-17T15:00:08Z",
            "type": "event_msg",
            "payload": {"type": "task_complete", "last_agent_message": "Updated `ROADMAP.md` with the verified auth check."},
        },
    ]
    codex_file.write_text("\n".join(json.dumps(x) for x in codex_lines) + "\n", encoding="utf-8")

    # 2. Seed a realistic Cursor agent-transcript JSONL with project slug matching `repo_dir`
    slug = str(repo_dir).strip("/").replace("/", "-")
    cursor_sid = "a10ba973-f62c-4cfa-91f2-8d6ccd56030a"
    cursor_dir = tmp_path / "cursor_projects" / slug / "agent-transcripts" / cursor_sid
    cursor_dir.mkdir(parents=True)
    cursor_file = cursor_dir / f"{cursor_sid}.jsonl"
    cursor_lines = [
        {
            "role": "user",
            "message": {
                "content": [
                    {
                        "type": "text",
                        "text": "[Image]\n<image_files>\n1. /tmp/mock.png\n</image_files>\nRefactor the onboarding header spacing",
                    }
                ]
            },
        },
        {
            "role": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "Refactored onboarding header spacing to an 8pt grid."},
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": str(repo_dir / "header.tsx")}},
                ]
            },
        },
        {
            "role": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "Completed the 8pt spacing cleanup in `header.tsx`."},
                ]
            },
        },
    ]
    cursor_file.write_text("\n".join(json.dumps(x) for x in cursor_lines) + "\n", encoding="utf-8")

    chats = discover_recent_chats(
        codex_sessions_dir=tmp_path / "codex_sessions",
        cursor_projects_dir=tmp_path / "cursor_projects",
        limit=10,
    )
    by_source = {c.source: c for c in chats}
    assert set(by_source.keys()) == {"codex", "cursor"}

    cx = by_source["codex"]
    assert cx.session_id == codex_sid
    assert cx.repo_root == str(repo_dir)
    assert cx.user_messages == ["Audit auth middleware in ROADMAP.md"]
    assert "Updated `ROADMAP.md`" in cx.exchanges[-1].raw_reply
    assert any(fp.endswith("ROADMAP.md") for fp in cx.edited_files)

    cu = by_source["cursor"]
    assert cu.session_id == cursor_sid
    assert cu.repo_root == str(repo_dir)
    assert cu.user_messages == ["Refactor the onboarding header spacing"]
    assert "Completed the 8pt spacing cleanup" in cu.exchanges[-1].raw_reply

    # 3. Verify Codex headless reply dispatch invokes `codex exec resume <session_id> <message>`
    spawned: list[list[str]] = []

    class _DoneProc:
        returncode = 0
        stdout = "Codex completed follow-up."
        stderr = ""

    def _fake_run(cmd, **kwargs):
        spawned.append(list(cmd))
        return _DoneProc()

    done_ev = threading.Event()
    with patch("shutil.which", return_value="/opt/homebrew/bin/codex"), patch("subprocess.run", side_effect=_fake_run):
        out = dispatch_chat_reply(
            agent="codex",
            message="Now add unit tests",
            session_id=codex_sid,
            repo_root=str(repo_dir),
            chat_title="Audit auth middleware",
            on_complete=lambda _job: done_ev.set(),
        )
        assert out["ok"] is True
        assert out["mode"] == "codex_resume"
        assert done_ev.wait(timeout=2.0)

    assert spawned == [["/opt/homebrew/bin/codex", "exec", "resume", codex_sid, "Now add unit tests"]]


def test_swappable_main_browser_detection_and_pane_matched_popout(tmp_path: Path) -> None:
    """Verify LaunchServices default browser detection (e.g. Vivaldi), manual swap, Vivaldi cookie discovery, and negative-Y upper-monitor pane bounds."""
    fake_home = tmp_path / "home"
    fake_apps = tmp_path / "Apps"
    fake_apps.mkdir(parents=True)
    for app_name in ("Vivaldi.app", "Google Chrome.app", "Safari.app"):
        (fake_apps / app_name).mkdir()

    # Seed LaunchServices plist marking Vivaldi as the user's system default HTTPS browser
    ls_dir = fake_home / "Library/Preferences/com.apple.LaunchServices"
    ls_dir.mkdir(parents=True)
    with (ls_dir / "com.apple.launchservices.secure.plist").open("wb") as fh:
        plistlib.dump(
            {"LSHandlers": [{"LSHandlerURLScheme": "https", "LSHandlerRoleAll": "com.vivaldi.vivaldi"}]},
            fh,
        )

    # Seed both Chrome and Vivaldi cookie DBs — Vivaldi (system default) must rank #1!
    for rel in ("Library/Application Support/Google/Chrome/Default", "Library/Application Support/Vivaldi/Default"):
        p = fake_home / rel
        p.mkdir(parents=True)
        (p / "Cookies").write_bytes(b"SQLite format 3\x00")

    profiles = list_local_chrome_profiles(home=fake_home)
    assert len(profiles) == 2
    assert profiles[0]["browser_id"] == "vivaldi"
    assert profiles[0]["is_default_browser"] is True

    cat = list_external_browsers(home=fake_home, app_dirs=[fake_apps])
    assert cat["default_browser_id"] == "vivaldi"
    assert cat["default_browser"]["short_label"] == "Vivaldi"

    # 'auto' resolves to Vivaldi; explicit 'safari' swaps cleanly to Safari
    auto_res = resolve_external_browser("auto", home=fake_home, app_dirs=[fake_apps])
    assert auto_res["effective"]["id"] == "vivaldi"
    swapped_res = resolve_external_browser("safari", home=fake_home, app_dirs=[fake_apps])
    assert swapped_res["effective"]["id"] == "safari"
    assert swapped_res["effective"]["short_label"] == "Safari"

    # Upper external 2560x1440 monitor at Quartz (X=-467, Y=-1440) above primary laptop screen:
    # Browser pane on right side (left=1476, top=16, width=1068, height=1408) -> exact Quartz bounds!
    bounds = compute_pane_quartz_bounds(
        {"left": 1476, "top": 16, "width": 1068, "height": 1408, "detached": False},
        window_metrics={"innerWidth": 2560, "innerHeight": 1440, "outerWidth": 2560, "outerHeight": 1440},
        host_window_bounds={"x": -467.0, "y": -1440.0, "width": 2560.0, "height": 1440.0},
    )
    assert bounds == {
        "left": 1009,
        "top": -1424,
        "right": 2077,
        "bottom": -16,
        "width": 1068,
        "height": 1408,
    }

    pop = popout_in_external_browser(
        "https://checkout.stripe.com/pay/demo",
        browser_id="auto",
        pane_rect={"left": 1476, "top": 16, "width": 1068, "height": 1408},
        window_metrics={"innerWidth": 2560, "innerHeight": 1440, "outerWidth": 2560, "outerHeight": 1440},
        host_window_bounds={"x": -467.0, "y": -1440.0, "width": 2560.0, "height": 1440.0},
        home=fake_home,
        app_dirs=[fake_apps],
        dry_run=True,
    )
    assert pop["ok"] is True
    assert pop["browser"]["short_label"] == "Vivaldi"
    assert pop["bounds"] == bounds

    # Security gate: non-http(s) schemes like javascript: or file:// are rejected
    bad = popout_in_external_browser("javascript:alert(1)", dry_run=True)
    assert bad["ok"] is False
