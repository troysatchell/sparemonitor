# Security Policy

SpareMonitor runs 100% locally on your Mac over your Markdown files, AI coding transcripts, and a native WebKit browser. Because it touches high-trust local capabilities, security and auditability are first-class engineering requirements.

## Security Architecture

- **Loopback-Only Local Server:** The local Python server binds strictly to `127.0.0.1`. Mutating `/api/*` requests require a per-launch session token (`X-SpareMonitor-Token`) and same-origin validation.
- **Origin-Isolated Local Previews:** Local HTML previews (`/preview-file/*`) redirect to a separate loopback preview origin that exposes zero SpareMonitor control APIs.
- **Opt-In macOS Keychain Session Sync:** Chrome/Arc/Brave/Edge cookie sync runs only when you explicitly trigger it. Cookies are decrypted locally in memory using `0600` temporary copies and written only into your local `WKWebView` store — never sent over the network.
- **Browser Co-Pilot Guardrails:** Agent scripts execute inside an isolated `WKContentWorld("SpareMonitorAgent")` sandbox with a 1-click **Read-Only** lock in the browser toolbar, blocked arbitrary JS eval on external sites, and automatic human-yield on password, 2FA/OTP, CAPTCHA, and payment inputs.
- **Opt-In Accessibility Dispatch:** macOS Accessibility permission is used solely when you click **Send** to dispatch a prompt to your IDE on Screen 1. SpareMonitor never runs a keylogger or reads passwords from other applications.
- **Local Vault for Optional BYOK Keys:** Optional LLM/voice API keys are stored locally under `~/.mindboard` with `0600` file permissions and are never logged or returned in plaintext API snapshots.
- **Automated Security Gates:** Every PR and release runs the security regression suite in [`tests/test_security_gates.py`](tests/test_security_gates.py).

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report privately via one of:
1. **GitHub Private Vulnerability Reporting** (Security tab -> *Report a vulnerability*)
2. Email **team@sparemonitor.com** with `[SECURITY]` in the subject line

Include reproduction steps, affected component (`macos/`, `mindboard/`, `web/`, or MCP bridge), and potential impact. We aim to acknowledge reports within 48 hours and ship fixes promptly with credit (unless you prefer to remain anonymous).
