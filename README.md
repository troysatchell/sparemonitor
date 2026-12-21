<div align="center">

<a href="https://sparemonitor.com">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://sparemonitor.com/brand/sparemonitor-mark-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="https://sparemonitor.com/brand/sparemonitor-mark-mono.svg" />
    <img src="https://sparemonitor.com/brand/sparemonitor-mark-dark.svg" alt="SpareMonitor" width="76" height="72" />
  </picture>
</a>

# SpareMonitor

**The native macOS OS for your second screen — living repo Markdown, parallel AI agent threads, and a real WebKit MCP browser.**

<p>
  <a href="https://github.com/troysatchell/sparemonitor/actions/workflows/ci.yml"><img src="https://github.com/troysatchell/sparemonitor/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://m8ven.ai/mcp/troysatchell-sparemonitor-mdyvc2?s=readme"><img src="https://m8ven.ai/badge/mcp/troysatchell-sparemonitor-mdyvc2?v=f600f5cf2e3d21c12a528131e5721b0f" alt="M8ven Score" /></a>
  <a href="https://github.com/troysatchell/sparemonitor/releases/latest"><img src="https://img.shields.io/github/v/release/troysatchell/sparemonitor?color=111827&label=release" alt="Latest Release" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0-blue.svg" alt="License: GPL-3.0" /></a>
  <img src="https://img.shields.io/badge/macOS-13%2B%20Universal-18181b" alt="macOS 13+ Universal" />
  <img src="https://img.shields.io/badge/Python-3.10%2B%20zero%20deps-16a34a" alt="Python 3.10+ Zero Deps" />
</p>

<p>
  <a href="https://sparemonitor.com/download"><strong>Download macOS App (.dmg)</strong></a>
  &nbsp;&middot;&nbsp;
  <a href="https://sparemonitor.com">Website</a>
  &nbsp;&middot;&nbsp;
  <a href="#quickstart">Quickstart</a>
  &nbsp;&middot;&nbsp;
  <a href="#mcp-browser-co-pilot">MCP Server</a>
  &nbsp;&middot;&nbsp;
  <a href="SECURITY.md">Security</a>
  &nbsp;&middot;&nbsp;
  <a href="https://x.com/sparemonitor">@sparemonitor</a>
</p>

<br />

<a href="https://sparemonitor.com">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://sparemonitor.com/assets/plates/wall-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="https://sparemonitor.com/assets/plates/wall-light.webp" />
    <img src="https://sparemonitor.com/assets/plates/wall-dark.webp" alt="SpareMonitor running on a second screen" width="100%" />
  </picture>
</a>

</div>

---

## Why SpareMonitor?

Modern AI coding workflows scatter context across stale Notion docs, 6 terminal tabs, hidden IDE artifacts, and stray Playwright/Chrome windows. **SpareMonitor** replaces that sprawl with a single **~54 MB native macOS app** that lives full-screen on Screen 2 — reading directly from your real Git repos and local AI transcripts with **zero cloud servers, zero accounts, and zero third-party Python dependencies**.

| Capability | Typical Stack (Notion + Chrome + Computer Use) | SpareMonitor |
| :--- | :--- | :--- |
| **Docs & Specs** | Stale cloud copies disconnected from Git | **Zero-silo living `.md` files** on disk (`⌘S` live save + `<20ms` Claude Code diff sync) |
| **Parallel AI Threads** | Buried across IDE tabs & terminals | **Active Threads Shift Deck** (Ready vs. Waiting, Hot → Cold, 1-click Next Prompt Picks) |
| **Agent Browser Automation** | Hijacks your real mouse or spawns stray headless Chrome | **Built-in `WKWebView` + 120Hz Sky-Cyan Co-Pilot cursor** — Screen 1 stays 100% yours |
| **Speed per Form / Flow** | 1 screenshot + pixel guess per turn (15–30s) | **`<15ms` `@e1` semantic refs + 25-step `sparemonitor_browser_batch` (`<0.5s`)** |
| **Cloudflare / 2FA / Paywalls** | Fails with `403` or stalls in chat ping-pong | **Frosted Yellow 1-tap Human Handoff** (`sparemonitor_browser_await_human`) auto-resumes mid-turn |
| **Footprint & Dependencies** | Electron + Chrome (2–8 GB RAM) | **Native Swift + WebKit + Python stdlib (~54 MB, 0 pip deps)** |

---

## Quickstart

### 1. Download Notarized macOS App (Recommended)
Grab the Universal (`arm64` + `x86_64`), Developer ID–signed and Apple-notarized installer:

👉 **[sparemonitor.com/download](https://sparemonitor.com/download)** (or [GitHub Releases](https://github.com/troysatchell/sparemonitor/releases/latest))

### 2. Build From Source (Zero External Dependencies)
Requires macOS 13+ with Xcode Command Line Tools (`swiftc`) and Python 3.10+ (stdlib only):

```bash
git clone https://github.com/troysatchell/sparemonitor.git
cd sparemonitor

# Build & install Spotlight-searchable /Applications/SpareMonitor.app
./macos/build_app.sh

# Connect Claude Code, Antigravity, Cursor, Codex, Devin & VS Code (CLI shim, MCP, rules, hooks)
python3 -m mindboard connect-agents

# Launch via Spotlight (⌘Space → "SpareMonitor") or terminal
sparemonitor open
```

Or run the local loopback HTTP + SSE server standalone:

```bash
pip install -e .
sparemonitor serve
```

---

## Core Capabilities

- **Zero-Silo Dual-Layer Docs:** Auto-discovers startup Markdown files in your repos, renders a plain-English **Simple** brief + interactive **Horizontal Topic Tree** (`⌘F`), and saves live `⌘S` edits straight back to disk with `<20ms` unified-diff sync into Claude Code hooks.
- **120fps Spatial Whiteboard:** Every repo, doc, visual asset, and active chat lives on one continuous physics canvas organized into visual neighborhoods (zero category filter tabs; `0.0 Hz` idle at rest).
- **Active Threads Shift Deck:** Reads local Antigravity, Claude Code, Cursor, and Codex transcripts 100% on-device. Splits work into **Ready for you** and **Waiting on agent** with local `$0` Ollama summaries or optional BYOK (`0600` local vault).
- **Built-In Native Real Browser (`⌘B`):** Multi-tab macOS `WKWebView` with EasyList native AdBlock (`45,965` rules), opt-in Chrome/Arc/Brave/Edge Keychain cookie sync, `393px` iPhone 15 Pro framing with 1-click Retina clipboard screenshots, native `WKDownloadDelegate` downloads, and origin-isolated `/preview-file/*` local HTML previews.
- **1:1 Native macOS Finder Parity:** Real workspace folders are the single source of truth (`kqueue` sync heals Finder renames/moves/deletes in `<1s`, plus `⌘⇧R` / `sparemonitor_finder_reveal` anywhere).
- **Independent Dark & Light Theme Studio:** Tune palettes, presence color, and frosted liquid-glass materiality separately per mode, with 1-click Left/Right layout mirroring.

---

## MCP Browser Co-Pilot

SpareMonitor ships a zero-dependency **stdio MCP server** (`sparemonitor mcp`) declaring **19 annotated tools** (all 4 explicit boolean MCP hints: `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) backed by your live `WKWebView` on `127.0.0.1:8844`:

```json
{
  "mcpServers": {
    "sparemonitor": {
      "command": "sparemonitor",
      "args": ["mcp"]
    }
  }
}
```

> Or run `sparemonitor connect-agents` once to wire Claude Code, Cursor, Antigravity, Codex, Devin, and VS Code automatically.

### Highlights (`Co-Pilot v7`)
- **Single-Turn Batching (`sparemonitor_browser_batch`):** Execute up to 25 `fill`, `click`, `dblclick`, `hover`, `select`, `press`, `scroll`, and `upload` steps in one call while the native 120Hz CoreAnimation Sky-Cyan cursor glides across the page.
- **Hardened DOM Vision:** Traverses open Shadow DOMs and same-origin iframes on demand (leaving cross-origin frames and external page-load WebKit untouched for anti-bot stealth), fails closed on stale `@eN` refs, and stops batches safely on modal/dialog shifts.
- **Built-In Guardrails & Human Handoff:** Automatic Frosted Yellow 1-tap handoff for Cloudflare Turnstile, CAPTCHAs, login/2FA, sensitive payment/SSN/token fields, and irreversible external actions (`Place Order`, `Buy Now`, `Delete Account`, `Submit Application`) — while `localhost` stays 100% autonomous.

<details>
<summary><strong>View all 19 MCP tools &amp; CLI equivalents</strong></summary>

| MCP Tool | Purpose | Read-Only |
| :--- | :--- | :---: |
| `sparemonitor_browser_status` | Active URL, open tabs, mode (`copilot` / `readonly`), and handoff state | Yes |
| `sparemonitor_browser_open` | Open URL, `:port`, or local HTML file (preserves user tabs, auto-returns `@e1` refs) | No |
| `sparemonitor_browser_batch` | Execute 2–25 sequential actions in one fast visible Co-Pilot cursor pass | No |
| `sparemonitor_browser_snapshot` | Sub-15ms `@e1/@e2` semantic refs (Shadow DOM + same-origin iframes, paginated) | Yes |
| `sparemonitor_browser_read` | Zero-paste clean Markdown + highlighted user selection of active tab | Yes |
| `sparemonitor_browser_click` | Click, double-click (`double=true`), or hover (`hover=true`) by `@ref` / text / selector | No |
| `sparemonitor_browser_fill` | Fill `<input>`, `<textarea>`, or rich-text `contenteditable` (optional `submit=true`) | No |
| `sparemonitor_browser_select` | Select `<select>` dropdown option by `value` or visible label text | No |
| `sparemonitor_browser_upload` | Native `WKUIDelegate` file upload inside `$HOME` (no OS modal) | No |
| `sparemonitor_browser_press` | Real keyboard semantics (`Enter`, `Tab`, `Shift+Tab`, `Backspace`, `Space`, `Escape`) | No |
| `sparemonitor_browser_scroll` | Scroll to `top`, `bottom`, `@ref`, or `dy` offset | No |
| `sparemonitor_browser_navigate` | `back`, `forward`, `reload`, or in-place `url` navigation | No |
| `sparemonitor_browser_tabs` | `list`, `switch`, or `close` browser tabs | No |
| `sparemonitor_browser_errors` | Live `console.error` exceptions + HTTP 4xx/5xx fetch/XHR failures | Yes |
| `sparemonitor_browser_eval` | Evaluate JS expression on local dev origins (blocked on external sites by default) | No |
| `sparemonitor_browser_screenshot` | Capture PNG screenshot of active tab | Yes |
| `sparemonitor_browser_pin` | Pin active tab or URL onto the spatial canvas | No |
| `sparemonitor_browser_await_human` | Pop Frosted Yellow handoff bar for human verification and auto-resume mid-turn | Yes |
| `sparemonitor_finder_reveal` | Reveal exact file or open folder in native macOS Finder (`open -R`) | Yes |

```bash
sparemonitor browser open "http://127.0.0.1:3000"
sparemonitor browser batch '[{"action":"fill","ref":"@e1","value":"Ada"},{"action":"click","ref":"@e2"}]'
sparemonitor browser snapshot
sparemonitor browser read
sparemonitor browser errors
sparemonitor browser screenshot /tmp/preview.png
```

</details>

---

## Architecture

```mermaid
flowchart LR
  Agents["AI Agents (Claude Code · Cursor · Antigravity · Codex)"]
  MCP["sparemonitor mcp (stdio JSON-RPC)"]
  Server["Local Loopback Server (127.0.0.1:8844 · Python stdlib · 0600 Token)"]
  App["SpareMonitor.app (Swift / Cocoa · WKWebView + 120Hz Co-Pilot Cursor)"]
  FS["Local Git Repos (.md) · Native Finder · Local AI Transcripts"]

  Agents <--> MCP <--> Server
  Server <-->|"HTTP + SSE (/api/events)"| App
  Server <-->|"kqueue + Atomic Save"| FS
```

<details>
<summary><strong>Module map</strong></summary>

- `macos/MindboardApp.swift` — Native Swift/Cocoa shell with multi-tab `WKWebView`, 120Hz CoreAnimation `CoPilotCursorOverlayView`, `WKDownloadDelegate`, opt-in Keychain cookie sync, EasyList `WKContentRuleList`, and strict Desktop Space pinning.
- `mindboard/server.py` — Threaded Python stdlib HTTP + SSE server with live `kqueue` watching and origin-isolated `/preview-file/*` HTML sandbox.
- `mindboard/browser_bridge.py` & `mindboard/mcp_server.py` — Unified native browser coordinator (`BROWSER_AGENT_JS` `_v: 7`, `RLock` serialization, `confirm_destructive` & `await_human_handoff`) and stdio MCP server.
- `mindboard/docs_engine.py`, `mindboard/context.py`, `mindboard/store.py` — Workspace `.md` scanner, Horizontal Topic Tree parser, local transcript digest engine, and path-safe Markdown reader/writer.
- `mindboard/ai_engine.py`, `mindboard/agent_sync.py`, `mindboard/dispatch.py` — Local-first `$0` Ollama / BYOK synthesis, `<20ms` Claude Code diff hooks, and loopback-verified IDE dispatch.
- `web/` — Zero-dependency vanilla frontend (`index.html`, `styles.css`, `app.js`).

> **Internal naming note:** Public brand is **SpareMonitor** (`sparemonitor.com` · `@sparemonitor`). The internal Python package (`mindboard`), prefs directory (`~/.mindboard`), and macOS bundle identifier (`ai.mindboard.app`) remain unchanged for backwards compatibility.

</details>

---

## Security & Privacy

Everything stays on your Mac. **Zero SpareMonitor cloud servers, zero accounts, zero telemetry.**

- **Loopback & Token Isolation:** Local server binds strictly to `127.0.0.1` with a per-launch `0600` auth token (`X-SpareMonitor-Token`) on all mutations and loopback-only enforcement on local IDE CSRF calls.
- **Origin-Isolated Previews:** Untrusted local HTML files render on a separate ephemeral loopback origin without access to your main auth token.
- **Strictly Opt-In Privileges:** Chrome/Arc/Brave Keychain sync, Accessibility IDE dispatch, BYOK keys (`0600` vault), and bug reports only run when explicitly triggered by you.
- **Automated Verification:** Every release passes **203+ tests** (including security gates, MCP stdio/annotation audits, and multi-thread stress tests) on both `ubuntu-latest` and `macos-latest` CI.

Read the full security model and disclosure policy in **[SECURITY.md](SECURITY.md)** and **[sparemonitor.com/privacy.html](https://sparemonitor.com/privacy.html)**.

---

## Contributing & License

- Contributions, bug reports, and PRs are welcome — see **[CONTRIBUTING.md](CONTRIBUTING.md)**.
- **Source License:** **[GNU General Public License v3.0 (GPL-3.0)](LICENSE)**.
- **Trademark:** The **SpareMonitor** name, monochrome logo mark, `sparemonitor.com` website, and official Apple-notarized `.dmg` builds are copyright- and trademark-reserved. Forks and modified distributions must use distinct branding.
