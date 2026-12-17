from __future__ import annotations

import json
from pathlib import Path

from mindboard.context import (
    _parse_antigravity_transcript,
    _parse_claude_transcript,
    _relative_touched,
    discover_chat_markdown_docs,
)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_antigravity_read_and_grep_md_mentions_never_appear_in_markdown_docs(tmp_path: Path) -> None:
    repo = tmp_path / "repos" / "demo"
    repo.mkdir(parents=True)
    grepped_md = repo / "docs" / "LAUNCH_STORY.md"
    grepped_md.parent.mkdir(parents=True)
    grepped_md.write_text("# Launch Story\nWorking in background\n", encoding="utf-8")
    read_md = repo / "DESIGN_PHILOSOPHY.md"
    read_md.write_text("# Design Philosophy\nKeep it clean.\n", encoding="utf-8")
    code_js = repo / "web" / "app.js"
    code_js.parent.mkdir(parents=True)
    code_js.write_text("console.log('hi');\n", encoding="utf-8")

    conv_dir = tmp_path / ".gemini" / "antigravity" / "brain" / "conv-1111"
    transcript = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(
        transcript,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nrename working in background to waiting on agent\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "",
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": f'"rg -i \\"working in background\\" {repo}"'},
                    },
                    {
                        "name": "read_file",
                        "args": {"Path": json.dumps(str(read_md))},
                    },
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "content": f"Command output:\n{grepped_md}\n12:Working in background\n",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "",
                "tool_calls": [
                    {
                        "name": "edit_file",
                        "args": {"Path": json.dumps(str(code_js)), "Target": '"hi"', "Replacement": '"waiting"'},
                    },
                ],
            },
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "Updated web/app.js.",
            },
        ],
    )

    sess = _parse_antigravity_transcript(transcript)
    assert sess is not None
    assert sess.edited_files == [str(code_js)]
    md_docs, code_files = _relative_touched(sess)
    assert md_docs == []
    assert "web/app.js" in code_files
    assert discover_chat_markdown_docs(sess) == []


def test_antigravity_explicit_write_and_user_facing_artifact_only(tmp_path: Path) -> None:
    repo = tmp_path / "repos" / "demo"
    repo.mkdir(parents=True)
    read_only_md = repo / "README.md"
    read_only_md.write_text("# Readme\nNot edited.\n", encoding="utf-8")
    edited_md = repo / "docs" / "SPEC.md"
    edited_md.parent.mkdir(parents=True)
    edited_md.write_text("# Feature Spec\nUpdated in this thread.\n", encoding="utf-8")

    conv_dir = tmp_path / ".gemini" / "antigravity" / "brain" / "conv-2222"
    conv_dir.mkdir(parents=True)
    scratch_md = conv_dir / "scratch" / "internal.md"
    scratch_md.parent.mkdir(parents=True)
    scratch_md.write_text("# Scratch Notes\nInternal only.\n", encoding="utf-8")
    hidden_art = conv_dir / "hidden.md"
    hidden_art.write_text("# Hidden Artifact\n" + ("details " * 40), encoding="utf-8")
    (conv_dir / "hidden.md.metadata.json").write_text(json.dumps({"userFacing": False}), encoding="utf-8")
    visible_art = conv_dir / "deliverable.md"
    visible_art.write_text("# Final Deliverable\n" + ("real content " * 40), encoding="utf-8")
    (conv_dir / "deliverable.md.metadata.json").write_text(json.dumps({"userFacing": True}), encoding="utf-8")

    transcript = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(
        transcript,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\nupdate docs/SPEC.md and draft deliverable\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": json.dumps(str(read_only_md))}},
                    {"name": "edit_file", "args": {"Path": json.dumps(str(edited_md))}},
                    {"name": "write_file", "args": {"Path": json.dumps(str(scratch_md))}},
                    {"name": "write_file", "args": {"Path": json.dumps(str(hidden_art))}},
                    {"name": "write_file", "args": {"Path": json.dumps(str(visible_art))}},
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "Updated SPEC.md and created deliverable.",
            },
        ],
    )

    sess = _parse_antigravity_transcript(transcript)
    assert sess is not None
    md_docs, _ = _relative_touched(sess)
    assert md_docs == ["docs/SPEC.md"]

    found = discover_chat_markdown_docs(sess)
    names = [d["name"] for d in found]
    assert "SPEC.md" in names
    assert "deliverable.md" in names
    assert "README.md" not in names
    assert "internal.md" not in names
    assert "hidden.md" not in names


def test_claude_transcript_excludes_reads_and_auto_memory_md(tmp_path: Path) -> None:
    repo = tmp_path / "repos" / "demo"
    repo.mkdir(parents=True)
    read_md = repo / "CLAUDE.md"
    read_md.write_text("# Rules\nRead only.\n", encoding="utf-8")
    written_md = repo / "docs" / "PLAN.md"
    written_md.parent.mkdir(parents=True)
    written_md.write_text("# Plan\nCreated in Claude thread.\n", encoding="utf-8")
    memory_md = tmp_path / ".claude" / "projects" / "-Users-dev-repos-demo" / "memory" / "MEMORY.md"
    memory_md.parent.mkdir(parents=True)
    memory_md.write_text("# Memory\nInternal auto memory.\n", encoding="utf-8")

    transcript = tmp_path / ".claude" / "projects" / "-Users-dev-repos-demo" / "sess-3333.jsonl"
    _write_jsonl(
        transcript,
        [
            {
                "type": "user",
                "cwd": str(repo),
                "message": {"content": "Write docs/PLAN.md"},
            },
            {
                "type": "assistant",
                "cwd": str(repo),
                "message": {
                    "stop_reason": "tool_use",
                    "content": [
                        {"type": "tool_use", "name": "Read", "input": {"file_path": str(read_md)}},
                        {"type": "tool_use", "name": "Write", "input": {"file_path": str(written_md)}},
                        {"type": "tool_use", "name": "Write", "input": {"file_path": str(memory_md)}},
                    ],
                },
            },
            {
                "type": "assistant",
                "cwd": str(repo),
                "message": {"content": [{"type": "text", "text": "Created docs/PLAN.md."}]},
            },
        ],
    )

    sess = _parse_claude_transcript(transcript)
    assert sess is not None
    md_docs, _ = _relative_touched(sess)
    assert md_docs == ["docs/PLAN.md"]
    found = discover_chat_markdown_docs(sess)
    assert [d["name"] for d in found] == ["PLAN.md"]


def test_edited_markdown_drawer_starts_compact_per_session() -> None:
    app_js = (Path(__file__).resolve().parent.parent / "web" / "app.js").read_text(encoding="utf-8")
    assert "const CHAT_MD_MIN_HEIGHT = 140;" in app_js
    assert "const CHAT_MD_DEFAULT_HEIGHT = 140;" in app_js
    assert "const chatMdHeightBySession = new Map();" in app_js
    assert "style=\"height:${getChatMdBodyHeight(mdSessionKey)}px;\"" in app_js
    assert "mindboard_chat_md_height_px_v1" not in app_js
