"""End-to-end tests for 1:1 macOS Native Finder parity across preview pages, boards, MCP, and brain mirroring."""
from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from mindboard.context import ChatSession, discover_chat_artifacts, discover_chat_visuals, mirror_brain_file_to_finder
from mindboard.mcp_server import SpareMonitorBridgeClient, dispatch_tool
from mindboard.server import make_server
from mindboard.store import BoardStore

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "web"


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        hdrs = {"Host": f"127.0.0.1:{port}"}
        if headers:
            hdrs.update(headers)
        raw_body = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
            hdrs["Content-Length"] = str(len(raw_body))
        conn.request(method, path, body=raw_body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_hdrs, data
    finally:
        conn.close()


class TestFinderParityEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.boards_dir = self.root / "boards"
        self.boards_dir.mkdir(parents=True, exist_ok=True)

        self.workspace = self.root / "acme-app"
        (self.workspace / "brand" / "marks").mkdir(parents=True, exist_ok=True)
        (self.workspace / "docs").mkdir(parents=True, exist_ok=True)
        (self.workspace / ".git").mkdir(parents=True, exist_ok=True)
        (self.workspace / "brand" / "index.html").write_text(
            "<!doctype html><html><head><title>Brand</title></head><body><img src='./marks/logo.svg'></body></html>",
            encoding="utf-8",
        )
        (self.workspace / "brand" / "marks" / "logo.svg").write_text(
            "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 10 10'></svg>",
            encoding="utf-8",
        )
        (self.workspace / ".env").write_text("SECRET=1\n", encoding="utf-8")

        self.server, self.store, _hub, self.stop_event = make_server(
            "127.0.0.1",
            0,
            boards_dir=self.boards_dir,
            web_dir=WEB_DIR,
            enable_live_context=False,
            bug_endpoint="",
        )
        self.store.create_board("acme-app", workspace_root=str(self.workspace), auto_populate_docs=False)
        self.port = self.server.server_address[1]
        self.preview_port = int(getattr(self.server, "preview_port", 0))
        self.token = self.server.auth_token
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3.0)
        self._tmp.cleanup()

    def test_preview_origin_reveal_and_open_folder_work_while_blocking_secrets(self) -> None:
        # 1. HTML preview page injects Finder bridge script without leaking server.token
        st_html, _, html_bytes = _http_req(self.preview_port, "GET", "/preview-file/acme-app/brand/index.html")
        self.assertEqual(st_html, 200)
        html_str = html_bytes.decode("utf-8")
        self.assertIn("data-sm-finder-bridge", html_str)
        self.assertNotIn(self.token, html_str)

        with mock.patch("mindboard.server._reveal_in_macos_finder") as m_finder:
            # 2. Page-relative path "./marks/logo.svg" from "brand/index.html" resolves to brand/marks/logo.svg
            st_rev, _, rev_bytes = _http_req(
                self.preview_port,
                "POST",
                "/preview-file/__reveal__",
                body={"path": "./marks/logo.svg", "root": str(self.workspace), "page_dir": "brand"},
            )
            self.assertEqual(st_rev, 200)
            rev_json = json.loads(rev_bytes.decode("utf-8"))
            self.assertTrue(rev_json["ok"])
            self.assertEqual(Path(rev_json["path"]), (self.workspace / "brand" / "marks" / "logo.svg").resolve())
            m_finder.assert_called_once_with(
                (self.workspace / "brand" / "marks" / "logo.svg").resolve(),
                open_folder=False,
            )

            # 3. Open folder mode opens the directory in native Finder
            m_finder.reset_mock()
            st_dir, _, dir_bytes = _http_req(
                self.port,
                "POST",
                "/api/reveal-file",
                headers={"X-SpareMonitor-Token": self.token},
                body={"path": "brand", "root": str(self.workspace), "open_folder": True},
            )
            self.assertEqual(st_dir, 200)
            dir_json = json.loads(dir_bytes.decode("utf-8"))
            self.assertTrue(dir_json["ok"])
            self.assertTrue(dir_json["is_dir"])
            self.assertTrue(dir_json["opened_folder"])
            m_finder.assert_called_once_with((self.workspace / "brand").resolve(), open_folder=True)

            # 4. Sensitive .env file is strictly blocked with 403 on both preview and main server
            m_finder.reset_mock()
            st_env, _, _ = _http_req(
                self.preview_port,
                "POST",
                "/preview-file/__reveal__",
                body={"path": ".env", "root": str(self.workspace)},
            )
            self.assertEqual(st_env, 403)
            m_finder.assert_not_called()

            # 5. Cross-port / cross-site Sec-Fetch-Site is blocked on preview reveal
            st_xport, _, _ = _http_req(
                self.preview_port,
                "POST",
                "/preview-file/__reveal__",
                headers={"Sec-Fetch-Site": "same-site"},
                body={"path": "brand/index.html", "root": str(self.workspace)},
            )
            self.assertEqual(st_xport, 403)
            m_finder.assert_not_called()

    def test_board_store_reconcile_with_finder_heals_moves_renames_folders_and_deletes(self) -> None:
        repos_parent = self.root / "repos"
        old_repo = repos_parent / "it-legacy"
        (old_repo / "docs").mkdir(parents=True, exist_ok=True)
        (old_repo / "ROADMAP.md").write_text("# Master Launch Roadmap\n\nShip v1.\n", encoding="utf-8")
        (old_repo / "HANDOFF.md").write_text("# Shift Handoff\n\nNext steps.\n", encoding="utf-8")
        (old_repo / "GHOST.md").write_text("# Temporary Doc\n\nWill be deleted in Finder.\n", encoding="utf-8")

        store = BoardStore(self.root / "finder-boards")
        created = store.create_board("Product", workspace_root=str(old_repo), auto_populate_docs=True)
        bid = created["id"]

        # Simulate native Finder actions:
        # 1) Move ROADMAP.md into docs/ROADMAP.md
        os.replace(old_repo / "ROADMAP.md", old_repo / "docs" / "ROADMAP.md")
        # 2) Rename HANDOFF.md -> SHIFT_NOTES.md (preserving # Shift Handoff H1)
        os.replace(old_repo / "HANDOFF.md", old_repo / "SHIFT_NOTES.md")
        # 3) Trash GHOST.md
        (old_repo / "GHOST.md").unlink()
        # 4) Rename the entire repo folder in Finder: it-legacy -> acme-clean
        new_repo = repos_parent / "acme-clean"
        os.rename(old_repo, new_repo)

        events = store.reconcile_with_finder()
        kinds = {e["kind"] for e in events}
        self.assertIn("workspace_renamed", kinds)
        self.assertIn("moved", kinds)
        self.assertIn("renamed", kinds)
        self.assertIn("deleted", kinds)

        healed = store.read_board(bid)
        self.assertEqual(Path(healed["workspace_root"]).resolve(), new_repo.resolve())
        doc_paths = {b.get("doc_path") for b in healed["bubbles"] if b.get("doc_path")}
        self.assertIn("docs/ROADMAP.md", doc_paths)
        self.assertIn("SHIFT_NOTES.md", doc_paths)
        self.assertNotIn("GHOST.md", doc_paths)

    def test_brain_deliverables_auto_mirror_into_project_finder_folder(self) -> None:
        brain_conv = self.root / ".gemini" / "antigravity" / "brain" / "conv-123456"
        logs_dir = brain_conv / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        transcript = logs_dir / "transcript.jsonl"
        transcript.write_text("", encoding="utf-8")

        # Create a generated image and user-facing .md artifact inside the hidden brain folder
        hero_img = brain_conv / "2026-12-17-brand-pairing.jpg"
        hero_img.write_bytes(b"\xff\xd8\xff" + (b"x" * 9000))
        report_md = brain_conv / "brand_asset_kit.md"
        report_md.write_text(
            f"# Brand Asset Kit\n\n## Final Lockups\n\nFull deliverable kit ready for launch with all vector and social exports.\n\n![Pairing]({hero_img})\n",
            encoding="utf-8",
        )
        (brain_conv / "brand_asset_kit.md.metadata.json").write_text(
            json.dumps({"userFacing": True, "summary": "Brand asset deliverable"}),
            encoding="utf-8",
        )

        sess = ChatSession(
            session_id="conv-123456",
            source="antigravity",
            path=transcript,
            mtime=report_md.stat().st_mtime,
            repo_root=str(self.workspace),
        )
        arts = discover_chat_artifacts(sess, max_items=2)
        self.assertEqual(len(arts), 1)
        art = arts[0]
        expected_md = (self.workspace / "docs" / "superpowers" / "reports" / "brand_asset_kit.md").resolve()
        expected_img = (self.workspace / "docs" / "superpowers" / "reports" / "2026-12-17-brand-pairing.jpg").resolve()
        self.assertEqual(art.path.resolve(), expected_md)
        self.assertEqual(art.doc_root_str, str(self.workspace.resolve()))
        self.assertEqual(art.doc_rel_path, "docs/superpowers/reports/brand_asset_kit.md")
        self.assertTrue(expected_md.is_file())
        self.assertTrue(expected_img.is_file())
        self.assertIn("![Pairing](./2026-12-17-brand-pairing.jpg)", expected_md.read_text(encoding="utf-8"))

        visuals = discover_chat_visuals(sess, max_items=4)
        self.assertTrue(any(Path(v["path"]).resolve() == expected_img for v in visuals))

    def test_mcp_finder_reveal_and_401_token_refresh(self) -> None:
        client = SpareMonitorBridgeClient(port=self.port, verify_service=False)
        with (
            mock.patch.dict(os.environ, {"SPAREMONITOR_TOKEN": "stale-old-token"}, clear=False),
            mock.patch("mindboard.mcp_server.read_token_file", return_value=self.token),
            mock.patch("mindboard.server._reveal_in_macos_finder") as m_finder,
        ):
            res = dispatch_tool(
                "sparemonitor_finder_reveal",
                {"path": "brand/marks/logo.svg", "root": str(self.workspace)},
                client,
            )
            self.assertTrue(res.get("ok"), f"Expected MCP reveal ok after 401 token refresh, got {res}")
            m_finder.assert_called_once_with(
                (self.workspace / "brand" / "marks" / "logo.svg").resolve(),
                open_folder=False,
            )


if __name__ == "__main__":
    unittest.main()
