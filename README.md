# SpareMonitor

**The open-source workspace that earns its own screen.** ([sparemonitor.com](https://sparemonitor.com) · [@sparemonitor](https://x.com/sparemonitor))

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
![macOS](https://img.shields.io/badge/macOS-13%2B-black)
![Zero Python Dependencies](https://img.shields.io/badge/Python-3.10%2B%20stdlib%20only-green)

A free, 100% local native macOS second-screen command center built over your living repo `.md` files, parallel AI agent threads, and a built-in native WebKit browser. Keep Screen 1 pure for code and chat while SpareMonitor keeps your docs, visuals, active threads, calendar timelines, and live browser previews organized automatically on Screen 2.

---

## Install

### Option 1: Prebuilt Notarized macOS App (`.dmg`)
Download the latest signed macOS installer from **[sparemonitor.com/download](https://sparemonitor.com/download)** (or from [GitHub Releases](https://github.com/troysatchell/sparemonitor/releases)).

### Option 2: Build From Source (Zero External Dependencies)
Requires macOS with Xcode Command Line Tools (`swiftc`) and Python 3.10+ (stdlib only):

```bash
# 1. Build & install Spotlight-searchable /Applications/SpareMonitor.app
./macos/build_app.sh

# 2. Install global `sparemonitor` CLI, MCP server, browser-first rules, and terminal sync hooks
python3 -m mindboard connect-agents

# 3. Launch via Cmd+Space -> "SpareMonitor" (auto-starts local loopback server on 127.0.0.1:8844)
```

Or run the local web server directly without building the `.app`:

```bash
pip install -e .
sparemonitor serve
```

---

## Core Capabilities

- **Zero-Silo Dual-Layer Docs:** Reads and edits your repo's real `.md` files straight on disk (`⌘S` live save + `<20ms` unified-diff sync into Claude Code via hooks). Defaults to a plain-English **Simple** view and interactive **Horizontal Topic Tree** with `⌘F` search, while keeping untouched technical Markdown one click away (`Full MD` / `Edit`).
- **Spatial Whiteboard (Zero Category Filter Tabs):** Every doc, repo, and active chat lives on one continuous 120fps physics canvas organized into visual neighborhoods. Open a bubble and unrelated orbs smoothly part out of the way (`0.0 Hz` idle at rest).
- **Active Threads Shift Deck:** Reads local Antigravity (`~/.gemini/antigravity/brain/`), Claude Code (`~/.claude/projects/`), Cursor, and Codex transcripts 100% locally. Splits threads into **Ready for you** and **Waiting on agent**, sorted Hot to Cold, with 1-click **Next Prompt Picks** (free local Ollama `$0` or BYOK Claude/OpenAI/Gemini/OpenRouter) and **Continue in Fresh Chat**.
- **Built-In Real Browser (`⌘B`):** Native macOS `WKWebView` with multi-tab browsing (`⌘T` / `⌘W` / `⌘L`), opt-in local Chrome/Arc/Brave/Edge Keychain session sync, native EasyList AdBlock (`45,965` rules), 393px iPhone 15 Pro framing with 1-click Retina clipboard screenshots, and origin-isolated `/preview-file/*` local HTML preview.
- **Agent Co-Pilot + MCP Server:** Co-Pilot works across localhost and external sites with a 1-click **Read-Only** lock and automatic password, 2FA, CAPTCHA, and payment human-yield guardrails. AI agents drive the live browser in `<15ms` via `sparemonitor browser` CLI or the stdio MCP server (`sparemonitor mcp`).
- **Independent Dark / Light Theme Studio:** Tune color palettes, custom swatches, presence color, and liquid-glass materiality separately for Light Mode and Dark Mode, plus 1-click Left/Right layout mirroring.

---

## Privacy & Security

Everything stays on your Mac. Zero SpareMonitor cloud servers, zero accounts, zero telemetry.
- Local server binds strictly to `127.0.0.1` with per-launch token authentication on mutations.
- Keychain cookie sync, Accessibility IDE dispatch, BYOK keys (`0600` local vault), and bug reports are strictly opt-in and user-initiated.
- Full architecture and vulnerability reporting: **[SECURITY.md](SECURITY.md)** · **[sparemonitor.com/privacy.html](https://sparemonitor.com/privacy.html)**.

---

## CLI & Agent Control

```bash
# Run the live local HTTP + SSE server (default 127.0.0.1:8844)
sparemonitor serve

# Open SpareMonitor directly
sparemonitor open

# Connect Claude Code, Antigravity, Cursor, Codex, Devin, and VS Code (CLI shim, MCP, rules, hooks)
sparemonitor connect-agents
sparemonitor connect-agents --status

# Run the stdio MCP server exposing built-in browser tools (`sparemonitor_browser_*`)
sparemonitor mcp

# Drive SpareMonitor's built-in Real Browser directly from any terminal or agent
sparemonitor browser open "http://localhost:3000"
sparemonitor browser open "index.html"
sparemonitor browser snapshot
sparemonitor browser read
sparemonitor browser click @e1
sparemonitor browser fill @e2 "search query" --submit
sparemonitor browser errors
sparemonitor browser screenshot /tmp/preview.png
sparemonitor browser pin

# Pop a live bubble onto a board or list boards
sparemonitor pop "Launch Checklist" --board main --sub "Ship v1.0" --cat now --size md
sparemonitor boards
```

---

## Architecture

- `macos/MindboardApp.swift` — Native Swift/Cocoa macOS wrapper claiming the largest display edge-to-edge with menu bar controls, full-screen support (`⌃⌘F`), multi-tab `WKWebView` Real Browser, opt-in Chrome Keychain cookie sync, EasyList `WKContentRuleList` AdBlock, and strict Desktop Space pinning.
- `macos/make_icon.py` — Adaptive macOS Light + Dark monochrome AppIcon generator (`Assets.car`, `AppIcon.icns`, `AppIconLight.png`, `AppIconDark.png`).
- `mindboard/server.py` — Threaded Python stdlib HTTP + SSE (`/api/events`) server with live file watching, origin-isolated `/preview-file/*` HTML preview, and API endpoints.
- `mindboard/docs_engine.py` — Workspace `.md` scanner, pillar classifier, Horizontal Topic Tree parser, and cross-reference graph builder.
- `mindboard/context.py` — Local Antigravity, Claude Code, Cursor, and Codex transcript digest engine and git repo pulse.
- `mindboard/browser_bridge.py` & `mindboard/mcp_server.py` — Unified native browser coordinator (`@e1` semantic DOM snapshots, console/network error buffers, Co-Pilot/Read-Only guardrails) and stdio MCP server.
- `mindboard/ai_engine.py` — Local-first Ollama (`$0`) synthesis engine with hot-swappable BYOK provider routing for Next Prompt Picks and voice.
- `mindboard/prefs.py` — Atomic preferences store (independent Dark/Light Theme Studio settings), daily progress store, and sanitized opt-in bug report delivery.
- `mindboard/agent_sync.py` — `<20ms` bi-directional Markdown and Calendar unified-diff sync bridge for Claude Code hooks.
- `mindboard/store.py` — Multi-board atomic JSON storage and path-safe workspace Markdown reader/writer.
- `web/` — Zero-dependency vanilla UI (`index.html`, `styles.css`, `app.js`) with tactile physics, spotlight parting, category-adaptive peek lenses, inline Markdown editing, Calendar dock, and Theme Studio.

> **Internal naming note:** Public brand is **SpareMonitor** (`sparemonitor.com` · `@sparemonitor`). The internal Python package (`mindboard`), prefs directory (`~/.mindboard`), and macOS bundle identifier (`ai.mindboard.app`) remain unchanged for backwards compatibility.

---

## Key API Endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/health` | Health check + server `boot_id` |
| `GET` | `/api/boards` | List all boards (`id`, `title`, `bubble_count`, `updated_at`) |
| `POST` | `/api/boards` | Create a new board (`title`, optional `workspace_root`) |
| `GET` | `/api/board?id=<id>` | Fetch full board JSON + watched doc mtimes |
| `POST` | `/api/bubbles?board=<id>` | `upsert`, `status`, `delete`, `ack_fresh` on a bubble |
| `GET` / `PUT` | `/api/doc?board=<id>&path=<rel>` | Path-safe Markdown read/write inside `workspace_root` |
| `GET` / `PATCH` | `/api/preferences` | Read or atomically update persisted Theme Studio & workflow preferences |
| `GET` | `/api/briefing` | Morning Resume ("Where You Left Off") digest and open decisions |
| `GET` / `POST` | `/api/browser/*` | Native browser status, tabs, open, snapshot, read, click, fill, screenshot, pin |
| `GET` | `/api/events` | Real-time SSE stream (`hello`, `board`, `doc_updated`, `reload`, `boot_id`) |

---

## Contributing & License

- Contributions are welcome — see **[CONTRIBUTING.md](CONTRIBUTING.md)**.
- **License:** SpareMonitor's source code is licensed under the **[GNU General Public License v3.0 (GPL-3.0)](LICENSE)**.
- **Trademark:** The **SpareMonitor** name, monochrome logo mark, `sparemonitor.com` website, and official notarized `.dmg` builds are trademarked and copyright-reserved. Forks and modified builds must use distinct branding.
