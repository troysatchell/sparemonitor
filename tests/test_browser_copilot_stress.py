"""Automated stress & chaos test suite for SpareMonitor Browser Co-Pilot v7,
HTTP/SSE concurrency, human-yield locking, Shadow DOM/iframe performance, and security boundaries.

Run directly:
    PYTHONPATH=. python3 -m pytest tests/test_browser_copilot_stress.py -vv -s
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from mindboard import dispatch as mb_dispatch
from mindboard.browser_bridge import BROWSER_AGENT_JS, BrowserBridge
from mindboard.mcp_server import TOOLS, handle_jsonrpc_message
from mindboard.server import make_server


def _http_json(
    opener: urllib.request.OpenerDirector,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 10.0,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"X-SpareMonitor-Token": token}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"ok": False, "raw": raw}
        return exc.code, body


def test_stress_live_http_concurrency_and_human_yield_storm(tmp_path: Path) -> None:
    """Hammer a live SpareMonitor HTTP/SSE server with 12 concurrent agents, 25-step batches, and a confirm_destructive storm."""
    data_dir = tmp_path / "data"
    boards_dir = data_dir / "boards"
    boards_dir.mkdir(parents=True, exist_ok=True)
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)

    old_data_dir = os.environ.get("SPAREMONITOR_DATA_DIR")
    os.environ["SPAREMONITOR_DATA_DIR"] = str(data_dir)
    srv = None
    stop_event = None
    sse_stop = threading.Event()
    try:
        web_dir = Path(__file__).resolve().parent.parent / "web"
        srv, _store, _hub, stop_event = make_server("127.0.0.1", 0, boards_dir=boards_dir, web_dir=web_dir, enable_live_context=False)
        port = srv.server_address[1]
        token = srv.auth_token  # type: ignore[attr-defined]

        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{port}"

        # Connect a REAL HTTP SSE /events listener that drives /api/browser/cmd-result over the real loopback wire!
        cursor_events: list[dict[str, Any]] = []
        yield_events: list[dict[str, Any]] = []
        cmd_count = {"n": 0}
        stats_lock = threading.Lock()
        sse_ready = threading.Event()

        def sse_client_loop() -> None:
            sse_op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(f"{base}/api/events", headers={"X-SpareMonitor-Token": token}, method="GET")
            try:
                with sse_op.open(req, timeout=15.0) as resp:
                    sse_ready.set()
                    cur_event = ""
                    while not sse_stop.is_set():
                        raw_line = resp.readline()
                        if not raw_line:
                            break
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if line.startswith("event:"):
                            cur_event = line[6:].strip()
                        elif line.startswith("data:") and cur_event:
                            try:
                                payload = json.loads(line[5:].strip())
                            except Exception:
                                continue
                            if cur_event == "browser_cursor" and isinstance(payload, dict):
                                with stats_lock:
                                    cursor_events.append(dict(payload))
                            elif cur_event == "browser_human_yield" and isinstance(payload, dict):
                                with stats_lock:
                                    yield_events.append(dict(payload))
                            elif cur_event == "browser_cmd" and isinstance(payload, dict):
                                cid = str(payload.get("cmd_id") or "")
                                act = str(payload.get("action") or "")
                                with stats_lock:
                                    cmd_count["n"] += 1
                                base_elems = [
                                    {"ref": "@e1", "tag": "input", "type": "email", "label": "Work Email", "rect": [40, 80, 220, 34]},
                                    {"ref": "@e2", "tag": "input", "type": "text", "label": "SSN", "name": "ssn", "rect": [40, 124, 220, 34]},
                                    {"ref": "@e3", "tag": "button", "label": "Save Draft", "rect": [40, 180, 120, 36]},
                                    {"ref": "@e4", "tag": "button", "label": "Place Order", "rect": [180, 180, 140, 36]},
                                ]
                                res = {
                                    "ok": True,
                                    "action": act,
                                    "target": str(payload.get("ref") or act),
                                    "url": "https://app.example.com/form",
                                    "title": "Stress Form",
                                    "layer_sig": "https://app.example.com/form|d:0:",
                                    "rect": [40, 180, 120, 36],
                                    "point": [100, 198],
                                    "elements": base_elems,
                                }
                                def _post_res(c: str = cid, r: dict[str, Any] = res) -> None:
                                    r_op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                                    _http_json(r_op, f"{base}/api/browser/cmd-result", token, {"cmd_id": c, "result": r}, timeout=3.0)
                                threading.Thread(target=_post_res, daemon=True).start()
            except Exception:
                sse_ready.set()

        sse_thread = threading.Thread(target=sse_client_loop, daemon=True)
        sse_thread.start()
        assert sse_ready.wait(timeout=3.0)

        # Seed initial live WKWebView state via real POST /api/browser/sync
        sc_sync, _ = _http_json(
            opener,
            f"{base}/api/browser/sync",
            token,
            {
                "channel": "web",
                "open": True,
                "engine": "macos-wkwebview",
                "url": "https://app.example.com/form",
                "layer_sig": "https://app.example.com/form|d:0:",
                "elements": [
                    {"ref": "@e1", "tag": "input", "type": "email", "label": "Work Email", "rect": [40, 80, 220, 34]},
                    {"ref": "@e2", "tag": "input", "type": "text", "label": "SSN", "name": "ssn", "rect": [40, 124, 220, 34]},
                    {"ref": "@e3", "tag": "button", "label": "Save Draft", "rect": [40, 180, 120, 36]},
                    {"ref": "@e4", "tag": "button", "label": "Place Order", "rect": [180, 180, 140, 36]},
                ],
            },
        )
        assert sc_sync == 200

        # --- STRESS 1: 25-step max batch + 26-step rejection ---
        t0 = time.monotonic()
        steps_25 = [
            {"action": "fill", "ref": "@e1", "value": "alex.personal@example.com"} if i % 4 == 0
            else ({"action": "scroll", "dy": 120} if i % 4 == 1
                  else ({"action": "hover", "ref": "@e3"} if i % 4 == 2
                        else {"action": "click", "ref": "@e3"}))
            for i in range(25)
        ]
        code_25, res_25 = _http_json(
            opener,
            f"{base}/api/browser/act",
            token,
            {"channel": "web", "action": "batch", "step_delay_ms": 0, "steps": steps_25},
        )
        batch_elapsed = time.monotonic() - t0
        assert code_25 == 200 and res_25["ok"] is True
        assert res_25["steps_completed"] == 25
        assert batch_elapsed < 2.5, f"25-step batch too slow: {batch_elapsed:.2f}s"

        # Verify 26-step batch rejected cleanly
        code_26, res_26 = _http_json(
            opener,
            f"{base}/api/browser/act",
            token,
            {"channel": "web", "action": "batch", "steps": steps_25 + [{"action": "click", "ref": "@e3"}]},
        )
        assert code_26 == 400 and res_26["ok"] is False

        # Verify zero personal email leaked into external Screen-2 cursor labels
        all_cursor_labels = " | ".join(str(e.get("label") or "") for e in cursor_events)
        assert "alex.personal@example.com" not in all_cursor_labels
        assert "Type · Work Email" in all_cursor_labels

        # --- STRESS 2: 12 concurrent worker threads hammering /api/browser/act + /status ---
        t1 = time.monotonic()

        def worker(idx: int) -> tuple[int, dict[str, Any]]:
            w_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if idx % 3 == 0:
                return _http_json(w_opener, f"{base}/api/browser/status?channel=web", token)
            if idx % 3 == 1:
                return _http_json(
                    w_opener,
                    f"{base}/api/browser/act",
                    token,
                    {
                        "channel": "web",
                        "action": "batch",
                        "step_delay_ms": 0,
                        "steps": [
                            {"action": "fill", "ref": "@e1", "value": f"user{idx}@example.com"},
                            {"action": "click", "ref": "@e3"},
                        ],
                    },
                )
            return _http_json(
                w_opener,
                f"{base}/api/browser/act",
                token,
                {"channel": "web", "action": "dblclick", "ref": "@e3"},
            )

        with ThreadPoolExecutor(max_workers=12) as pool:
            futs = [pool.submit(worker, i) for i in range(24)]
            results = [f.result(timeout=15.0) for f in as_completed(futs)]
        conc_elapsed = time.monotonic() - t1
        assert len(results) == 24
        for sc, body in results:
            assert sc == 200, f"Unexpected HTTP status {sc}: {body}"
            assert body.get("ok") is True

        # --- STRESS 3: confirm_destructive hold + 8 competing agents + 20 status polls ---
        agent_a_out: dict[str, Any] = {}

        def run_destructive_agent() -> None:
            a_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            sc, body = _http_json(
                a_opener,
                f"{base}/api/browser/act",
                token,
                {"channel": "web", "action": "click", "ref": "@e4", "human_timeout": 8.0, "_poll_interval": 0.25},
                timeout=12.0,
            )
            agent_a_out["code"] = sc
            agent_a_out["body"] = body

        t_a = threading.Thread(target=run_destructive_agent, daemon=True)
        t_a.start()

        # Wait until confirm_destructive yield is live
        deadline = time.monotonic() + 3.0
        active_yid = ""
        while time.monotonic() < deadline:
            sc_st, st_body = _http_json(opener, f"{base}/api/browser/status?channel=web", token)
            assert sc_st == 200
            hy = (st_body.get("state") or {}).get("human_yield")
            if isinstance(hy, dict) and hy.get("active") and hy.get("gate") == "confirm_destructive":
                active_yid = str(hy.get("yield_id") or "")
                break
            time.sleep(0.02)
        assert active_yid, "confirm_destructive yield did not activate"

        # Fire 8 competing mutating agents + 10 status readers simultaneously while Agent A is paused
        t_storm = time.monotonic()

        def competing_call(i: int) -> tuple[int, dict[str, Any]]:
            c_op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if i < 8:
                return _http_json(
                    c_op,
                    f"{base}/api/browser/act",
                    token,
                    {"channel": "web", "action": "click", "ref": "@e3"},
                    timeout=3.0,
                )
            return _http_json(c_op, f"{base}/api/browser/status?channel=web", token, timeout=3.0)

        with ThreadPoolExecutor(max_workers=12) as pool:
            storm_res = [f.result(timeout=4.0) for f in [pool.submit(competing_call, i) for i in range(18)]]
        storm_elapsed = time.monotonic() - t_storm
        assert storm_elapsed < 1.5, f"Competing agents blocked instead of fast-failing: {storm_elapsed:.2f}s"
        for i in range(8):
            sc, b = storm_res[i]
            assert sc == 409 and b.get("status") == "busy_awaiting_human", f"Competing agent {i} got {sc}: {b}"
        for i in range(8, 18):
            sc, b = storm_res[i]
            assert sc == 200 and b.get("ok") is True

        # User clicks "Approve Action" -> Agent A immediately finishes Place Order in the same turn
        sc_ok, ok_body = _http_json(
            opener,
            f"{base}/api/browser/human-yield",
            token,
            {"action": "complete", "yield_id": active_yid, "resolution": "user_confirmed"},
        )
        assert sc_ok == 200 and ok_body.get("ok") is True
        t_a.join(timeout=4.0)
        assert not t_a.is_alive()
        assert agent_a_out.get("code") == 200 and agent_a_out.get("body", {}).get("ok") is True

        print(
            f"\n[STRESS HTTP] 25-step batch={batch_elapsed*1000:.0f}ms | "
            f"24-req 12-thread burst={conc_elapsed*1000:.0f}ms | "
            f"18-req yield storm={storm_elapsed*1000:.0f}ms | "
            f"total cmds={cmd_count['n']} | cursor events={len(cursor_events)}"
        )
    finally:
        sse_stop.set()
        if stop_event is not None:
            stop_event.set()
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        if old_data_dir is None:
            os.environ.pop("SPAREMONITOR_DATA_DIR", None)
        else:
            os.environ["SPAREMONITOR_DATA_DIR"] = old_data_dir


def test_stress_heavy_dom_shadow_iframes_and_stale_chaos_in_node() -> None:
    """Benchmark BROWSER_AGENT_JS v7 across 450 elements (nested Shadow DOM, same-origin & cross-origin iframes) + 50 rapid ops."""
    node_bin = shutil.which("node")
    assert node_bin, "node is required to run JS engine stress benchmark"

    harness = r"""
const fs = require('fs');
const { performance } = require('perf_hooks');
const agentSrc = fs.readFileSync(process.env.AGENT_JS_PATH, 'utf8');

function makeEl(tag, props = {}) {
  const attrs = Object.assign({}, props.attrs || {});
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    id: attrs.id || '',
    type: attrs.type || '',
    value: props.value || '',
    innerText: props.text || '',
    textContent: props.text || '',
    disabled: false,
    hidden: false,
    isConnected: true,
    isContentEditable: Boolean(props.contentEditable),
    shadowRoot: props.shadowRoot || null,
    _contentDocument: props.contentDocument || null,
    _throwCrossOrigin: Boolean(props.throwCrossOrigin),
    options: props.options || null,
    _rect: props.rect || { left: 10, top: 20, width: 100, height: 30 },
    get contentDocument() {
      if (this._throwCrossOrigin) {
        const err = new Error('Blocked a frame with origin from accessing a cross-origin frame.');
        err.name = 'SecurityError';
        throw err;
      }
      return this._contentDocument;
    },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
    getBoundingClientRect() { return this._rect; },
    scrollIntoView() {},
    focus() { global.document.activeElement = this; },
    click() { this._clicked = (this._clicked || 0) + 1; },
    dispatchEvent() { return true; },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) { return (props.children || []).filter(c => matchSimple(c, sel)); },
    getRootNode() { return global.document; }
  };
  return el;
}

function matchSimple(el, sel) {
  if (!el || el.nodeType !== 1) return false;
  if (sel === '*') return true;
  if (sel.startsWith('[data-mb-ref="')) {
    return el.getAttribute('data-mb-ref') === sel.slice(14, -2);
  }
  const t = el.tagName.toLowerCase();
  for (const raw of sel.split(',')) {
    const p = raw.trim();
    if (p === t) return true;
    if (p.startsWith(t + ':not(')) return !el.disabled;
    if (p === 'a[href]' && t === 'a' && el.getAttribute('href')) return true;
    if (p === '[contenteditable="true"]' && el.isContentEditable) return true;
    if (p === '[role="dialog"]' && el.getAttribute('role') === 'dialog') return true;
    if (p === 'iframe[src*="datadome"]' && t === 'iframe' && String(el.getAttribute('src') || '').includes('datadome')) return true;
  }
  return false;
}

const docChildren = [];
// 1. 380 light-DOM interactive controls
for (let i = 0; i < 380; i++) {
  docChildren.push(makeEl(i % 3 === 0 ? 'button' : 'input', {
    text: i % 3 === 0 ? `Row Action ${i}` : '',
    attrs: i % 3 === 0 ? {} : { type: 'text', 'aria-label': `Field ${i}` },
    value: i % 3 === 0 ? '' : `val-${i}`,
    rect: { left: 20, top: 40 + i * 38, width: 160, height: 32 }
  }));
}

// 2. 40 elements inside 3-level nested open Shadow DOM
const lvl3Btns = [];
for (let i = 0; i < 40; i++) {
  lvl3Btns.push(makeEl('button', { text: `Shadow Btn ${i}`, rect: { left: 30, top: 50 + i * 24, width: 120, height: 22 } }));
}
const lvl2Host = makeEl('div', { shadowRoot: { querySelectorAll: s => lvl3Btns.filter(c => matchSimple(c, s)) } });
const lvl1Host = makeEl('div', { shadowRoot: { querySelectorAll: s => [lvl2Host].filter(c => matchSimple(c, s)) } });
docChildren.push(lvl1Host);

// 3. 30 elements inside same-origin iframe (including sensitive SSN + routing + token + rich-text editor)
const iframeEls = [
  makeEl('input', { attrs: { type: 'text', name: 'routing_number', 'aria-label': 'Routing Number' }, value: '021000021', rect: { left: 10, top: 10, width: 120, height: 28 } }),
  makeEl('input', { attrs: { type: 'text', name: 'access_token', 'aria-label': 'Access Token' }, value: 'tok_live_999', rect: { left: 10, top: 48, width: 120, height: 28 } }),
  makeEl('div', { contentEditable: true, attrs: { 'aria-label': 'Composer' }, text: 'Old draft', rect: { left: 10, top: 90, width: 300, height: 80 } }),
];
for (let i = 0; i < 27; i++) {
  iframeEls.push(makeEl('button', { text: `Iframe Btn ${i}`, rect: { left: 10, top: 180 + i * 30, width: 120, height: 26 } }));
}
docChildren.push(makeEl('iframe', {
  rect: { left: 250, top: 120, width: 500, height: 600 },
  contentDocument: { documentElement: {}, querySelectorAll: s => iframeEls.filter(c => matchSimple(c, s)) }
}));

// 4. Cross-origin iframe throwing SecurityError (must never crash!)
docChildren.push(makeEl('iframe', {
  attrs: { src: 'https://js.stripe.com/v3/elements-inner-card.html' },
  rect: { left: 10, top: 700, width: 320, height: 60 },
  throwCrossOrigin: true
}));

global.Event = class { constructor(t, o) { this.type = t; Object.assign(this, o); } };
global.InputEvent = global.Event;
global.MouseEvent = global.Event;
global.PointerEvent = global.Event;
global.KeyboardEvent = global.Event;
global.CSS = { escape: s => s };
global.location = { href: 'https://saas.example.com/app', hostname: 'saas.example.com' };
global.document = {
  title: 'Heavy SaaS',
  body: { innerText: 'Heavy SaaS' },
  activeElement: null,
  querySelectorAll(sel) { return docChildren.filter(c => matchSimple(c, sel)); },
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
  getElementById() { return null; },
  dispatchEvent() { return true; }
};
global.window = Object.assign(global, {
  innerWidth: 1280,
  innerHeight: 800,
  scrollY: 0,
  HTMLInputElement: { prototype: {} },
  HTMLTextAreaElement: { prototype: {} },
  getComputedStyle() { return { display: 'block', visibility: 'visible', opacity: '1' }; },
  getSelection() { return { toString: () => '', removeAllRanges() {}, addRange() {} }; },
  addEventListener() {}
});

eval(agentSrc);

const tStart = performance.now();
const s0 = window.__mbAgent.act({ action: 'snapshot', limit: 90, offset: 0 });
const s1 = window.__mbAgent.act({ action: 'snapshot', limit: 90, offset: 90 });
const vpSnap = window.__mbAgent.act({ action: 'snapshot', limit: 120, viewport_only: true });
const sAll = window.__mbAgent.act({ action: 'snapshot', limit: 200, offset: 300 });

// Run 50 mixed rapid actions
for (let k = 0; k < 20; k++) {
  window.__mbAgent.act({ action: 'hover', ref: '@e1', _no_auto_snapshot: true });
  window.__mbAgent.act({ action: 'click', ref: '@e1', _no_auto_snapshot: true });
}
const comp = sAll.elements.find(e => e.label === 'Composer');
const fillRes = window.__mbAgent.act({ action: 'fill', ref: comp.ref, value: 'New rich text', _no_auto_snapshot: true });
const tabRes = window.__mbAgent.act({ action: 'press', key: 'Tab', _no_auto_snapshot: true });
const escRes = window.__mbAgent.act({ action: 'press', key: 'Escape', _no_auto_snapshot: true });

// Disconnect 5 elements and verify every single one fails closed with stale_ref
let staleFailures = 0;
for (let k = 0; k < 5; k++) {
  const fresh = window.__mbAgent.act({ action: 'snapshot', limit: 20 });
  docChildren[0].isConnected = false;
  const r = window.__mbAgent.act({ action: 'click', ref: fresh.elements[0].ref });
  if (r.ok === false && r.status === 'stale_ref') staleFailures++;
  docChildren[0].isConnected = true;
}
const elapsedMs = performance.now() - tStart;

const routingEl = sAll.elements.find(e => e.label === 'Routing Number');
const tokenEl = sAll.elements.find(e => e.label === 'Access Token');

console.log(JSON.stringify({
  elapsedMs: Math.round(elapsedMs * 10) / 10,
  totalElements: s0.total_elements,
  page0Len: s0.elements.length,
  page0HasMore: s0.has_more,
  page1FirstRef: s1.elements[0].ref,
  vpCount: vpSnap.elements.length,
  routingMasked: routingEl ? routingEl.value : 'MISSING',
  routingRect: routingEl ? routingEl.rect : null,
  tokenMasked: tokenEl ? tokenEl.value : 'MISSING',
  composerFillOk: fillRes.ok && iframeEls[2].textContent === 'New rich text',
  tabOk: tabRes.ok,
  escOk: escRes.ok,
  staleFailures
}));
"""
    js_file = Path(__file__).resolve().parent / "_tmp_stress_v7.js"
    try:
        js_file.write_text(BROWSER_AGENT_JS, encoding="utf-8")
        proc = subprocess.run(
            [node_bin, "-e", harness],
            env={**os.environ, "AGENT_JS_PATH": str(js_file)},
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout.strip())
        assert out["totalElements"] == 450
        assert out["page0Len"] == 90 and out["page0HasMore"] is True
        assert out["page1FirstRef"] == "@e91"
        assert 0 < out["vpCount"] < 450
        assert out["routingMasked"] == "••••••"
        assert out["tokenMasked"] == "••••••"
        assert out["routingRect"] == [260, 130, 120, 28]
        assert out["composerFillOk"] is True
        assert out["tabOk"] is True and out["escOk"] is True
        assert out["staleFailures"] == 5
        assert out["elapsedMs"] < 1500.0, f"Heavy DOM JS stress took too long: {out['elapsedMs']}ms"
        print(
            f"\n[STRESS JS v7] 450-node DOM (Shadow+Iframe+CrossOrigin) + 50 ops = {out['elapsedMs']}ms | "
            f"viewport slice={out['vpCount']}/450 | stale_ref catches={out['staleFailures']}/5"
        )
    finally:
        js_file.unlink(missing_ok=True)


def test_stress_adversarial_csrf_and_parallel_mcp_dispatch() -> None:
    """Fuzz ANTIGRAVITY_LS_ADDRESS loopback validation and hammer all 19 MCP tools across 8 parallel threads."""
    adversarial_hosts = [
        "",
        "evil.com:42100",
        "127.0.0.1.evil.com:42100",
        "localhost.evil.com:42100",
        "127.0.0.1@evil.com:42100",
        "http://127.0.0.1:42100",
        "127.0.0.1:42100/steal",
        "127.0.0.1:42100?x=1",
        "127.0.0.1:42100#frag",
        "0.0.0.0:42100",
        "169.254.169.254:80",
        "127.0.0.1:80",
        "127.0.0.1:70000",
        "127.0.0.1:abc",
        "[::1]:42100/bad",
        "[fe80::1]:42100",
    ]
    for bad in adversarial_hosts:
        assert mb_dispatch._parse_local_antigravity_port(bad) is None, f"Failed to reject {bad!r}"

    # Parallel MCP JSON-RPC dispatch storm across all 19 tools (190 total calls across 8 threads)
    class _ThreadSafeStub:
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self.count = 0

        def call(self, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
            with self._lock:
                self.count += 1
            return 200, {"ok": True, "path": path, "elements": [{"ref": "@e1", "label": "OK"}]}

    stub = _ThreadSafeStub()
    sample_args: dict[str, dict[str, Any]] = {
        "sparemonitor_browser_status": {},
        "sparemonitor_browser_open": {"url": "http://127.0.0.1:3000"},
        "sparemonitor_browser_tabs": {"action": "list"},
        "sparemonitor_browser_read": {"max_chars": 1000},
        "sparemonitor_browser_snapshot": {"limit": 50},
        "sparemonitor_browser_click": {"ref": "@e1"},
        "sparemonitor_browser_fill": {"ref": "@e1", "value": "hi"},
        "sparemonitor_browser_select": {"ref": "@e1", "value": "US"},
        "sparemonitor_browser_batch": {"steps": [{"action": "click", "ref": "@e1"}]},
        "sparemonitor_browser_upload": {"path": str(Path(__file__).resolve())},
        "sparemonitor_browser_press": {"key": "Tab"},
        "sparemonitor_browser_scroll": {"dy": 200},
        "sparemonitor_browser_eval": {"expression": "1+1"},
        "sparemonitor_browser_errors": {},
        "sparemonitor_browser_navigate": {"action": "reload"},
        "sparemonitor_browser_screenshot": {},
        "sparemonitor_browser_pin": {"title": "Home"},
        "sparemonitor_browser_await_human": {"reason": "Check", "gate": "custom", "timeout_seconds": 10},
        "sparemonitor_finder_reveal": {"path": "README.md"},
        "sparemonitor_automation_propose": {"title": "Test draft", "body": "Body text", "target": "@demo"},
        "sparemonitor_automation_status": {"automation_id": "auto-demo", "status": "ok", "summary": "Ready"},
        "sparemonitor_automation_list": {"status": "pending"},
    }
    assert set(sample_args.keys()) == {t["name"] for t in TOOLS}

    def run_round(r: int) -> int:
        ok_n = 0
        for idx, (tname, targs) in enumerate(sample_args.items()):
            resp = handle_jsonrpc_message(
                {"jsonrpc": "2.0", "id": r * 100 + idx, "method": "tools/call", "params": {"name": tname, "arguments": targs}},
                stub,  # type: ignore[arg-type]
            )
            assert resp is not None and resp["result"]["isError"] is False
            ok_n += 1
        return ok_n

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=8) as pool:
        totals = [f.result(timeout=10.0) for f in [pool.submit(run_round, r) for r in range(10)]]
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    expected_calls = len(sample_args) * 10
    assert sum(totals) == expected_calls
    assert stub.count == expected_calls
    print(f"\n[STRESS MCP] {expected_calls} parallel JSON-RPC tool calls ({len(sample_args)} tools × 10 rounds, 8 threads) = {elapsed_ms:.1f}ms")
