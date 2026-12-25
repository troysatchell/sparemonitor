"""Tests for SpareMonitor's universal Automations Queue, REST API, Scheduler, and MCP tools."""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from mindboard.automations import AutomationsStore, start_automation_scheduler
from mindboard.mcp_server import TOOLS, SpareMonitorBridgeClient, dispatch_tool
from mindboard.server import make_server

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _req(port: int, token: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers = {"X-SpareMonitor-Token": token}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers=headers,
        method="POST" if data is not None else "GET",
    )
    try:
        with opener.open(req, timeout=4.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_automations_store_propose_schedule_tweak_and_due_check(tmp_path: Path) -> None:
    st = AutomationsStore(tmp_path / "automations.json")
    card = st.propose(
        {
            "id": "demo-post-1",
            "title": "Release Announcement",
            "channel": "x",
            "account": "@demo",
            "body": "Version 1.2 is live.",
            "reply": "https://example.com/release",
            "voice_mode": "off",
            "script_on_screen": "0s: Launch",
            "script_vo": "Version one point two is live today.",
            "lint": {"ok": True, "errors": [], "warnings": []},
        }
    )
    assert card["status"] == "pending_approval"
    assert card["voice_mode"] == "off"
    assert card["script_vo"].startswith("Version")

    # Schedule in the past -> detected as due immediately
    past_iso = (datetime.now(timezone.utc) - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st.update_item("demo-post-1", {"status": "scheduled", "scheduled_at": past_iso})
    assert st.due_scheduled_ids() == ["demo-post-1"]

    # Heartbeat tracking
    hb = st.heartbeat({"id": "job-1", "name": "Daily Digest", "status": "running", "step": "Scanning"})
    assert hb["status"] == "running"
    snap = st.snapshot()
    assert snap["counts"]["running"] == 1
    assert snap["counts"]["scheduled"] == 1

    # Ticker triggers callback on due scheduled item
    fired: list[str] = []
    stop_ev = threading.Event()
    start_automation_scheduler(st, stop_ev, on_execute=lambda iid: (fired.append(iid), stop_ev.set()), interval_seconds=0.05)
    deadline = time.time() + 1.5
    while not fired and time.time() < deadline:
        time.sleep(0.02)
    stop_ev.set()
    assert fired == ["demo-post-1"]


def test_automations_rest_and_mcp_roundtrip() -> None:
    # Verify all 3 new MCP tools carry complete 4-boolean annotations
    auto_tools = {t["name"]: t for t in TOOLS if t["name"].startswith("sparemonitor_automation_")}
    assert set(auto_tools.keys()) == {
        "sparemonitor_automation_propose",
        "sparemonitor_automation_status",
        "sparemonitor_automation_list",
    }
    for t in auto_tools.values():
        ann = t.get("annotations") or {}
        for k in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert isinstance(ann.get(k), bool), f"{t['name']} missing boolean annotation {k}"

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        srv, _store, _hub, _stop = make_server(
            "127.0.0.1",
            0,
            boards_dir=root / "boards",
            web_dir=WEB_DIR,
            enable_live_context=False,
        )
        port = srv.server_address[1]
        tok = srv.auth_token
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            client = SpareMonitorBridgeClient(port=port, verify_service=False)
            client._auth_token = lambda: tok  # type: ignore[method-assign]

            # 1. Propose via MCP tool
            res = dispatch_tool(
                "sparemonitor_automation_propose",
                {
                    "id": "mcp-card-1",
                    "title": "Demo Card",
                    "channel": "generic",
                    "body": "Hello from background automation.",
                    "script_on_screen": "0s: Demo",
                    "script_vo": "Spoken demo line.",
                },
                client,
            )
            assert res.get("ok") is True

            # 2. Heartbeat via MCP tool
            hb_res = dispatch_tool(
                "sparemonitor_automation_status",
                {"id": "demo-worker", "name": "Demo Worker", "status": "running", "step": "Building"},
                client,
            )
            assert hb_res.get("ok") is True

            # 3. Schedule via REST action
            future_iso = (datetime.now(timezone.utc) + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
            code, sched_res = _req(port, tok, "/api/automations/action", {"id": "mcp-card-1", "action": "schedule", "scheduled_at": future_iso})
            assert code == 200 and sched_res["item"]["status"] == "scheduled"

            # 4. Tweak via REST action & read back via MCP list(status='tweak_requested')
            code, tw_res = _req(port, tok, "/api/automations/action", {"id": "mcp-card-1", "action": "tweak", "note": "Make hook shorter"})
            assert code == 200 and tw_res["item"]["status"] == "tweak_requested"

            listed = dispatch_tool("sparemonitor_automation_list", {"status": "tweak_requested"}, client)
            assert listed.get("ok") is True
            assert len(listed["items"]) == 1
            assert listed["items"][0]["tweak_note"] == "Make hook shorter"

            # 5. Locked lint item must refuse approve_now (400)
            dispatch_tool(
                "sparemonitor_automation_propose",
                {
                    "id": "locked-card",
                    "title": "Locked Subreddit Post",
                    "channel": "reddit",
                    "body": "Test body",
                    "lint": {"ok": False, "errors": ["Karma warm-up locked (0/50)"]},
                },
                client,
            )
            code, blocked = _req(port, tok, "/api/automations/action", {"id": "locked-card", "action": "approve_now"})
            assert code == 400 and "Karma warm-up locked" in blocked["error"]
        finally:
            srv.shutdown()
            srv.server_close()


def test_automations_rail_mutual_exclusion_boundaries_and_resizability() -> None:
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

    # 1. HTML exposes exact sister resize handles (side width, bottom height, diagonal corner scale)
    assert 'id="auto-rail-resizer"' in html
    assert 'id="auto-rail-resizer-s"' in html
    assert 'id="auto-rail-resizer-se"' in html

    # 2. CSS gives Automations the same scale/compact/slim/dock/float/resizing rules as Active Threads
    assert "--rs: var(--auto-rail-scale, 1);" in css
    assert ".auto-rail.resizing" in css
    assert ".auto-rail.is-dragging-pos" in css
    assert ".auto-rail.is-dock-right" in css
    assert ".auto-rail.is-floating-pos" in css
    assert ".auto-rail.is-compact" in css
    assert ".auto-rail.is-slim" in css

    # 3. Mutual exclusion: opening Threads closes Automations, and opening Automations closes Threads
    assert "window.__smCloseAutomationsRail({ forSiblingSwitch: true });" in js
    assert "window.closeBriefRail({ forSiblingSwitch: true });" in js
    assert "window.closeBriefRail = closeBriefRail;" in js

    # 4. Unified boundary awareness: middle corridor, cold popup, native cutouts, and live layout bridge
    assert "function getActiveLeftRailState()" in js
    assert "const activeRail = getActiveLeftRailState();" in js
    assert "window.__smRailLayoutBridge =" in js
    assert "'auto-rail'," in js
    assert "function refreshAutoRailBounds(" in js
    assert "const startAutoResize =" in js
    assert "localStorage.setItem('mindboard_auto_height'" in js
    assert "localStorage.setItem('mindboard_auto_scale'" in js
    assert "saveAutoRailCustomPos(" in js


def test_automations_approval_cards_use_brand_orange_and_clean_clamp() -> None:
    css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

    # Approval cards, badge, and status dot must use SpareMonitor orange tokens instead of yellow/amber
    assert "background-color: var(--sm-orange-fill, #c9460a);" in css
    assert "background: var(--sm-orange-glow, #ff5e14);" in css
    assert ".auto-card.is-approval .auto-channel-pill" in css
    assert "[data-theme=\"dark\"][data-glass-ink=\"light\"] .auto-card.is-approval .auto-channel-pill" in css

    # Clamped copy wraps inside .auto-card-copy-inner so bottom padding never reveals a half-clipped line
    assert ".auto-card-copy.is-clamped > .auto-card-copy-inner" in css
    assert 'auto-card-copy-inner' in js


def test_natural_cadence_spaces_multiple_posts_per_account_and_pairs_qt(tmp_path: Path) -> None:
    st = AutomationsStore(tmp_path / "automations.json")
    base_now = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)

    p1 = st.propose({"id": "x-v102-main", "title": "Release", "channel": "x", "account": "@demoapp", "campaign": "rel_102", "body": "v1.0.2"})
    p2 = st.propose({"id": "x-bip-1", "title": "Clip 1", "channel": "x", "account": "@demoapp", "campaign": "bip_1", "body": "Clip 1"})
    p3 = st.propose({"id": "x-bip-2", "title": "Clip 2", "channel": "x", "account": "@demoapp", "campaign": "bip_2", "body": "Clip 2"})
    qt = st.propose({"id": "x-v102-qt", "title": "Founder QT", "channel": "x", "account": "@founder", "format": "quote_tweet", "campaign": "rel_102_qt", "body": "Shipped it"})

    # 1st post for @demoapp -> NOW (None)
    assert st.compute_natural_cadence_slot(p1, now=base_now) is None
    st.update_item("x-v102-main", {"status": "running"})

    # Quote-tweet on @founder -> +22..+32 minutes after @demoapp release
    qt_slot = st.compute_natural_cadence_slot(qt, now=base_now)
    assert qt_slot is not None
    diff_min = (qt_slot - base_now).total_seconds() / 60.0
    assert 22.0 <= diff_min <= 32.0
    st.update_item("x-v102-qt", {"status": "scheduled", "scheduled_at": qt_slot.strftime("%Y-%m-%dT%H:%M:%SZ")})

    # 2nd post for @demoapp -> at least 16h later at organic peak minute
    s2 = st.compute_natural_cadence_slot(p2, now=base_now)
    assert s2 is not None and (s2 - base_now).total_seconds() >= 16 * 3600
    st.update_item("x-bip-1", {"status": "scheduled", "scheduled_at": s2.strftime("%Y-%m-%dT%H:%M:%SZ")})

    # 3rd post for @demoapp -> at least 16h after 2nd post (never piles onto same timestamp!)
    s3 = st.compute_natural_cadence_slot(p3, now=base_now)
    assert s3 is not None and (s3 - s2).total_seconds() >= 16 * 3600


def test_rebalance_and_serialized_browser_execute_command(tmp_path: Path) -> None:
    from mindboard.automations import SerializedAutomationRunner, execute_automation_item

    st = AutomationsStore(tmp_path / "automations.json")
    same_ts = "2026-12-22T15:00:00Z"
    for iid, acct in (("x-v102-a", "@demoapp"), ("x-bip-b", "@demoapp"), ("x-bip-c", "@demoapp")):
        st.propose({"id": iid, "title": iid, "channel": "x", "account": acct, "body": f"Post {iid}", "reply": "https://example.com/?src=x"})
        st.update_item(iid, {"status": "scheduled", "scheduled_at": same_ts})

    now = datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)
    reb = st.rebalance_scheduled_cadence(now=now, start_first_now=True)
    assert reb["ok"] is True
    assert reb["immediate_ids"] == ["x-v102-a"]
    sched_times = [r["scheduled_at"] for r in reb["plan"]]
    assert len(set(sched_times)) == 3  # Zero duplicate timestamps!

    # Verify real BrowserBridge.execute_command call signature works end-to-end
    calls: list[tuple[str, str, dict]] = []

    class FakeBridge:
        def __init__(self) -> None:
            self.posted = False

        def execute_command(self, ch, act, payload, broadcast_fn, *, timeout=None):
            calls.append((ch, act, dict(payload or {})))
            if act in ("open", "navigate", "reload"):
                return {
                    "ok": True,
                    "url": str((payload or {}).get("url") or "https://x.com/compose/post"),
                    "elements": [
                        {"ref": "@e1", "tag": "a", "label": "Profile", "href": "https://x.com/demoapp"},
                        {"ref": "@e2", "tag": "textarea", "label": "What's happening?"},
                    ],
                }
            if act == "fill":
                return {"ok": True}
            if act == "snapshot":
                if self.posted:
                    return {
                        "ok": True,
                        "url": "https://x.com/home",
                        "layer_sig": "https://x.com/home|d:0:",
                        "elements": [{"ref": "@e12", "tag": "button", "label": "View"}],
                    }
                return {
                    "ok": True,
                    "url": "https://x.com/compose/post",
                    "elements": [
                        {"ref": "@e1", "tag": "a", "label": "Profile", "href": "https://x.com/demoapp"},
                        {"ref": "@e2", "tag": "textarea", "label": "What's happening?"},
                        {"ref": "@e9", "tag": "button", "label": "Post", "disabled": False},
                    ],
                }
            if act == "click":
                if (payload or {}).get("ref") == "@e9":
                    self.posted = True
                return {"ok": True, "url": "https://x.com/demoapp/status/123456"}
            return {"ok": True, "elements": []}

    stop_ev = threading.Event()
    done_ev = threading.Event()

    def _on_chg(snap):
        it = next((x for x in snap["items"] if x["id"] == "x-v102-a"), None)
        if it and it["status"] == "published":
            done_ev.set()

    runner = SerializedAutomationRunner(
        st,
        stop_ev,
        execute_fn=lambda cur: execute_automation_item(cur, browser_bridge=FakeBridge()),
        on_change=_on_chg,
    )
    assert runner.enqueue("x-v102-a") is True
    assert done_ev.wait(timeout=4.0), "Serialized runner should publish item cleanly"
    stop_ev.set()
    assert any(act == "click" and p.get("ref") == "@e9" and p.get("user_initiated") is True for _, act, p in calls)
    pub = st.get_item("x-v102-a")
    assert pub and pub["status"] == "published" and "status/123456" in pub["published_url"]


def test_fail_closed_x_account_guard_and_quote_tweet_partner_lock(tmp_path: Path) -> None:
    from mindboard.automations import execute_automation_item

    # 1. Fail-closed: X is signed into @troyschll, target is @sparemonitor, not linked -> MUST REFUSE TO POST!
    clicked_post = False

    class WrongAccountBridge:
        def execute_command(self, ch, act, payload, broadcast_fn, *, timeout=None):
            nonlocal clicked_post
            if act == "click" and (payload or {}).get("ref") == "@e99":
                clicked_post = True
            if act in ("open", "navigate", "snapshot"):
                return {
                    "ok": True,
                    "url": "https://x.com/home",
                    "elements": [
                        {"ref": "@e1", "tag": "a", "label": "Profile", "href": "https://x.com/troyschll"},
                        {"ref": "@e2", "tag": "button", "label": "Account menu"},
                        {"ref": "@e3", "tag": "a", "role": "menuitem", "label": "Add an existing account", "href": "https://x.com/i/flow/login"},
                        {"ref": "@e4", "tag": "a", "role": "menuitem", "label": "Log out @troyschll", "href": "https://x.com/logout"},
                        # Random timeline mention of @sparemonitor MUST NOT fool switcher!
                        {"ref": "@e5", "tag": "a", "role": "link", "label": "@sparemonitor", "href": "https://x.com/sparemonitor"},
                        {"ref": "@e99", "tag": "button", "label": "Post", "disabled": False},
                    ],
                }
            if act == "await_human":
                # Even if user clicks Resume without actually switching away from @troyschll -> STILL ABORTS!
                return {"ok": True, "elements": [{"ref": "@e1", "tag": "a", "label": "Profile", "href": "https://x.com/troyschll"}]}
            return {"ok": True, "elements": []}

    item = {
        "id": "x-test-wrong-acct",
        "channel": "x",
        "account": "@sparemonitor",
        "body": "SpareMonitor update",
        "lint": {"ok": True, "errors": [], "warnings": []},
    }
    res = execute_automation_item(item, browser_bridge=WrongAccountBridge())
    assert res["ok"] is False
    assert "Refused to post to wrong account" in res["error"]
    assert clicked_post is False

    # 2. Quote-tweet partner lock: due quote-tweet MUST defer if partner release post is not published yet
    st = AutomationsStore(tmp_path / "automations.json")
    now = datetime(2026, 12, 21, 21, 0, tzinfo=timezone.utc)
    st.propose({"id": "x-v102-main", "title": "Release", "channel": "x", "account": "@sparemonitor", "campaign": "x_rel_v102", "body": "v1.0.2"})
    st.update_item("x-v102-main", {"status": "scheduled", "scheduled_at": "2026-12-22T15:00:00Z"})
    st.propose({"id": "x-v102-qt", "title": "QT", "channel": "x", "account": "@troyschll", "format": "quote_tweet", "campaign": "x_rel_v102_qt", "body": "Shipped"})
    st.update_item("x-v102-qt", {"status": "scheduled", "scheduled_at": "2026-12-21T20:55:00Z"})

    assert st.due_scheduled_ids(now=now) == []
    qt_after = st.get_item("x-v102-qt")
    assert qt_after and qt_after["scheduled_at"] == "2026-12-22T15:25:00Z"
