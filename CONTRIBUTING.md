# Contributing to SpareMonitor

Thank you for helping make SpareMonitor better. SpareMonitor is licensed under the **GNU General Public License v3.0 (`GPL-3.0`)**.

## Development Setup

SpareMonitor uses **zero third-party Python dependencies** (Python 3.10+ stdlib) + vanilla HTML/CSS/JS + a native Swift/Cocoa macOS shell (`macos/MindboardApp.swift`).

```bash
# 1. Install editable CLI locally
pip install -e .

# 2. Run the full test & security gate suite
pytest -q

# 3. Syntax-check backend & frontend
python3 -m py_compile mindboard/*.py
node --check web/app.js

# 4. Run the local server (auto-reloads web/* changes)
sparemonitor serve

# 5. Build the native macOS app (/Applications/SpareMonitor.app)
./macos/build_app.sh
```

## Great Areas for Contributions

- **Editor & Agent Transcript Parsers:** Adding or updating local transcript/session readers for emerging AI coding tools (`mindboard/context.py`, `mindboard/agent_connect.py`).
- **Browser Bridge & MCP Tools:** Improving `@e1` semantic DOM snapshot fidelity, accessibility selectors, and guardrails (`mindboard/browser_bridge.py`, `mindboard/mcp_server.py`).
- **Canvas Physics & Accessibility:** Performance, keyboard navigation, reduced-motion fidelity, and screen-reader support (`web/`).
- **Security Hardening:** Additional regression cases in `tests/test_security_gates.py`.

## Pull Request Checklist

1. Keep changes focused and dependency-free (Python stdlib only in `mindboard/`).
2. Add or update unit tests in `tests/` covering your change.
3. Ensure `pytest -q`, `python3 -m py_compile mindboard/*.py`, and `node --check web/app.js` all pass cleanly.
4. Never commit personal paths (`/Users/<name>`), API keys, local `.mindboard-*.json` state, or screen recordings.

## License & Brand

By submitting a pull request, you agree that your contributions are licensed under the **GPL-3.0** license in [`LICENSE`](LICENSE). The **SpareMonitor** name, logo mark, and `sparemonitor.com` brand assets remain trademarked and copyright-reserved.
