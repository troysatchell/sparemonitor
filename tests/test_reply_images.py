from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from typing import Any

from mindboard import dispatch

# Minimal valid 1x1 transparent PNG
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
_TINY_PNG_DATA_URL = f"data:image/png;base64,{base64.b64encode(_TINY_PNG).decode('ascii')}"


def test_stage_and_resolve_reply_images(tmp_path: Path, monkeypatch: Any) -> None:
    uploads_dir = tmp_path / "reply_uploads"
    monkeypatch.setattr(dispatch, "_REPLY_UPLOADS_DIR", uploads_dir)

    staged = dispatch.stage_reply_images(
        [
            {"name": "ui screenshot (1).png", "data_url": _TINY_PNG_DATA_URL},
            {"name": "not-an-image.txt", "data_url": "data:text/plain;base64,SGVsbG8="},
        ]
    )
    assert len(staged) == 1
    rec = staged[0]
    assert rec["path"].endswith(".png")
    assert Path(rec["path"]).read_bytes() == _TINY_PNG
    assert rec["preview_url"].startswith("/api/reply-attachments/file/")

    hit = dispatch.resolve_staged_reply_image(rec["filename"])
    assert hit is not None
    assert hit[0] == Path(rec["path"]).resolve()
    assert hit[1] == "image/png"

    # Reject path traversal attempts
    assert dispatch.resolve_staged_reply_image("../secret.png") is None
    assert dispatch.resolve_staged_reply_image("") is None

    # Re-staging an already-staged path keeps the exact staged file without duplicating
    restaged = dispatch.stage_reply_images([{"path": rec["path"], "name": rec["name"]}])
    assert len(restaged) == 1
    assert restaged[0]["path"] == rec["path"]


def test_dispatch_chat_reply_accepts_image_only_and_image_plus_text(tmp_path: Path, monkeypatch: Any) -> None:
    uploads_dir = tmp_path / "reply_uploads"
    monkeypatch.setattr(dispatch, "_REPLY_UPLOADS_DIR", uploads_dir)
    img = dispatch.stage_reply_images([{"name": "bug.png", "data_url": _TINY_PNG_DATA_URL}])[0]

    captured_calls: list[dict[str, Any]] = []
    fake_bin = tmp_path / "fake_ax_bin"
    fake_bin.write_text("#!/bin/sh\necho AUTO_SENT\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    monkeypatch.setattr(dispatch, "_ensure_ax_dispatch_binary", lambda: fake_bin)
    monkeypatch.setattr(dispatch, "_copy_to_clipboard", lambda _txt: True)
    monkeypatch.setattr(dispatch, "_copy_image_file_to_clipboard", lambda _p: True)

    orig_run = subprocess.run

    def fake_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and cmd and cmd[0] == str(fake_bin):
            env = kwargs.get("env") or {}
            captured_calls.append(
                {
                    "cmd": cmd,
                    "reply_text": env.get("MINDBOARD_REPLY_TEXT"),
                    "attach_paths": json.loads(env["MINDBOARD_ATTACH_PATHS"]) if "MINDBOARD_ATTACH_PATHS" in env else [],
                }
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="AUTO_SENT\n", stderr="")
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    # 1. Reject completely empty message + no images
    empty_res = dispatch.dispatch_chat_reply(agent="antigravity", message="", image_paths=[])
    assert empty_res["ok"] is False

    # 2. Image-only reply to Antigravity succeeds
    only_img_res = dispatch.dispatch_chat_reply(
        agent="antigravity",
        message="",
        image_paths=[img["path"]],
        session_id="d7fd90bb-b48f-4330-b7d5-491da871996d",
        chat_title="Test Chat",
    )
    assert only_img_res["ok"] is True
    assert only_img_res["mode"] == "auto_sent"
    assert only_img_res["attached_images"] == 1
    assert captured_calls[-1]["reply_text"] == ""
    assert captured_calls[-1]["attach_paths"] == [str(Path(img["path"]).resolve())]

    # 3. Image + text reply to Antigravity passes both image paths and text
    both_res = dispatch.dispatch_chat_reply(
        agent="antigravity",
        message="Fix the border radius on this card",
        image_paths=[img["path"]],
        session_id="d7fd90bb-b48f-4330-b7d5-491da871996d",
        chat_title="Test Chat",
    )
    assert both_res["ok"] is True
    assert both_res["attached_images"] == 1
    assert captured_calls[-1]["reply_text"] == "Fix the border radius on this card"
    assert captured_calls[-1]["attach_paths"] == [str(Path(img["path"]).resolve())]


def test_dispatch_chat_reply_background_send_flag(tmp_path: Path, monkeypatch: Any) -> None:
    fake_bin = tmp_path / "fake_ax_bg"
    fake_bin.write_text("#!/bin/sh\necho AUTO_SENT_BG\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    monkeypatch.setattr(dispatch, "_ensure_ax_dispatch_binary", lambda: fake_bin)
    monkeypatch.setattr(dispatch, "_copy_to_clipboard", lambda _txt: True)

    orig_run = subprocess.run

    def fake_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and cmd and cmd[0] == str(fake_bin):
            return subprocess.CompletedProcess(cmd, 0, stdout="AUTO_SENT_BG\n", stderr="")
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    res = dispatch.dispatch_chat_reply(
        agent="antigravity",
        message="Ship the background prompt pack send",
        session_id="15a7fcf8-c679-493b-a726-c71466e1ebbb",
        chat_title="Background Send",
    )
    assert res["ok"] is True
    assert res["mode"] == "auto_sent"
    assert res["background"] is True
    assert "postCmdVToPid" in dispatch._SWIFT_AX_DISPATCH_SRC
    assert "postReturnToPid" in dispatch._SWIFT_AX_DISPATCH_SRC
    assert "AUTO_SENT_BG" in dispatch._SWIFT_AX_DISPATCH_SRC

