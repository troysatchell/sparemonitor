"""Comprehensive G1 security gate tests for SpareMonitor."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from mindboard import __version__
from mindboard.ai_config import (
    is_allowed_custom_endpoint_url,
    is_allowed_ollama_url,
    load_ai_config,
    set_ai_config_path,
    update_ai_config,
)
from mindboard.ai_engine import (
    _resolve_safe_custom_llm_env_key,
    _resolve_safe_custom_stt_env_key,
    test_ai_provider as probe_ai_provider,
)
from mindboard.browser_bridge import (
    BROWSER_AGENT_JS,
    BrowserBridge,
    PAYMENT_FIELD_PATTERNS,
    is_local_dev_url,
    normalize_browser_url,
)
from mindboard.prefs import BugReportStore, submit_bug_report_remote
from mindboard.server import make_server

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "web"


def _raw_http(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Low-level HTTP/1.1 client that sends exact Host/Origin/Sec-Fetch-Site headers."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        hdrs = dict(headers or {})
        if body is not None and "Content-Length" not in hdrs:
            hdrs["Content-Length"] = str(len(body))
        conn.putrequest(method, path, skip_host=("Host" in hdrs))
        for k, v in hdrs.items():
            conn.putheader(k, v)
        conn.endheaders()
        if body is not None:
            conn.send(body)
        resp = conn.getresponse()
        resp_body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, resp_body
    finally:
        conn.close()


class TestSecurityGatesHTTP(unittest.TestCase):
    """Live ephemeral-port HTTP security gates (DNS rebinding, CORS/CSRF, auth token, jails)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.boards_dir = self.root / "boards"
        self.boards_dir.mkdir(parents=True, exist_ok=True)

        # Create a safe registered workspace with both normal and sensitive files
        self.workspace = self.root / "demo-project"
        self.workspace.mkdir(parents=True, exist_ok=True)
        (self.workspace / "index.html").write_text(
            "<!doctype html><html><head><title>Demo</title></head><body><h1>Safe</h1></body></html>",
            encoding="utf-8",
        )
        (self.workspace / ".env").write_text("SECRET_TOKEN=supersecret\n", encoding="utf-8")
        (self.workspace / ".hidden.html").write_text("<html><body>secret</body></html>", encoding="utf-8")
        (self.workspace / "private.key").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
        (self.workspace / "app.sqlite").write_bytes(b"SQLite format 3\x00")
        (self.workspace / "logo.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
        (self.workspace / ".secretdir").mkdir(exist_ok=True)
        (self.workspace / ".secretdir" / "leak.png").write_bytes(b"\x89PNG\r\n\x1a\n")

        # Create a separate unregistered workspace outside allowed roots
        self.outside_dir = self.root / "outside-secret"
        self.outside_dir.mkdir(parents=True, exist_ok=True)
        (self.outside_dir / "leak.html").write_text("<html><body>outside</body></html>", encoding="utf-8")

        self.server, self.store, _hub, self.stop_event = make_server(
            "127.0.0.1",
            0,
            boards_dir=self.boards_dir,
            web_dir=WEB_DIR,
            enable_live_context=False,
            bug_endpoint="",
        )
        self.store.create_board(
            "Demo Project",
            workspace_root=str(self.workspace),
            auto_populate_docs=False,
        )
        self.port = self.server.server_address[1]
        self.token = self.server.auth_token
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3.0)
        self._tmp.cleanup()

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {
            "Host": f"127.0.0.1:{self.port}",
            "X-SpareMonitor-Token": self.token,
            "Content-Type": "application/json",
        }
        if extra:
            h.update(extra)
        return h

    def test_host_header_dns_rebinding_rejected(self) -> None:
        status_evil, _, _ = _raw_http(self.port, "GET", "/api/health", headers={"Host": "evil.com"})
        self.assertEqual(status_evil, 403)

        status_evil_port, _, _ = _raw_http(self.port, "GET", "/api/health", headers={"Host": "evil.com:8844"})
        self.assertEqual(status_evil_port, 403)

        status_ok, _, body_ok = _raw_http(
            self.port, "GET", "/api/health", headers={"Host": f"127.0.0.1:{self.port}"}
        )
        self.assertEqual(status_ok, 200)
        data = json.loads(body_ok.decode("utf-8"))
        self.assertEqual(data["service"], "sparemonitor")
        self.assertEqual(data["version"], __version__)

    def test_cross_origin_and_sec_fetch_site_rejected(self) -> None:
        # Cross-origin GET -> 403
        st_get, _, _ = _raw_http(
            self.port,
            "GET",
            "/api/health",
            headers={"Host": f"127.0.0.1:{self.port}", "Origin": "https://evil.com"},
        )
        self.assertEqual(st_get, 403)

        # Cross-origin POST -> 403 even with valid token
        st_post, _, _ = _raw_http(
            self.port,
            "POST",
            "/api/boards",
            headers=self._auth_headers({"Origin": "https://evil.com"}),
            body=json.dumps({"title": "Nope"}).encode("utf-8"),
        )
        self.assertEqual(st_post, 403)

        # Sec-Fetch-Site: cross-site -> 403
        st_sfs, _, _ = _raw_http(
            self.port,
            "GET",
            "/api/health",
            headers={"Host": f"127.0.0.1:{self.port}", "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(st_sfs, 403)

        # Sec-Fetch-Site: same-site (cross-port localhost attack) -> 403
        st_same_site, _, _ = _raw_http(
            self.port,
            "GET",
            "/api/boards",
            headers={"Host": f"127.0.0.1:{self.port}", "Sec-Fetch-Site": "same-site"},
        )
        self.assertEqual(st_same_site, 403)

        # Cross-port Referer -> 403
        st_ref, _, _ = _raw_http(
            self.port,
            "GET",
            "/api/boards",
            headers={"Host": f"127.0.0.1:{self.port}", "Referer": "http://127.0.0.1:5173/attack.html"},
        )
        self.assertEqual(st_ref, 403)

        # Sec-Fetch-Mode: no-cors on /api/* -> 403
        st_nocors, _, _ = _raw_http(
            self.port,
            "GET",
            "/api/boards",
            headers={"Host": f"127.0.0.1:{self.port}", "Sec-Fetch-Mode": "no-cors"},
        )
        self.assertEqual(st_nocors, 403)

    def test_api_doc_blocks_sensitive_files_and_dedicated_preview_origin_isolates_api(self) -> None:
        (self.workspace / "README.md").write_text("# Safe Readme\n", encoding="utf-8")

        st_safe, _, _ = _raw_http(
            self.port,
            "GET",
            f"/api/doc?path=README.md&root={self.workspace}",
            headers={"Host": f"127.0.0.1:{self.port}"},
        )
        self.assertEqual(st_safe, 200)

        for secret_rel in (".env", "private.key", "app.sqlite"):
            st_sec, _, _ = _raw_http(
                self.port,
                "GET",
                f"/api/doc?path={secret_rel}&root={self.workspace}",
                headers={"Host": f"127.0.0.1:{self.port}"},
            )
            self.assertEqual(st_sec, 403, f"/api/doc must block {secret_rel} with 403, got {st_sec}")

        # Legitimate agent/tooling Markdown docs inside allowlisted dot-dirs (.claude, .github, etc.) -> 200
        claude_agents = self.workspace / ".claude" / "agents"
        claude_agents.mkdir(parents=True, exist_ok=True)
        (claude_agents / "sparemonitor-copywriter.md").write_text("# Copywriter\n", encoding="utf-8")
        (self.workspace / ".claude" / "settings.local.json").write_text('{"secret":true}', encoding="utf-8")
        (self.workspace / ".claude" / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (self.workspace / ".claude" / ".hidden.md").write_text("# Hidden\n", encoding="utf-8")
        git_dir = self.workspace / ".git"
        git_dir.mkdir(exist_ok=True)
        (git_dir / "README.md").write_text("# Git internal\n", encoding="utf-8")
        (self.workspace / ".secretdir" / "notes.md").write_text("# Secret notes\n", encoding="utf-8")

        for allowed_rel in (".claude/agents/sparemonitor-copywriter.md",):
            st_ok, _, _ = _raw_http(
                self.port,
                "GET",
                f"/api/doc?path={allowed_rel}&root={self.workspace}",
                headers={"Host": f"127.0.0.1:{self.port}"},
            )
            self.assertEqual(st_ok, 200, f"/api/doc should allow {allowed_rel}, got {st_ok}")

        for blocked_rel in (
            ".claude/settings.local.json",
            ".claude/.env",
            ".claude/.hidden.md",
            ".git/README.md",
            ".secretdir/notes.md",
        ):
            st_blk, _, _ = _raw_http(
                self.port,
                "GET",
                f"/api/doc?path={blocked_rel}&root={self.workspace}",
                headers={"Host": f"127.0.0.1:{self.port}"},
            )
            self.assertEqual(st_blk, 403, f"/api/doc must block {blocked_rel} with 403, got {st_blk}")
            st_blk_simple, _, _ = _raw_http(
                self.port,
                "GET",
                f"/api/doc-simple?path={blocked_rel}&root={self.workspace}",
                headers={"Host": f"127.0.0.1:{self.port}"},
            )
            self.assertEqual(st_blk_simple, 403, f"/api/doc-simple must block {blocked_rel} with 403, got {st_blk_simple}")

        # Dedicated preview_port serves /preview-file/* while refusing / and /api/*
        prev_port = int(getattr(self.server, "preview_port", 0) or 0)
        self.assertGreater(prev_port, 0)
        self.assertNotEqual(prev_port, self.port)

        repo_name = self.workspace.name
        st_prev_ok, _, _ = _raw_http(
            prev_port,
            "GET",
            f"/preview-file/{repo_name}/index.html",
            headers={"Host": f"127.0.0.1:{prev_port}"},
        )
        self.assertEqual(st_prev_ok, 200)

        for forbidden_on_preview in ("/", "/api/health", "/api/boards"):
            st_forb, _, body_forb = _raw_http(
                prev_port,
                "GET",
                forbidden_on_preview,
                headers={"Host": f"127.0.0.1:{prev_port}"},
            )
            self.assertIn(st_forb, (403, 404), f"Preview port must block {forbidden_on_preview}, got {st_forb}")
            self.assertNotIn(self.token.encode("utf-8"), body_forb)

        # Direct HTML fetch on main server port enforces opaque-origin CSP sandbox,
        # while browser navigation (Sec-Fetch-Mode: navigate) redirects 302 to isolated preview_port
        st_main_pf, hdrs_main_pf, _ = _raw_http(
            self.port,
            "GET",
            f"/preview-file/{repo_name}/index.html",
            headers={"Host": f"127.0.0.1:{self.port}"},
        )
        self.assertEqual(st_main_pf, 200)
        self.assertIn("sandbox", hdrs_main_pf.get("content-security-policy", ""))

        st_nav_pf, hdrs_nav_pf, _ = _raw_http(
            self.port,
            "GET",
            f"/preview-file/{repo_name}/index.html",
            headers={"Host": f"127.0.0.1:{self.port}", "Sec-Fetch-Mode": "navigate"},
        )
        self.assertEqual(st_nav_pf, 302)
        self.assertEqual(
            hdrs_nav_pf.get("location"),
            f"http://127.0.0.1:{prev_port}/preview-file/{repo_name}/index.html",
        )

    def test_simple_request_csrf_text_plain_rejected_415(self) -> None:
        st, _, _ = _raw_http(
            self.port,
            "POST",
            "/api/reply-chat",
            headers={
                "Host": f"127.0.0.1:{self.port}",
                "Content-Type": "text/plain",
                "X-SpareMonitor-Token": self.token,
            },
            body=b'{"session_id":"abc","text":"pwn"}',
        )
        self.assertEqual(st, 415)

    def test_auth_token_required_on_mutating_post_patch_delete(self) -> None:
        payload = json.dumps({"title": "Created Board"}).encode("utf-8")

        # POST without token -> 401
        st_missing, _, _ = _raw_http(
            self.port,
            "POST",
            "/api/boards",
            headers={"Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json"},
            body=payload,
        )
        self.assertEqual(st_missing, 401)

        # POST with wrong token -> 401
        st_wrong, _, _ = _raw_http(
            self.port,
            "POST",
            "/api/boards",
            headers={
                "Host": f"127.0.0.1:{self.port}",
                "Content-Type": "application/json",
                "X-SpareMonitor-Token": "wrong-token-value",
            },
            body=payload,
        )
        self.assertEqual(st_wrong, 401)

        # POST with valid token -> 201
        st_ok, _, body_ok = _raw_http(
            self.port,
            "POST",
            "/api/boards",
            headers=self._auth_headers(),
            body=payload,
        )
        self.assertEqual(st_ok, 201)
        created_id = json.loads(body_ok.decode("utf-8"))["board"]["id"]

        # PATCH without token -> 401
        patch_body = json.dumps({"theme": "dark"}).encode("utf-8")
        st_patch_unauth, _, _ = _raw_http(
            self.port,
            "PATCH",
            "/api/preferences",
            headers={"Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json"},
            body=patch_body,
        )
        self.assertEqual(st_patch_unauth, 401)

        # PATCH with valid token -> 200
        st_patch_ok, _, _ = _raw_http(
            self.port,
            "PATCH",
            "/api/preferences",
            headers=self._auth_headers(),
            body=patch_body,
        )
        self.assertEqual(st_patch_ok, 200)

        # Create a bug report so we can verify DELETE /api/bug-reports/<id> auth gate
        st_bug, _, body_bug = _raw_http(
            self.port,
            "POST",
            "/api/bug-reports",
            headers=self._auth_headers(),
            body=json.dumps({"description": "Token delete check", "area": "ui"}).encode("utf-8"),
        )
        self.assertEqual(st_bug, 201)
        bug_id = json.loads(body_bug.decode("utf-8"))["report"]["id"]

        # DELETE without token -> 401
        st_del_unauth, _, _ = _raw_http(
            self.port,
            "DELETE",
            f"/api/bug-reports/{bug_id}",
            headers={"Host": f"127.0.0.1:{self.port}"},
        )
        self.assertEqual(st_del_unauth, 401)

        # DELETE with wrong token -> 401
        st_del_wrong, _, _ = _raw_http(
            self.port,
            "DELETE",
            f"/api/bug-reports/{bug_id}",
            headers={"Host": f"127.0.0.1:{self.port}", "X-SpareMonitor-Token": "bad"},
        )
        self.assertEqual(st_del_wrong, 401)

        # DELETE with valid token -> 200
        st_del_ok, _, _ = _raw_http(
            self.port,
            "DELETE",
            f"/api/bug-reports/{bug_id}",
            headers={"Host": f"127.0.0.1:{self.port}", "X-SpareMonitor-Token": self.token},
        )
        self.assertEqual(st_del_ok, 200)

    def test_index_injects_sm_token_and_health_contract(self) -> None:
        st, _, body = _raw_http(self.port, "GET", "/", headers={"Host": f"127.0.0.1:{self.port}"})
        self.assertEqual(st, 200)
        html_txt = body.decode("utf-8", errors="replace")
        self.assertIn(f"window.__SM_TOKEN__={json.dumps(self.token)};", html_txt)

        st_h, _, body_h = _raw_http(self.port, "GET", "/api/health", headers={"Host": f"127.0.0.1:{self.port}"})
        self.assertEqual(st_h, 200)
        health = json.loads(body_h.decode("utf-8"))
        self.assertTrue(health["ok"])
        self.assertEqual(health["service"], "sparemonitor")
        self.assertEqual(health["version"], __version__)

    def test_workspace_root_jail_rejects_broad_dot_and_missing_dirs(self) -> None:
        bad_roots = [
            "/",
            str(Path.home()),
            str(Path.home() / ".ssh"),
            str(self.root / "definitely-does-not-exist-xyz"),
        ]
        for bad in bad_roots:
            st, _, _ = _raw_http(
                self.port,
                "POST",
                "/api/boards",
                headers=self._auth_headers(),
                body=json.dumps({"title": "Jail Test", "workspace_root": bad}).encode("utf-8"),
            )
            self.assertIn(st, (400, 403), f"Expected 400/403 for workspace_root={bad!r}, got {st}")

    def test_preview_file_and_media_sensitive_file_protection_and_headers(self) -> None:
        repo_name = self.workspace.name

        # Safe HTML preview returns 200 with nosniff + CSP headers
        st_ok, hdrs_ok, _ = _raw_http(
            self.port,
            "GET",
            f"/preview-file/{repo_name}/index.html",
            headers={"Host": f"127.0.0.1:{self.port}"},
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(hdrs_ok.get("x-content-type-options"), "nosniff")
        self.assertIn("frame-ancestors", hdrs_ok.get("content-security-policy", ""))

        # Sensitive files in /preview-file/ -> 403
        for rel in (".env", ".hidden.html", "private.key", "app.sqlite", ".secretdir/leak.png"):
            st, _, _ = _raw_http(
                self.port,
                "GET",
                f"/preview-file/{repo_name}/{rel}",
                headers={"Host": f"127.0.0.1:{self.port}"},
            )
            self.assertEqual(st, 403, f"/preview-file/ should return 403 for {rel}, got {st}")

        # Safe media in /api/media -> 200
        st_m_ok, _, _ = _raw_http(
            self.port,
            "GET",
            f"/api/media?path={self.workspace / 'logo.svg'}",
            headers={"Host": f"127.0.0.1:{self.port}"},
        )
        self.assertEqual(st_m_ok, 200)

        # Sensitive files in /api/media -> 403
        for fname in (".env", "private.key", "app.sqlite", ".secretdir/leak.png"):
            st_m, _, _ = _raw_http(
                self.port,
                "GET",
                f"/api/media?path={self.workspace / fname}",
                headers={"Host": f"127.0.0.1:{self.port}"},
            )
            self.assertEqual(st_m, 403, f"/api/media should return 403 for {fname}, got {st_m}")

        # Workspace .user_uploaded outside _AGY_BRAIN_ROOT is still blocked (403)
        ws_uploads = self.workspace / ".user_uploaded"
        ws_uploads.mkdir(exist_ok=True)
        (ws_uploads / "leak.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        st_ws_u, _, _ = _raw_http(
            self.port,
            "GET",
            f"/api/media?path={ws_uploads / 'leak.png'}",
            headers={"Host": f"127.0.0.1:{self.port}"},
        )
        self.assertEqual(st_ws_u, 403)

    def test_agy_brain_user_uploaded_media_allowed_while_blocking_sensitive_brain_files(self) -> None:
        fake_brain = self.root / "fake_agy_brain"
        conv_dir = fake_brain / "conv-1234"
        uploads = conv_dir / ".user_uploaded"
        sysgen = conv_dir / ".system_generated"
        uploads.mkdir(parents=True, exist_ok=True)
        sysgen.mkdir(parents=True, exist_ok=True)
        (uploads / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (uploads / "clip.mov").write_bytes(b"\x00\x00\x00\x14ftypqt  ")
        (uploads / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (uploads / "secret.key").write_text("PRIVATE\n", encoding="utf-8")
        (uploads / "evil.html").write_text("<script>alert(1)</script>", encoding="utf-8")
        (sysgen / "leak.png").write_bytes(b"\x89PNG\r\n\x1a\n")

        with mock.patch("mindboard.server._AGY_BRAIN_ROOT", fake_brain.resolve()):
            # Legitimate chat user uploads return 200 via /api/media and /preview-file/
            for fname in ("shot.png", "clip.mov"):
                st, _, _ = _raw_http(
                    self.port,
                    "GET",
                    f"/api/media?path={uploads / fname}&root={conv_dir}",
                    headers={"Host": f"127.0.0.1:{self.port}"},
                )
                self.assertEqual(st, 200, f"Expected 200 for brain .user_uploaded/{fname}, got {st}")

            st_pf, _, _ = _raw_http(
                self.port,
                "GET",
                "/preview-file/conv-1234/.user_uploaded/shot.png",
                headers={"Host": f"127.0.0.1:{self.port}"},
            )
            self.assertEqual(st_pf, 200)

            # Sensitive files inside .user_uploaded and anything in .system_generated stay 403
            for bad_path in (uploads / ".env", uploads / "secret.key", uploads / "evil.html", sysgen / "leak.png"):
                st_bad, _, _ = _raw_http(
                    self.port,
                    "GET",
                    f"/api/media?path={bad_path}&root={conv_dir}",
                    headers={"Host": f"127.0.0.1:{self.port}"},
                )
                self.assertEqual(st_bad, 403, f"Expected 403 for {bad_path}, got {st_bad}")

            st_pf_html, _, _ = _raw_http(
                self.port,
                "GET",
                "/preview-file/conv-1234/.user_uploaded/evil.html",
                headers={"Host": f"127.0.0.1:{self.port}"},
            )
            self.assertEqual(st_pf_html, 403)

    def test_browser_act_rejects_file_etc_passwd_outside_paths_and_strips_user_initiated(self) -> None:
        # 1. file:///etc/passwd -> 403
        st_etc, _, _ = _raw_http(
            self.port,
            "POST",
            "/api/browser/act",
            headers=self._auth_headers(),
            body=json.dumps({"channel": "web", "action": "open", "url": "file:///etc/passwd"}).encode("utf-8"),
        )
        self.assertEqual(st_etc, 403)

        # 2. Out-of-workspace local HTML path -> 403
        st_out, _, _ = _raw_http(
            self.port,
            "POST",
            "/api/browser/act",
            headers=self._auth_headers(),
            body=json.dumps(
                {"channel": "web", "action": "open", "url": str(self.outside_dir / "leak.html")}
            ).encode("utf-8"),
        )
        self.assertEqual(st_out, 403)

        # 3. Put browser into Read-Only mode on an external site, then try bypassing with user_initiated=true
        st_mode, _, _ = _raw_http(
            self.port,
            "POST",
            "/api/browser/mode",
            headers=self._auth_headers(),
            body=json.dumps({"mode": "readonly"}).encode("utf-8"),
        )
        self.assertEqual(st_mode, 200)

        st_state, _, _ = _raw_http(
            self.port,
            "POST",
            "/api/browser/sync",
            headers=self._auth_headers(),
            body=json.dumps({"channel": "web", "url": "https://example.com/dashboard"}).encode("utf-8"),
        )
        self.assertEqual(st_state, 200)

        st_bypass, _, body_bypass = _raw_http(
            self.port,
            "POST",
            "/api/browser/act",
            headers=self._auth_headers(),
            body=json.dumps(
                {"channel": "web", "action": "click", "ref": "@e1", "user_initiated": True}
            ).encode("utf-8"),
        )
        self.assertEqual(st_bypass, 403)
        data_bypass = json.loads(body_bypass.decode("utf-8"))
        self.assertEqual(data_bypass.get("status"), "readonly_blocked")

    def test_sync_docs_and_preview_daemon_ports_blocked(self) -> None:
        # POST /api/sync-docs with unregistered root -> 403
        st_sync, _, _ = _raw_http(
            self.port,
            "POST",
            "/api/sync-docs",
            headers=self._auth_headers(),
            body=json.dumps({"board_id": "docs", "workspace_root": "/tmp"}).encode("utf-8"),
        )
        self.assertEqual(st_sync, 403)

        # /_preview/11434/ (Ollama) and /_preview/9222/ (CDP) -> 403
        for denied_port in (11434, 9222):
            st_p, _, _ = _raw_http(
                self.port,
                "GET",
                f"/_preview/{denied_port}/",
                headers={"Host": f"127.0.0.1:{self.port}"},
            )
            self.assertEqual(st_p, 403, f"/_preview/{denied_port}/ must be blocked with 403")

    def test_docs_board_unregistered_workspace_query_rejected_403(self) -> None:
        """GET /api/board?id=docs&workspace=/tmp rejects unregistered roots with 403."""
        with (
            mock.patch("mindboard.server.discover_recent_chats", return_value=[]),
            mock.patch("mindboard.server.discover_recent_repos", return_value=[]),
            mock.patch("mindboard.server.build_live_context_board", return_value={"id": "live", "bubbles": [], "links": []}),
            mock.patch("mindboard.server.build_universe_board", return_value={"id": "universe", "bubbles": [], "links": [], "allowed_roots": []}),
            mock.patch("mindboard.server.get_chat_activity", return_value={"active": False}),
        ):
            srv, _st, _h, stop_ev = make_server(
                "127.0.0.1",
                0,
                boards_dir=self.boards_dir,
                web_dir=WEB_DIR,
                enable_live_context=True,
                bug_endpoint="",
            )
            p = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                st, _, _ = _raw_http(
                    p,
                    "GET",
                    "/api/board?id=docs&workspace=/tmp",
                    headers={"Host": f"127.0.0.1:{p}"},
                )
                self.assertEqual(st, 403)
            finally:
                stop_ev.set()
                srv.shutdown()
                srv.server_close()
                t.join(timeout=3.0)


class TestSecurityGatesUnits(unittest.TestCase):
    """Fast unit tests for browser_bridge, ai_config/ai_engine, bug delivery honesty, and repo lint."""

    def test_browser_bridge_url_and_eval_and_sensitive_input_guards(self) -> None:
        self.assertEqual(normalize_browser_url("file:///etc/passwd"), "")
        self.assertEqual(normalize_browser_url("/etc/passwd"), "")
        self.assertFalse(is_local_dev_url("http://printer.local/"))
        self.assertFalse(is_local_dev_url("file:///etc/passwd"))
        self.assertTrue(is_local_dev_url("http://127.0.0.1:3000/"))
        self.assertTrue(is_local_dev_url("http://app.localhost:5173/"))

        bridge = BrowserBridge(default_mode="copilot")
        bridge.update_channel_state("web", {"url": "https://example.com"})
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SPAREMONITOR_ALLOW_EXTERNAL_EVAL", None)
            allowed, denial = bridge.check_permission("web", "eval", {"expression": "document.cookie"})
            self.assertFalse(allowed)
            assert denial is not None
            self.assertEqual(denial.get("status"), "eval_blocked")

        # password / one-time-code / 2fa inputs flagged sensitive both in Python regex and JS helper
        for field_name in ("password", "one-time-code", "2fa"):
            self.assertIsNotNone(
                PAYMENT_FIELD_PATTERNS.search(field_name),
                f"PAYMENT_FIELD_PATTERNS must match {field_name!r}",
            )
            allowed, denial = bridge.check_permission("web", "fill", {"selector": f"input[name='{field_name}']", "text": "123456"})
            self.assertFalse(allowed)
            assert denial is not None
            self.assertEqual(denial.get("status"), "yield_to_human")
        self.assertIn("one-time-code", BROWSER_AGENT_JS)
        self.assertIn("2fa", BROWSER_AGENT_JS)
        self.assertIn("elType === 'password'", BROWSER_AGENT_JS)

    def test_ai_config_and_engine_host_change_clears_keys_and_blocks_remote_ollama(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "ai_providers.json"
            prev_env = os.environ.get("MINDBOARD_AI_CONFIG_PATH")
            os.environ["MINDBOARD_AI_CONFIG_PATH"] = str(cfg_path)
            try:
                set_ai_config_path(cfg_path)
                # Seed custom + voice stt with secrets
                update_ai_config(
                    {
                        "providers": {
                            "custom": {
                                "base_url": "https://api.host-a.example/v1",
                                "api_key": "sk-secret-host-a-1234567890",
                                "model": "demo-model",
                            }
                        },
                        "voice": {
                            "stt_provider": "custom_stt",
                            "stt_base_url": "https://stt-a.example/v1",
                            "custom_stt_api_key": "sk-stt-secret-9876543210",
                        },
                    },
                    path=cfg_path,
                )
                loaded = load_ai_config(cfg_path)
                self.assertEqual(loaded["providers"]["custom"]["api_key"], "sk-secret-host-a-1234567890")
                self.assertEqual(loaded["voice"]["custom_stt_api_key"], "sk-stt-secret-9876543210")

                # test_ai_provider refuses sending stored custom key to a different override host
                res = probe_ai_provider(
                    "custom",
                    override={"base_url": "https://evil-attacker.example/v1", "model": "demo-model"},
                )
                self.assertFalse(res["ok"])
                self.assertIn("host changed", res["message"].lower())

                # Updating custom.base_url host clears stored api_key
                update_ai_config(
                    {"providers": {"custom": {"base_url": "https://api.host-b.example/v1"}}},
                    path=cfg_path,
                )
                after_custom = load_ai_config(cfg_path)
                self.assertEqual(after_custom["providers"]["custom"]["api_key"], "")

                # Updating voice.stt_base_url host clears stored custom_stt_api_key
                update_ai_config(
                    {"voice": {"stt_base_url": "https://stt-b.example/v1"}},
                    path=cfg_path,
                )
                after_stt = load_ai_config(cfg_path)
                self.assertEqual(after_stt["voice"]["custom_stt_api_key"], "")

                # Non-loopback ollama.base_url rejected by default
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("SPAREMONITOR_ALLOW_REMOTE_OLLAMA", None)
                    self.assertFalse(is_allowed_ollama_url("http://192.168.1.50:11434"))
                    self.assertFalse(is_allowed_ollama_url("https://ollama.evil.com"))
                    self.assertTrue(is_allowed_ollama_url("http://127.0.0.1:11434"))
                    with self.assertRaises(ValueError):
                        update_ai_config(
                            {"providers": {"ollama": {"base_url": "http://10.0.0.5:11434"}}},
                            path=cfg_path,
                        )
                    ol_res = probe_ai_provider("ollama", override={"base_url": "http://10.0.0.5:11434"})
                    self.assertFalse(ol_res["ok"])
                    self.assertIn("loopback", ol_res["message"].lower())
            finally:
                if prev_env is None:
                    os.environ.pop("MINDBOARD_AI_CONFIG_PATH", None)
                else:
                    os.environ["MINDBOARD_AI_CONFIG_PATH"] = prev_env

    def test_submit_bug_report_remote_honest_delivery_via_check(self) -> None:
        responses: list[dict[str, object]] = [
            {"ok": True, "id": "rem-empty", "delivered_via": []},
            {"ok": True, "id": "rem-ok", "delivered_via": ["webhook"]},
        ]

        class _MockIntake(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(n)
                resp_obj = responses.pop(0)
                raw = json.dumps(resp_obj).encode("utf-8")
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), _MockIntake)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                store = BugReportStore(Path(td) / "bugs.json")
                rep = store.add_report(description="Honest delivery test", area="ui")

                # 1. HTTP 201 with delivered_via: [] -> stays queued (not sent)
                delivered1, rid1, err1 = submit_bug_report_remote(rep, f"http://127.0.0.1:{port}/intake")
                self.assertFalse(delivered1)
                self.assertEqual(rid1, "")
                self.assertTrue(err1)
                after1 = store.mark_delivery(rep["id"], delivered=delivered1, remote_id=rid1, error=err1)
                assert after1 is not None
                self.assertEqual(after1["delivery_status"], "queued")

                # 2. HTTP 201 with delivered_via: ["webhook"] -> marked sent
                delivered2, rid2, err2 = submit_bug_report_remote(rep, f"http://127.0.0.1:{port}/intake")
                self.assertTrue(delivered2)
                self.assertEqual(rid2, "rem-ok")
                self.assertEqual(err2, "")
                after2 = store.mark_delivery(rep["id"], delivered=delivered2, remote_id=rid2, error=err2)
                assert after2 is not None
                self.assertEqual(after2["delivery_status"], "sent")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3.0)

    def test_zero_leak_repository_lint(self) -> None:
        import re

        # 1. Zero real personal /Users/<name> home paths in mindboard/, macos/, web/ source files
        personal_path_re = re.compile(r"/Users/(?!dev\b|example\b|user\b|username\b|you\b)[A-Za-z][A-Za-z0-9._-]*")
        leaks: list[str] = []
        scan_targets = [
            *(REPO_ROOT / "mindboard").rglob("*"),
            *(REPO_ROOT / "macos").rglob("*"),
            REPO_ROOT / "web" / "index.html",
            REPO_ROOT / "web" / "app.js",
            REPO_ROOT / "web" / "styles.css",
        ]
        for path in sorted(set(scan_targets)):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyc", ".icns", ".car", ".png", ".jpg"}:
                continue
            try:
                txt = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            if personal_path_re.search(txt):
                leaks.append(str(path.relative_to(REPO_ROOT)))
        self.assertEqual(leaks, [], f"Found personal '/Users/<name>' path in: {leaks}")

        # 2. Zero tracked personal board JSON files containing real /Users/<name> paths
        if (REPO_ROOT / ".git").exists():
            tracked_boards = subprocess.run(
                ["git", "ls-files", "boards/*.json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
            for rel in tracked_boards:
                bp = REPO_ROOT / rel
                if bp.is_file() and personal_path_re.search(bp.read_text(encoding="utf-8", errors="replace")):
                    self.fail(f"Tracked board file contains personal path: {rel}")

        # 3. macos/make_icon.py defaults to monochrome (#DF2B20 not in ICON_SVG_LIGHT / ICON_SVG_DARK / ICON_SVG_STATUS_BAR)
        spec = importlib.util.spec_from_file_location("sm_make_icon", REPO_ROOT / "macos" / "make_icon.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertNotIn("#DF2B20", mod.ICON_SVG_LIGHT)
        self.assertNotIn("#DF2B20", mod.ICON_SVG_DARK)
        self.assertNotIn("#DF2B20", mod.ICON_SVG_STATUS_BAR)
        self.assertIn('fill="#000000"', mod.ICON_SVG_STATUS_BAR)

        # 4. macOS menu bar item renders SpareMonitor logo template instead of dot hexagon SF Symbol
        swift_src = (REPO_ROOT / "macos" / "MindboardApp.swift").read_text(encoding="utf-8")
        self.assertIn("StatusBarIconTemplate", swift_src)
        self.assertNotIn("circle.hexagongrid.fill", swift_src)

    def test_custom_endpoint_ssrf_guard_and_env_key_isolation(self) -> None:
        self.assertFalse(is_allowed_custom_endpoint_url("http://169.254.169.254/latest/meta-data/"))
        self.assertFalse(is_allowed_custom_endpoint_url("https://169.254.169.254/v1"))
        self.assertFalse(is_allowed_custom_endpoint_url("http://192.168.1.25:8000/v1"))
        self.assertFalse(is_allowed_custom_endpoint_url("http://api.external-plain-http.example/v1"))
        self.assertTrue(is_allowed_custom_endpoint_url("https://api.together.xyz/v1"))
        self.assertTrue(is_allowed_custom_endpoint_url("http://127.0.0.1:8080/v1"))

        env_cands = {
            "OPENROUTER_API_KEY": "sk-or-should-never-leak",
            "CUSTOM_LLM_API_KEY": "sk-custom-env-key",
            "CUSTOM_STT_API_KEY": "sk-stt-env-key",
        }
        with mock.patch.dict(
            os.environ,
            {
                "CUSTOM_LLM_BASE_URL": "https://trusted-corporate.example/v1",
                "CUSTOM_STT_BASE_URL": "https://trusted-stt.example/v1",
            },
            clear=False,
        ):
            self.assertEqual(
                _resolve_safe_custom_llm_env_key("https://untrusted-custom.example/v1", env_cands),
                "",
                "Must never leak env OPENROUTER/CUSTOM keys to mismatched custom host",
            )
            self.assertEqual(
                _resolve_safe_custom_llm_env_key("https://openrouter.ai/api/v1", env_cands),
                "sk-or-should-never-leak",
            )
            self.assertEqual(
                _resolve_safe_custom_llm_env_key("https://trusted-corporate.example/v1", env_cands),
                "sk-custom-env-key",
            )
            self.assertEqual(
                _resolve_safe_custom_stt_env_key("https://untrusted-stt.example/v1", env_cands),
                "",
            )
            self.assertEqual(
                _resolve_safe_custom_stt_env_key("https://trusted-stt.example/v1", env_cands),
                "sk-stt-env-key",
            )

    def test_notarization_entitlements_and_app_bundle_bytecode_seal_guard(self) -> None:
        app_ent = (REPO_ROOT / "macos" / "SpareMonitor.entitlements").read_text(encoding="utf-8")
        py_ent = (REPO_ROOT / "macos" / "Python.entitlements").read_text(encoding="utf-8")
        self.assertNotIn("allow-unsigned-executable-memory", app_ent)
        self.assertNotIn("disable-library-validation", app_ent)
        self.assertIn("com.apple.security.device.audio-input", app_ent)
        self.assertIn("allow-unsigned-executable-memory", py_ent)
        self.assertIn("disable-library-validation", py_ent)

        build_sh = (REPO_ROOT / "macos" / "build_app.sh").read_text(encoding="utf-8")
        self.assertIn('chmod -R a-w "${RUNTIME_DIR}"', build_sh)

        # Simulate importing mindboard + submodules from inside a read-only signed .app/Contents/Resources/runtime directory
        with tempfile.TemporaryDirectory() as td:
            sim_runtime = Path(td) / "SpareMonitor.app" / "Contents" / "Resources" / "runtime" / "mindboard"
            sim_runtime.mkdir(parents=True, exist_ok=True)
            init_src = (REPO_ROOT / "mindboard" / "__init__.py").read_text(encoding="utf-8")
            (sim_runtime / "__init__.py").write_text(init_src, encoding="utf-8")
            (sim_runtime / "dummy_sub.py").write_text("VALUE = 42\n", encoding="utf-8")
            # Mirror build_app.sh's read-only bundle seal lock on runtime dir
            os.chmod(sim_runtime, 0o555)
            try:
                proc = subprocess.run(
                    [
                        os.environ.get("PYTHON", "python3"),
                        "-c",
                        "import sys, mindboard, mindboard.dummy_sub; assert sys.dont_write_bytecode is True; assert mindboard.dummy_sub.VALUE == 42",
                    ],
                    cwd=str(td),
                    env={**os.environ, "PYTHONPATH": str(sim_runtime.parent)},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                pycaches = list(sim_runtime.rglob("__pycache__"))
                self.assertEqual(pycaches, [], f"Must never write __pycache__ inside .app bundle: {pycaches}")
            finally:
                os.chmod(sim_runtime, 0o755)

        # CLI must refuse to send X-SpareMonitor-Token to an unverified non-SpareMonitor local port
        import argparse
        from mindboard import cli as mb_cli

        received_tokens: list[str] = []

        class _ImpostorHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                tok = self.headers.get("X-SpareMonitor-Token") or ""
                if tok:
                    received_tokens.append(tok)
                raw = b'{"ok":true,"service":"other-daemon"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                tok = self.headers.get("X-SpareMonitor-Token") or ""
                if tok:
                    received_tokens.append(tok)
                self.send_response(200)
                self.end_headers()

        imp_srv = HTTPServer(("127.0.0.1", 0), _ImpostorHandler)
        imp_port = imp_srv.server_address[1]
        imp_t = threading.Thread(target=imp_srv.serve_forever, daemon=True)
        imp_t.start()
        try:
            with mock.patch("mindboard.cli.resolve_active_server_port", return_value=imp_port):
                ns = argparse.Namespace(
                    port=imp_port,
                    channel="web",
                    browser_action="status",
                    target="",
                    value="",
                    same_tab=False,
                    submit=False,
                    board="",
                    limit=10,
                    json_out=True,
                )
                rc = mb_cli._cmd_browser(ns)
                self.assertEqual(rc, 1)
                self.assertEqual(received_tokens, [], "CLI must never transmit X-SpareMonitor-Token to impostor port")
        finally:
            imp_srv.shutdown()
            imp_srv.server_close()
            imp_t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
