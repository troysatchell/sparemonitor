"""Tests for SpareMonitor 4-step first-run onboarding preferences, agent file disclosure, and privacy endpoints."""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from mindboard.agent_connect import get_agent_connect_status
from mindboard.prefs import PreferencesStore
from mindboard.server import make_server

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "web"


class TestOnboardingFlow(unittest.TestCase):
    def test_prefs_onboarding_defaults_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pref_file = Path(td) / ".mindboard-prefs.json"
            ps = PreferencesStore(pref_file)
            initial = ps.get()
            self.assertIs(initial["onboarding_completed"], False)
            self.assertEqual(initial["onboarding_version"], 1)

            updated = ps.update({"onboarding_completed": True, "onboarding_version": 2})
            self.assertIs(updated["onboarding_completed"], True)
            self.assertEqual(updated["onboarding_version"], 2)

            reloaded = PreferencesStore(pref_file).get()
            self.assertIs(reloaded["onboarding_completed"], True)
            self.assertEqual(reloaded["onboarding_version"], 2)

    def test_agent_connect_status_includes_detected_and_touched_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td)
            (fake_home / ".claude").mkdir()
            st = get_agent_connect_status(home=fake_home)
            self.assertTrue(st["ok"])
            self.assertIn("detected", st)
            self.assertTrue(st["detected"]["claude_code"])
            self.assertIn("touched_files", st)
            self.assertTrue(any("~/.local/bin/sparemonitor" in f["path"] for f in st["touched_files"]))
            self.assertTrue(any("CLAUDE.md" in f["path"] for f in st["touched_files"]))

    def test_http_onboarding_status_and_privacy_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            boards_dir = root / "boards"
            boards_dir.mkdir(parents=True, exist_ok=True)
            httpd, _store, _hub, stop_event = make_server(
                "127.0.0.1",
                0,
                boards_dir=boards_dir,
                web_dir=WEB_DIR,
                enable_live_context=False,
                bug_endpoint="",
            )
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                # 1. Fetch index page to acquire sm_session cookie
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
                resp = conn.getresponse()
                resp.read()
                set_cookie = resp.getheader("Set-Cookie") or ""
                cookie_pair = set_cookie.split(";", 1)[0].strip()
                conn.close()
                self.assertTrue(cookie_pair.startswith("sm_session="))

                base_headers = {
                    "Host": f"127.0.0.1:{port}",
                    "Origin": f"http://127.0.0.1:{port}",
                    "Cookie": cookie_pair,
                }

                # 2. GET /api/onboarding/status
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                conn.request("GET", "/api/onboarding/status", headers=base_headers)
                st_resp = conn.getresponse()
                st_data = json.loads(st_resp.read().decode("utf-8"))
                conn.close()
                self.assertEqual(st_resp.status, 200)
                self.assertTrue(st_data["ok"])
                self.assertIn("onboarding_completed", st_data)
                self.assertIn("accessibility_trusted", st_data)
                self.assertIn("agents", st_data)
                self.assertIn("ai", st_data)

                # 3. POST /api/onboarding/open-privacy rejects arbitrary/invalid pane names
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                bad_body = json.dumps({"pane": "https://evil.example", "dry_run": True}).encode("utf-8")
                conn.request(
                    "POST",
                    "/api/onboarding/open-privacy",
                    body=bad_body,
                    headers={**base_headers, "Content-Type": "application/json"},
                )
                bad_resp = conn.getresponse()
                bad_resp.read()
                conn.close()
                self.assertEqual(bad_resp.status, 400)

                # 4. POST /api/onboarding/open-privacy accepts allowlisted pane in dry_run
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                ok_body = json.dumps({"pane": "accessibility", "dry_run": True}).encode("utf-8")
                conn.request(
                    "POST",
                    "/api/onboarding/open-privacy",
                    body=ok_body,
                    headers={**base_headers, "Content-Type": "application/json"},
                )
                ok_resp = conn.getresponse()
                ok_data = json.loads(ok_resp.read().decode("utf-8"))
                conn.close()
                self.assertEqual(ok_resp.status, 200)
                self.assertTrue(ok_data["ok"])
                self.assertEqual(ok_data["pane"], "accessibility")
            finally:
                stop_event.set()
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
