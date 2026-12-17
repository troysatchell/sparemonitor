from __future__ import annotations

import http.client
import tempfile
import threading
import unittest
from pathlib import Path

from mindboard.server import _inject_embed_widget_chrome, make_server

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "web"


def _raw_http(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, body
    finally:
        conn.close()


class TestHtmlPreviewEmbedImages(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "demo-rebrand-ws"
        self.rebrand_dir = self.workspace / "design-lab" / "brand" / "x-rebrand"
        self.rebrand_dir.mkdir(parents=True)

        self.png_bytes = b"\x89PNG\r\n\x1a\n" + b"imgdata" * 32
        (self.rebrand_dir / "x-banner-hover-pure.png").write_bytes(self.png_bytes)
        (self.rebrand_dir / "preview.html").write_text(
            "<!doctype html><html><head><style>"
            ":root{--bg:#0A0B0E;--muted:#8E929E;--accent:#DF2B20;}"
            "body{background:var(--bg);color:#F4F4F6;}"
            "</style></head><body>"
            '<img src="./x-banner-hover-pure.png" alt="Desktop Banner">'
            "</body></html>",
            encoding="utf-8",
        )

        self.boards_dir = root / "boards"
        self.boards_dir.mkdir(parents=True, exist_ok=True)
        self.server, self.store, _hub, self.stop_event = make_server(
            "127.0.0.1",
            0,
            boards_dir=self.boards_dir,
            web_dir=WEB_DIR,
            enable_live_context=False,
            bug_endpoint="",
        )
        self.store.create_board(
            "Rebrand Demo",
            workspace_root=str(self.workspace),
            auto_populate_docs=False,
        )
        self.port = int(self.server.server_address[1])
        self.prev_port = int(getattr(self.server, "preview_port", 0) or 0)
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        try:
            self.stop_event.set()
            self.server.shutdown()
            self.server.server_close()
            self._thread.join(timeout=3.0)
        except Exception:
            pass
        self._tmp.cleanup()

    def test_standalone_repo_html_embed_preserves_css_and_serves_relative_images(self) -> None:
        self.assertGreater(self.prev_port, 0)
        self.assertNotEqual(self.prev_port, self.port)

        repo_name = self.workspace.name
        st, _, body = _raw_http(
            self.prev_port,
            "GET",
            f"/preview-file/{repo_name}/design-lab/brand/x-rebrand/preview.html?embed=1&theme=dark",
            headers={
                "Host": f"127.0.0.1:{self.prev_port}",
                "Sec-Fetch-Site": "same-site",
                "Sec-Fetch-Mode": "navigate",
            },
        )
        self.assertEqual(st, 200)
        html = body.decode("utf-8", errors="replace")

        # Must preserve <base href> for ./relative images, inject auto-height bridge,
        # and NEVER stomp standalone repo CSS variables / body background with Antigravity widget CSS.
        self.assertIn(f'<base href="/preview-file/{repo_name}/design-lab/brand/x-rebrand/" />', html)
        self.assertIn('data-sm-embed-bridge="1"', html)
        self.assertIn("sm-embed-height", html)
        self.assertNotIn('data-sm-embed-theme="1"', html)
        self.assertNotIn("--muted: #262626", html)

        # Sibling PNG requested with same-origin from the isolated preview_port loads 200.
        st_img, hdrs_img, img_body = _raw_http(
            self.prev_port,
            "GET",
            f"/preview-file/{repo_name}/design-lab/brand/x-rebrand/x-banner-hover-pure.png",
            headers={
                "Host": f"127.0.0.1:{self.prev_port}",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "no-cors",
            },
        )
        self.assertEqual(st_img, 200)
        self.assertEqual(hdrs_img.get("content-type"), "image/png")
        self.assertEqual(img_body, self.png_bytes)

        # Security boundary remains intact: cross-site requests and /api/* on preview_port still return 403.
        st_xsite, _, _ = _raw_http(
            self.prev_port,
            "GET",
            f"/preview-file/{repo_name}/design-lab/brand/x-rebrand/x-banner-hover-pure.png",
            headers={
                "Host": f"127.0.0.1:{self.prev_port}",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        self.assertEqual(st_xsite, 403)

    def test_file_url_rewrites_to_preview_file_on_isolated_preview_server(self) -> None:
        img_path = self.rebrand_dir / "x-banner-hover-pure.png"
        widget_html = (
            "<!doctype html><html><head></head>"
            f"<body><div class='border-[var(--card-border)]'><img src='file://{img_path}'></div></body></html>"
        )
        out = _inject_embed_widget_chrome(
            widget_html,
            is_embed=True,
            theme_hint="dark",
            owner_root=self.workspace,
            allowed_roots=[str(self.workspace)],
            prefer_preview_file=True,
        )
        self.assertIn('data-sm-embed-theme="1"', out)
        self.assertIn(f"/preview-file/{self.workspace.name}/design-lab/brand/x-rebrand/x-banner-hover-pure.png", out)
        self.assertNotIn("file://", out)
        self.assertNotIn("/api/media?path=", out)

    def test_frontend_embed_iframes_use_isolated_preview_origin_safe_sandbox_and_unzoomed_shell(self) -> None:
        js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")

        self.assertIn("const _sandboxAttrForPreviewUrl = (targetSrc) => {", js)
        self.assertIn(
            'sandbox="${_sandboxAttrForPreviewUrl(resolvedUrl)}"',
            js,
            "chat-hero-embed iframe must enable allow-same-origin on the isolated cross-origin preview_port",
        )
        self.assertIn(
            'sandbox="${_sandboxAttrForPreviewUrl(embedSrc)}"',
            js,
            "md-embed-frame iframe must enable allow-same-origin on the isolated cross-origin preview_port",
        )
        self.assertIn(
            "return _resolveIsolatedPreviewUrl(`${v.preview_url}${sep}${embQ}theme=${encodeURIComponent(_curThemeKey())}&v=${Math.floor(v.mtime || 0)}`);",
            js,
        )
        self.assertIn("#drawer.peek-window .visual-embed-shell,", css)
        self.assertIn("zoom: calc(1 / var(--drawer-zoom, 1));", css)


if __name__ == "__main__":
    unittest.main()
