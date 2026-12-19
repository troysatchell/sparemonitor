"""Tests for the non-blocking GitHub Releases update checker."""
from __future__ import annotations

import io
import json
from unittest.mock import patch

from mindboard import server as srv


class _FakeResp:
    def __init__(self, payload: dict):
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_semver_comparison():
    assert srv._is_newer_version("1.0.1", "1.0.0") is True
    assert srv._is_newer_version("v1.0.1", "1.0.0") is True
    assert srv._is_newer_version("v1.10.0", "1.2.0") is True
    assert srv._is_newer_version("2.0.0", "1.9.9") is True
    assert srv._is_newer_version("1.0.0", "1.0.0") is False
    assert srv._is_newer_version("v1.0.0", "1.0.0") is False
    assert srv._is_newer_version("0.9.9", "1.0.0") is False
    assert srv._is_newer_version("", "1.0.0") is False


def test_update_check_detects_newer_release_and_caches():
    with srv._UPDATE_CACHE_LOCK:
        srv._UPDATE_CACHE["ts"] = 0.0
        srv._UPDATE_CACHE["payload"] = None

    fake_release = {
        "tag_name": "v1.0.1",
        "name": "SpareMonitor v1.0.1",
        "html_url": "https://github.com/troysatchell/sparemonitor/releases/tag/v1.0.1",
        "published_at": "2026-12-20T12:00:00Z",
    }
    with (
        patch("mindboard.server.__version__", "1.0.0"),
        patch("mindboard.server.urllib.request.urlopen", return_value=_FakeResp(fake_release)) as mock_open,
    ):
        res1 = srv.check_for_app_update(force=True)
        res2 = srv.check_for_app_update(force=False)
        assert mock_open.call_count == 1

    assert res1["ok"] is True
    assert res1["update_available"] is True
    assert res1["latest_version"] == "1.0.1"
    assert res1["download_url"] == "https://sparemonitor.com/download"
    assert res1["release_url"] == "https://github.com/troysatchell/sparemonitor/releases/tag/v1.0.1"
    assert res2["latest_version"] == "1.0.1"


def test_update_check_rejects_untrusted_release_url_and_handles_offline():
    bad_release = {
        "tag_name": "v1.0.2",
        "html_url": "https://evil.example.com/phish",
    }
    with patch("mindboard.server.urllib.request.urlopen", return_value=_FakeResp(bad_release)):
        res = srv.check_for_app_update(force=True)
    assert res["release_url"] == "https://github.com/troysatchell/sparemonitor/releases/"

    with patch("mindboard.server.urllib.request.urlopen", side_effect=OSError("offline")):
        offline = srv.check_for_app_update(force=True)
    assert offline["ok"] is True
    assert offline["update_available"] is False
    assert offline.get("offline") is True
