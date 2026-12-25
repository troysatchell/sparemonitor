"""CLI for running SpareMonitor and popping live bubbles or driving the built-in browser from any agent or shell."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from mindboard.agent_connect import connect_all_agents, get_agent_connect_status, resolve_hook_script
from mindboard.agent_sync import INBOX_PATH, install_claude_hooks
from mindboard.docs_engine import scan_startup_docs
from mindboard.mcp_server import serve_stdio
from mindboard.paths import get_boards_dir, get_web_dir, read_token_file, resolve_active_server_port
from mindboard.server import make_server
from mindboard.store import BoardStore

PKG_ROOT = Path(__file__).resolve().parent.parent


def _resolve_web_dir() -> Path:
    candidates = [
        get_web_dir(),
        PKG_ROOT / "web",
        Path(sys.prefix) / "share" / "sparemonitor" / "web",
        Path("/Applications/SpareMonitor.app/Contents/Resources/runtime/web"),
        Path.home() / "Applications" / "SpareMonitor.app" / "Contents/Resources/runtime/web",
    ]
    for cand in candidates:
        if (cand / "index.html").is_file():
            return cand
    return PKG_ROOT / "web"


def _read_server_token() -> str:
    return read_token_file()


DEFAULT_BOARDS_DIR = get_boards_dir(legacy_repo_boards=PKG_ROOT / "boards")
DEFAULT_WEB_DIR = _resolve_web_dir()
DEFAULT_PORT = resolve_active_server_port(8844)


def _cmd_serve(args: argparse.Namespace) -> int:
    boards_dir = Path(args.boards_dir).expanduser().resolve()
    web_dir = _resolve_web_dir()
    server, _, _, stop_event = make_server(
        args.host, args.port, boards_dir=boards_dir, web_dir=web_dir
    )
    print(
        f"SpareMonitor live at http://{args.host}:{args.port} (boards: {boards_dir})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()
    return 0


def _cmd_boards(args: argparse.Namespace) -> int:
    store = BoardStore(Path(args.boards_dir).expanduser().resolve())
    for b in store.list_boards():
        print(f"{b['id']:20s}  {b['bubble_count']:2d} bubbles  {b['title']}")
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    root = Path(args.path).expanduser().resolve()
    docs = scan_startup_docs(root, max_docs=args.limit)
    if not docs:
        print(f"No startup .md docs found in {root}")
        return 1
    for d in docs:
        print(f"[{d.category:9s}] {d.score:5.1f}  {d.rel_path:48s}  {d.title} ({d.age_label})")
    return 0


def _cmd_install_hooks(_args: argparse.Namespace) -> int:
    hook_script = resolve_hook_script(repo_root=PKG_ROOT) or (PKG_ROOT / "scripts" / "claude_mindboard_hook.py")
    res = install_claude_hooks(hook_script)
    print(json.dumps(res))
    return 0


def _cmd_changes(args: argparse.Namespace) -> int:
    if not INBOX_PATH.is_file():
        print("No SpareMonitor edits recorded yet.")
        return 0
    lines = INBOX_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-args.limit :]
    for line in lines:
        try:
            ev = json.loads(line)
            print(f"[{ev.get('at','')}] {ev.get('rel_path','')} (+{ev.get('added',0)}/-{ev.get('removed',0)}) in {ev.get('workspace_root','')}")
        except Exception:
            continue
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    store = BoardStore(Path(args.boards_dir).expanduser().resolve())
    board_id = args.board or store.default_board_id()
    updated, added = store.sync_workspace_docs(board_id, max_docs=args.limit)
    print(json.dumps({"ok": True, "board": board_id, "added": added, "total_bubbles": len(updated["bubbles"])}))
    return 0


def _cmd_pop(args: argparse.Namespace) -> int:
    boards_dir = Path(args.boards_dir).expanduser().resolve()
    store = BoardStore(boards_dir)
    board_id = args.board or store.default_board_id()
    payload = {
        "action": "upsert",
        "parent_id": args.parent or "",
        "link_label": args.link_label or ("branch" if args.parent else ""),
        "bubble": {
            "id": args.id or "",
            "title": args.title,
            "subtitle": args.sub or "",
            "category": args.cat,
            "status": args.status,
            "size": args.size,
            "summary": args.summary or "",
            "quote": args.quote or "",
            "bullets": args.bullet or [],
            "doc_path": args.doc or "",
        },
    }
    # Write directly to disk; the running server's watcher broadcasts SSE in <400ms
    _, bid = store.mutate_bubble(board_id, payload)
    print(json.dumps({"ok": True, "board": board_id, "id": bid}))
    return 0


def _verify_sparemonitor_endpoint(opener: urllib.request.OpenerDirector, port: int) -> int | None:
    """Confirm `127.0.0.1:<port>` is SpareMonitor before transmitting auth tokens (with `server.json` fallback)."""
    if not isinstance(opener, urllib.request.OpenerDirector):
        # Unit-test double injected via mock build_opener
        return port
    candidates = [port]
    active_p = resolve_active_server_port(8844)
    if active_p not in candidates:
        candidates.append(active_p)
    for cand in candidates:
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{cand}/api/health", method="GET")
            with opener.open(req, timeout=1.2) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict) and (
                    data.get("service") == "sparemonitor" or (data.get("ok") is True and "boot_id" in data)
                ):
                    return cand
        except Exception:
            continue
    return None


def _cmd_browser(args: argparse.Namespace) -> int:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    verified_port = _verify_sparemonitor_endpoint(opener, int(args.port))
    active_port = verified_port if verified_port is not None else int(args.port)
    base = f"http://127.0.0.1:{active_port}"
    action = args.browser_action
    channel = args.channel

    def _call(path: str, payload: dict | None = None, *, timeout: float = 6.0) -> tuple[int, dict]:
        if verified_port is None:
            return 0, {"ok": False, "error": f"SpareMonitor server not running or unverified on 127.0.0.1:{active_port}"}
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers: dict[str, str] = {}
        token = _read_server_token()
        if token:
            headers["X-SpareMonitor-Token"] = token
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{base}{path}",
            data=data,
            headers=headers,
            method="POST" if data is not None else "GET",
        )
        try:
            with opener.open(req, timeout=max(2.0, float(timeout))) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                import time

                fresh_tok = _read_server_token()
                if not fresh_tok or fresh_tok == token:
                    time.sleep(0.25)
                    fresh_tok = _read_server_token()
                if fresh_tok and fresh_tok != token:
                    retry_hdrs = dict(headers)
                    retry_hdrs["X-SpareMonitor-Token"] = fresh_tok
                    retry_req = urllib.request.Request(
                        f"{base}{path}",
                        data=data,
                        headers=retry_hdrs,
                        method="POST" if data is not None else "GET",
                    )
                    try:
                        with opener.open(retry_req, timeout=max(2.0, float(timeout))) as resp2:
                            return resp2.status, json.loads(resp2.read().decode("utf-8", errors="replace"))
                    except urllib.error.HTTPError as exc2:
                        exc = exc2
                    except Exception:
                        pass
            try:
                body = json.loads(exc.read().decode("utf-8", errors="replace"))
            except Exception:
                body = {"ok": False, "error": f"HTTP {exc.code}"}
            return exc.code, body
        except Exception as exc:
            return 0, {"ok": False, "error": f"SpareMonitor server unreachable at {base}: {exc}"}

    if action == "status":
        code, res = _call(f"/api/browser/status?channel={channel}")
    elif action == "mode":
        if not args.target:
            print(json.dumps({"ok": False, "error": "Specify mode: readonly, copilot, or auto"}))
            return 1
        code, res = _call("/api/browser/mode", {"mode": args.target})
    elif action == "pin":
        code, res = _call("/api/browser/pin", {"channel": channel, "board_id": args.board})
    elif action == "open":
        if not args.target:
            print(json.dumps({"ok": False, "error": "URL required for `browser open <url>`"}))
            return 1
        payload: dict = {"channel": channel, "action": "open", "url": args.target, "workspace_root": os.getcwd()}
        if args.same_tab:
            payload["same_tab"] = True
        if getattr(args, "profile", ""):
            payload["profile"] = str(args.profile).strip()
        code, res = _call("/api/browser/act", payload, timeout=98.0)
    elif action == "navigate":
        if not args.target:
            print(json.dumps({"ok": False, "error": "URL required for `browser navigate <url>`"}))
            return 1
        code, res = _call("/api/browser/act", {"channel": channel, "action": "navigate", "url": args.target, "workspace_root": os.getcwd()}, timeout=98.0)
    elif action in ("new-tab", "new_tab"):
        payload = {"channel": channel, "action": "new_tab", "workspace_root": os.getcwd()}
        if args.target:
            payload["url"] = args.target
        if getattr(args, "profile", ""):
            payload["profile"] = str(args.profile).strip()
        code, res = _call("/api/browser/act", payload)
    elif action == "tabs":
        code, res = _call("/api/browser/act", {"channel": channel, "action": "tabs"})
        if res.get("ok") and not args.json_out:
            for t in res.get("tabs") or []:
                mark = "*" if t.get("active") else " "
                pname = str(t.get("profile_name") or "").strip()
                ptag = f"[{pname}] " if pname and str(t.get("profile_id") or "default") != "default" else ""
                print(f"{mark} {t.get('id',''):8s}  {(ptag + str(t.get('title','')))[:44]:44s}  {t.get('url','')}")
            return 0
    elif action == "profiles":
        code, res = _call("/api/browser/act", {"channel": channel, "action": "profiles"})
        if res.get("ok") and not args.json_out:
            for p in res.get("profiles") or []:
                mark = "*" if p.get("id") == res.get("active_profile_id") else " "
                print(f"{mark} {str(p.get('id','')):16s}  {str(p.get('name','')):18s}  {str(p.get('sync_summary') or '')}")
            return 0
    elif action in ("switch-tab", "switch_tab"):
        if not args.target:
            print(json.dumps({"ok": False, "error": "tab_id required for `browser switch-tab <tab_id>`"}))
            return 1
        code, res = _call("/api/browser/act", {"channel": channel, "action": "switch_tab", "tab_id": args.target})
    elif action in ("close-tab", "close_tab"):
        payload = {"channel": channel, "action": "close_tab"}
        if args.target:
            payload["tab_id"] = args.target
        code, res = _call("/api/browser/act", payload)
    elif action == "screenshot":
        payload = {"channel": channel, "action": "screenshot"}
        if args.target:
            payload["path"] = args.target
        code, res = _call("/api/browser/act", payload)
    elif action == "read":
        code, res = _call("/api/browser/act", {"channel": channel, "action": "read"})
        if res.get("ok") and not args.json_out:
            print(f"URL:   {res.get('url', '')}")
            print(f"Title: {res.get('title', '')}")
            if res.get("selection"):
                print(f"Selected: {res['selection']}\n---")
            print(res.get("markdown") or "(empty page)")
            return 0
    elif action == "snapshot":
        code, res = _call("/api/browser/act", {"channel": channel, "action": "snapshot", "limit": args.limit})
        if res.get("ok") and not args.json_out:
            print(f"[{channel.upper()}] {res.get('title', '')} — {res.get('url', '')}")
            if res.get("gate"):
                print(f"GATE: {res['gate']} (yield to human)")
            for el in res.get("elements") or []:
                lbl = el.get("label") or el.get("placeholder") or el.get("name") or el.get("href") or ""
                val = f" = {el['value']!r}" if el.get("value") else ""
                print(f"  {el.get('ref',''):5s} <{el.get('tag','')}> {lbl[:72]}{val}")
            errs = res.get("console_errors") or []
            nets = res.get("network_failures") or []
            if errs:
                print(f"Console Errors ({len(errs)}): {errs[-1].get('message','')}")
            if nets:
                last_n = nets[-1]
                print(f"Network Failures ({len(nets)}): {last_n.get('method','')} {last_n.get('status','')} {last_n.get('url','')}")
            return 0
    elif action == "errors":
        code, res = _call("/api/browser/act", {"channel": channel, "action": "snapshot", "limit": 10})
        res = {
            "ok": res.get("ok", False),
            "channel": channel,
            "url": res.get("url", ""),
            "console_errors": res.get("console_errors", []),
            "network_failures": res.get("network_failures", []),
        }
    elif action == "click":
        code, res = _call("/api/browser/act", {"channel": channel, "action": "click", "ref": args.target, "text": args.value}, timeout=98.0)
    elif action == "dblclick":
        code, res = _call("/api/browser/act", {"channel": channel, "action": "dblclick", "ref": args.target, "text": args.value}, timeout=98.0)
    elif action == "hover":
        code, res = _call("/api/browser/act", {"channel": channel, "action": "hover", "ref": args.target, "text": args.value}, timeout=98.0)
    elif action == "fill":
        code, res = _call(
            "/api/browser/act",
            {"channel": channel, "action": "fill", "ref": args.target, "value": args.value or "", "submit": args.submit},
            timeout=98.0,
        )
    elif action == "select":
        code, res = _call(
            "/api/browser/act",
            {"channel": channel, "action": "select", "ref": args.target, "value": args.value or ""},
            timeout=98.0,
        )
    elif action == "upload":
        # `sparemonitor browser upload <path> [@ref]` or `upload @ref <path>`
        t = (args.target or "").strip()
        v = (args.value or "").strip()
        if t.startswith("@") and v:
            payload = {"channel": channel, "action": "upload", "ref": t, "path": v}
        else:
            payload = {"channel": channel, "action": "upload", "path": t}
            if v:
                payload["ref" if v.startswith("@") else "selector"] = v
        code, res = _call("/api/browser/act", payload)
    elif action == "press":
        code, res = _call("/api/browser/act", {"channel": channel, "action": "press", "key": args.target or "Enter"})
    elif action == "scroll":
        to = args.target if args.target in ("top", "bottom") else ""
        dy = int(args.target) if (args.target and args.target.lstrip("-").isdigit()) else 480
        code, res = _call("/api/browser/act", {"channel": channel, "action": "scroll", "to": to, "dy": dy})
    elif action == "eval":
        code, res = _call("/api/browser/act", {"channel": channel, "action": "eval", "expression": args.target or "document.title"})
    elif action == "batch":
        raw_steps = (args.target or "").strip()
        if not raw_steps:
            print(json.dumps({"ok": False, "error": "JSON array required for `browser batch '[{\"action\":\"click\",\"ref\":\"@e1\"}]'`"}))
            return 1
        try:
            steps = json.loads(raw_steps)
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"Invalid JSON steps for batch: {exc}"}))
            return 1
        if not isinstance(steps, list):
            print(json.dumps({"ok": False, "error": "`browser batch` target must be a JSON array of step objects"}))
            return 1
        delay_ms = int(args.value) if (args.value and str(args.value).isdigit()) else 90
        code, res = _call(
            "/api/browser/act",
            {"channel": channel, "action": "batch", "steps": steps, "step_delay_ms": delay_ms},
            timeout=115.0,
        )
    elif action in ("await-human", "await_human"):
        wait_s = max(5, min(300, int(getattr(args, "timeout", 120) or 120)))
        gate = (args.value or "").strip() or "custom"
        payload = {
            "channel": channel,
            "action": "await_human",
            "reason": (args.target or "").strip(),
            "gate": gate,
            "human_timeout": wait_s,
            "timeout": wait_s,
        }
        code, res = _call("/api/browser/act", payload, timeout=float(wait_s) + 8.0)
    elif action in ("resume-human", "resume_human"):
        code, res = _call("/api/browser/human-yield", {"action": "complete", "yield_id": (args.target or "").strip()})
    elif action in ("cancel-human", "cancel_human"):
        code, res = _call("/api/browser/human-yield", {"action": "cancel", "yield_id": (args.target or "").strip()})
    else:
        code, res = _call("/api/browser/act", {"channel": channel, "action": action})

    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if (code in (200, 201) and res.get("ok")) else 1


def _cmd_mcp(args: argparse.Namespace) -> int:
    return serve_stdio(port=args.port)


def _cmd_hook(_args: argparse.Namespace) -> int:
    """Run SpareMonitor's Claude Code hook entrypoint (delegates to script or inline handler)."""
    hook_script = resolve_hook_script(repo_root=PKG_ROOT)
    if hook_script is not None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("sparemonitor_claude_hook", hook_script)
        if spec is not None and spec.loader is not None:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return int(mod.main())
    # Minimal fallback if scripts/claude_mindboard_hook.py is not present on disk
    from mindboard.agent_sync import consume_pending_edits, format_agent_notice

    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        return 0
    event_name = str(payload.get("hook_event_name") or "UserPromptSubmit")
    if event_name == "PreToolUse":
        return 0
    events = consume_pending_edits(str(payload.get("cwd") or ""), str(payload.get("session_id") or ""))
    notice = format_agent_notice(events) if events else ""
    if notice:
        out = {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": notice}}
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


def _cmd_connect_agents(args: argparse.Namespace) -> int:
    if args.status:
        res = get_agent_connect_status(repo_root=PKG_ROOT)
    else:
        res = connect_all_agents(repo_root=PKG_ROOT, dry_run=args.dry_run, uninstall=args.uninstall)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def _cmd_open(args: argparse.Namespace) -> int:
    for app_path in (Path("/Applications/SpareMonitor.app"), Path.home() / "Applications" / "SpareMonitor.app"):
        if app_path.is_dir():
            subprocess.run(["open", "-a", str(app_path)], check=False)
            return 0
    script = PKG_ROOT / "scripts" / "open_window.sh"
    if script.is_file():
        env = dict(os.environ)
        env["SPAREMONITOR_PORT"] = str(args.port)
        env["MINDBOARD_PORT"] = str(args.port)
        subprocess.run(["bash", str(script)], check=False, env=env)
        return 0
    url = f"http://127.0.0.1:{args.port}"
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        opener.open(f"{url}/api/health", timeout=1)
    except Exception:
        print(f"Start SpareMonitor first: sparemonitor serve --port {args.port}")
        return 1
    subprocess.run(["open", url], check=False)
    return 0


def _cmd_pulse(args: argparse.Namespace) -> int:
    token = (os.environ.get("SPAREMONITOR_PULSE_TOKEN") or "").strip()
    if not token:
        tok_file = Path.home() / ".mindboard" / ".pulse-token"
        if tok_file.is_file():
            token = tok_file.read_text(encoding="utf-8", errors="replace").strip()
    if not token:
        print("Missing PULSE_ADMIN_TOKEN (~/.mindboard/.pulse-token or SPAREMONITOR_PULSE_TOKEN).", file=sys.stderr)
        return 1

    base = (args.url or "https://sparemonitor.com").rstrip("/")
    if args.open_web:
        dash_url = f"{base}/pulse#token={token}"
        print(f"Founder Pulse dashboard: {base}/pulse")
        try:
            b_args = argparse.Namespace(
                action="open",
                target=dash_url,
                value="",
                timeout=120,
                channel="web",
                submit=False,
                same_tab=False,
                profile="",
                limit=90,
                board="",
                port=args.port,
                json_out=False,
            )
            return _cmd_browser(b_args)
        except Exception:
            return 0

    req = urllib.request.Request(
        f"{base}/api/pulse?days={int(args.days)}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "SpareMonitor-CLI",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        print(f"Pulse request failed: HTTP {exc.code}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Could not reach {base}/api/pulse: {exc}", file=sys.stderr)
        return 1

    if args.json_out:
        print(json.dumps(data, indent=2))
        return 0

    gh = data.get("github") or {}
    dl = data.get("downloads") or {}
    act = data.get("active") or {}
    fb = data.get("feedback") or {}
    print(f"SpareMonitor Pulse ({data.get('today', '')})")
    print(f"  Downloads : {gh.get('total_dmg_downloads', 0)} GitHub total  |  today: {dl.get('today', 0)}  7d: {dl.get('last_7d', 0)}  30d: {dl.get('last_30d', 0)}")
    print(f"  Active    : DAU {act.get('dau', 0)}  |  WAU {act.get('wau', 0)}  |  MAU {act.get('mau', 0)}  |  All-time Macs: {act.get('all_time_unique_macs', 0)}")
    print(f"  GitHub    : {gh.get('stars', 0)} stars  |  {gh.get('forks', 0)} forks  |  {gh.get('open_issues', 0)} open issues")
    print(f"  Feedback  : {fb.get('open', 0)} open / {fb.get('total', 0)} total  (ideas: {fb.get('ideas', 0)}, love: {fb.get('love', 0)}, bugs: {fb.get('bugs', 0)})")
    versions = act.get("versions_7d") or []
    if versions:
        v_str = ", ".join(f"v{r.get('app_version')}: {r.get('macs')}" for r in versions[:6])
        print(f"  Versions  : {v_str}")
    refs = dl.get("referrers") or []
    if refs:
        r_str = ", ".join(f"{r.get('referrer')} ({r.get('count')})" for r in refs[:5])
        print(f"  Referrers : {r_str}")
    open_items = [it for it in (fb.get("items") or []) if it.get("status") != "done"][:5]
    if open_items:
        print("\nLatest Open Feedback:")
        for it in open_items:
            who = f" ({it['contact']})" if it.get("contact") else ""
            snippet = " ".join(str(it.get("description") or "").split())[:110]
            print(f"  - [{it.get('kind', 'bug')}/{it.get('area', 'general')} v{it.get('app_version', '?')}]{who}: {snippet}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="sparemonitor",
        description="SpareMonitor — real-time spatial workspace & second-screen command center",
    )
    ap.add_argument("--boards-dir", default=str(DEFAULT_BOARDS_DIR))
    sub = ap.add_subparsers(dest="cmd")

    p_serve = sub.add_parser("serve", help="Run the live SpareMonitor HTTP + SSE server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_serve.set_defaults(func=_cmd_serve)

    p_open = sub.add_parser("open", help="Open SpareMonitor native macOS app")
    p_open.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_open.set_defaults(func=_cmd_open)

    p_boards = sub.add_parser("boards", help="List available boards")
    p_boards.set_defaults(func=_cmd_boards)

    p_scan = sub.add_parser("scan", help="Scan a workspace and rank its important startup .md files")
    p_scan.add_argument("path", nargs="?", default=".", help="Workspace path to scan")
    p_scan.add_argument("--limit", type=int, default=14, help="Max docs to display")
    p_scan.set_defaults(func=_cmd_scan)

    p_sync = sub.add_parser("sync", help="Auto-pop missing startup .md files onto a curated board")
    p_sync.add_argument("--board", default="", help="Board id (defaults to active default board)")
    p_sync.add_argument("--limit", type=int, default=12, help="Max docs to sync")
    p_sync.set_defaults(func=_cmd_sync)

    p_hooks = sub.add_parser("install-hooks", help="Install Claude Code terminal hooks so terminal agents see SpareMonitor edits live")
    p_hooks.set_defaults(func=_cmd_install_hooks)

    p_chg = sub.add_parser("changes", help="Show recent Markdown edits made from SpareMonitor")
    p_chg.add_argument("--limit", type=int, default=10)
    p_chg.set_defaults(func=_cmd_changes)

    p_pop = sub.add_parser("pop", help="Pop a new (or updated) bubble onto a board in real time")
    p_pop.add_argument("title", help="Bubble headline")
    p_pop.add_argument("--board", default="", help="Board id (defaults to active default board)")
    p_pop.add_argument("--id", default="", help="Optional stable bubble id (updates if exists)")
    p_pop.add_argument("--sub", default="", help="Short subtitle shown inside bubble")
    p_pop.add_argument("--cat", default="thesis", choices=["thesis", "growth", "product", "platform", "guardrail", "now", "doc"])
    p_pop.add_argument("--status", default="live", choices=["live", "locked", "next", "parked"])
    p_pop.add_argument("--size", default="md", choices=["xl", "lg", "md", "sm"])
    p_pop.add_argument("--summary", default="", help="Detailed summary shown in drawer")
    p_pop.add_argument("--quote", default="", help="Optional quote")
    p_pop.add_argument("--bullet", action="append", help="Add a bullet point (repeatable)")
    p_pop.add_argument("--doc", default="", help="Relative path to linked doc inside workspace_root")
    p_pop.add_argument("--parent", default="", help="Parent bubble id to link from")
    p_pop.add_argument("--link-label", default="", help="Label on the link thread")
    p_pop.set_defaults(func=_cmd_pop)

    p_br = sub.add_parser(
        "browser",
        help="Drive or read SpareMonitor's Unified Native Browser in <15ms (Co-Pilot ON by default across localhost and external web)",
    )
    p_br.add_argument(
        "browser_action",
        choices=[
            "status",
            "open",
            "navigate",
            "new-tab",
            "new_tab",
            "tabs",
            "profiles",
            "switch-tab",
            "switch_tab",
            "close-tab",
            "close_tab",
            "screenshot",
            "snapshot",
            "read",
            "click",
            "dblclick",
            "hover",
            "fill",
            "select",
            "upload",
            "press",
            "scroll",
            "eval",
            "batch",
            "errors",
            "reload",
            "back",
            "forward",
            "pin",
            "mode",
            "await-human",
            "await_human",
            "resume-human",
            "resume_human",
            "cancel-human",
            "cancel_human",
        ],
        help="Browser action to execute",
    )
    p_br.add_argument("target", nargs="?", default="", help="URL, tab_id, @ref (e.g. @e1), screenshot path, scroll offset, JS expression, reason, or mode")
    p_br.add_argument("value", nargs="?", default="", help="Fill text, gate type, or secondary value")
    p_br.add_argument("--timeout", type=int, default=120, help="Seconds to wait for `await-human` (default 120)")
    p_br.add_argument("--channel", "-c", default="web", choices=["web", "dev", "browser"], help="Legacy channel alias (all target the unified browser)")
    p_br.add_argument("--submit", action="store_true", help="Submit / press Enter after filling input")
    p_br.add_argument("--same-tab", dest="same_tab", action="store_true", help="For `open`, navigate the active tab instead of opening/reusing a tab")
    p_br.add_argument("--profile", default="", help="Optional isolated browser profile container ID or name for `open` / `new-tab`")
    p_br.add_argument("--limit", type=int, default=90, help="Max interactive elements in snapshot")
    p_br.add_argument("--board", default="", help="Target board id for `pin`")
    p_br.add_argument("--port", type=int, default=DEFAULT_PORT, help="SpareMonitor server port (default 8844)")
    p_br.add_argument("--json", dest="json_out", action="store_true", help="Emit raw JSON for snapshot/read/tabs")
    p_br.set_defaults(func=_cmd_browser)

    p_mcp = sub.add_parser("mcp", help="Run SpareMonitor's stdio MCP server exposing built-in browser tools to AI agents")
    p_mcp.add_argument("--port", type=int, default=DEFAULT_PORT, help="SpareMonitor server port (default 8844)")
    p_mcp.set_defaults(func=_cmd_mcp)

    p_hook = sub.add_parser("hook", help="Run SpareMonitor's Claude Code hook entrypoint over stdin/stdout")
    p_hook.set_defaults(func=_cmd_hook)

    p_conn = sub.add_parser(
        "connect-agents",
        help="Install global `sparemonitor` CLI, MCP server, browser-first rules, and hooks for Claude Code, Antigravity, Cursor, and Codex",
    )
    p_conn.add_argument("--status", action="store_true", help="Show current agent connection status without making changes")
    p_conn.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview changes without modifying files")
    p_conn.add_argument("--uninstall", action="store_true", help="Remove SpareMonitor CLI shim, MCP entries, rules, and hooks")
    p_conn.set_defaults(func=_cmd_connect_agents)

    p_pulse = sub.add_parser("pulse", help="View live SpareMonitor downloads, DAU/WAU/MAU, versions, and user feedback")
    p_pulse.add_argument("--days", type=int, default=30, help="Lookback window in days (default 30)")
    p_pulse.add_argument("--url", default="https://sparemonitor.com", help="Pulse base URL (default https://sparemonitor.com)")
    p_pulse.add_argument("--open", dest="open_web", action="store_true", help="Open the private Founder Pulse dashboard in SpareMonitor browser")
    p_pulse.add_argument("--port", type=int, default=DEFAULT_PORT, help="SpareMonitor server port (default 8844)")
    p_pulse.add_argument("--json", dest="json_out", action="store_true", help="Output raw JSON")
    p_pulse.set_defaults(func=_cmd_pulse)

    args = ap.parse_args(argv)
    if not hasattr(args, "func"):
        args.host = "127.0.0.1"
        args.port = DEFAULT_PORT
        return _cmd_serve(args)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
