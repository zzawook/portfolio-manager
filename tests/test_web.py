import shutil
import time
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rebalancer.llm import Reply, ToolCall
from rebalancer.server import App, create_app

ROOT = Path(__file__).resolve().parents[1]


class ScriptedProvider:
    name = "scripted"
    label = "Test"
    model = "test-model"

    def __init__(self, *steps):
        self.steps = list(steps)

    def complete(self, system, history, tools):
        return self.steps.pop(0)


@pytest.fixture
def project(tmp_path):
    for name in ("config.yaml", "portfolio.yaml"):
        shutil.copy(ROOT / name, tmp_path / name)
    shutil.copytree(ROOT / "examples", tmp_path / "examples")
    return tmp_path


def client_for(project, example="month14.yaml", provider=None, today=date(2028, 2, 3)):
    ctx = App(project / "config.yaml", mock_file=str(project / "examples" / example), today=today, provider=provider)
    client = TestClient(create_app(ctx, {"testserver"}))
    client.headers.update({"X-Session-Token": ctx.token})
    return ctx, client


def wait_job(client, job_id, *statuses):
    for _ in range(300):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in statuses:
            return job
        time.sleep(0.01)
    raise AssertionError(job["status"])


def test_api_needs_the_session_token(project):
    ctx, client = client_for(project)
    assert client.get("/api/state").status_code == 200
    bare = TestClient(create_app(ctx, {"testserver"}))
    assert bare.get("/api/state").status_code == 403
    assert bare.get("/api/state", headers={"X-Session-Token": "wrong"}).status_code == 403


def test_unexpected_host_is_refused(project):
    ctx, _ = client_for(project)
    other = TestClient(create_app(ctx, {"127.0.0.1:8765"}))
    assert other.get("/").status_code == 403  # e.g. a DNS-rebinding page
    assert other.get("/api/state", headers={"X-Session-Token": ctx.token}).status_code == 403


def test_page_carries_the_token_and_refuses_framing(project):
    ctx, client = client_for(project)
    page = client.get("/")
    assert page.status_code == 200 and ctx.token in page.text
    assert page.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/../config.yaml").status_code == 404


def test_holdings_and_state(project):
    _, client = client_for(project)
    state = client.get("/api/state").json()
    assert state["broker"]["label"] == "모의 계좌"
    assert state["draft"]["dirty"] is False and state["chat"]["enabled"] is False
    holdings = client.get("/api/holdings").json()
    assert holdings["total"] == pytest.approx(43200)
    assert {p["symbol"] for p in holdings["positions"]} == {"VWRA", "AGGU", "IGLN", "SMH", "ZAPP", "WDGF"}


def test_draft_edit_conflict_and_save(project):
    _, client = client_for(project)
    draft = client.get("/api/state").json()["draft"]
    portfolio = draft["portfolio"]
    portfolio["allocations"][0]["target"] = 45  # VWRA 45, sum 105
    view = client.put("/api/draft", json={"version": draft["version"], "portfolio": portfolio}).json()
    assert view["dirty"] and any("합계" in p for p in view["problems"])
    assert client.post("/api/draft/save").status_code == 400  # not while the sum is off
    stale = client.put("/api/draft", json={"version": draft["version"], "portfolio": portfolio})
    assert stale.status_code == 409 and "draft" in stale.json()

    portfolio["allocations"][1]["target"] = 10  # AGGU 15 -> 10, back to 100
    view = client.put("/api/draft", json={"version": view["version"], "portfolio": portfolio}).json()
    assert view["problems"] == []
    saved = client.post("/api/draft/save").json()
    assert saved["draft"]["dirty"] is False
    assert "target: 45" in (project / "portfolio.yaml").read_text(encoding="utf-8")
    assert list((project / "history").glob("portfolio-*.yaml"))


def test_contribution_flow_and_monthly_lock(project):
    ctx, client = client_for(project, "month01.yaml", today=date(2027, 1, 5))
    plan = client.post("/api/plan", json={}).json()
    assert plan["mode"] == "contribution" and plan["orders"] and plan["fee_total"] > 0
    job = client.post("/api/orders", json={"plan_id": plan["id"]}).json()
    job = wait_job(client, job["id"], "done")
    assert job["submitted"] == len(plan["orders"])
    assert client.post("/api/orders", json={"plan_id": plan["id"]}).status_code == 409  # used

    again = client.post("/api/plan", json={}).json()
    assert again["month"]["executed_at"]
    blocked = client.post("/api/orders", json={"plan_id": again["id"]})
    assert blocked.status_code == 409 and "이미 주문했어요" in blocked.json()["detail"]


def test_two_step_rebalance_over_http(project):
    _, client = client_for(project)
    plan = client.post("/api/plan", json={}).json()
    assert plan["two_step"] and plan["send_count"] == 1
    job = client.post("/api/orders", json={"plan_id": plan["id"]}).json()
    job = wait_job(client, job["id"], "sells_done")
    job = client.post(f"/api/jobs/{job['id']}/buy-plan").json()
    assert job["status"] == "buy_plan_ready" and job["buy_plan"]["orders"]
    job = client.post(f"/api/jobs/{job['id']}/buys").json()
    job = wait_job(client, job["id"], "done")
    assert job["submitted"] > 1


def test_plan_with_unsaved_draft_saves_it_when_sent(project):
    _, client = client_for(project, "month01.yaml", today=date(2027, 1, 5))
    draft = client.get("/api/state").json()["draft"]
    portfolio = draft["portfolio"]
    portfolio["allocations"][0]["target"] = 45
    portfolio["allocations"][1]["target"] = 10
    client.put("/api/draft", json={"version": draft["version"], "portfolio": portfolio})
    plan = client.post("/api/plan", json={}).json()
    assert plan["dirty"] is True
    job = client.post("/api/orders", json={"plan_id": plan["id"]}).json()
    wait_job(client, job["id"], "done")
    assert "target: 45" in (project / "portfolio.yaml").read_text(encoding="utf-8")


def test_plan_goes_stale_when_the_draft_changes(project):
    _, client = client_for(project, "month01.yaml", today=date(2027, 1, 5))
    draft = client.get("/api/state").json()["draft"]
    portfolio = draft["portfolio"]
    portfolio["allocations"][0]["target"] = 45
    portfolio["allocations"][1]["target"] = 10
    view = client.put("/api/draft", json={"version": draft["version"], "portfolio": portfolio}).json()
    plan = client.post("/api/plan", json={}).json()
    portfolio["allocations"][1]["target"] = 9
    portfolio["allocations"][2]["target"] = 11
    client.put("/api/draft", json={"version": view["version"], "portfolio": portfolio})
    stale = client.post("/api/orders", json={"plan_id": plan["id"]})
    assert stale.status_code == 409 and "다시 계산" in stale.json()["detail"]


def test_broken_draft_cannot_be_planned(project):
    _, client = client_for(project)
    draft = client.get("/api/state").json()["draft"]
    portfolio = draft["portfolio"]
    portfolio["allocations"][0]["target"] = 50
    client.put("/api/draft", json={"version": draft["version"], "portfolio": portfolio})
    res = client.post("/api/plan", json={})
    assert res.status_code == 400 and res.json()["problems"]


def test_chat_is_off_without_a_provider(project):
    _, client = client_for(project)
    res = client.post("/api/chat", json={"message": "안녕"})
    assert res.status_code == 503


def test_chat_changes_only_the_draft(project):
    provider = ScriptedProvider(
        Reply("", [ToolCall("a", "set_allocation", {"sleeve": "core", "symbol": "VWRA", "target": 45}),
                   ToolCall("b", "set_allocation", {"sleeve": "core", "symbol": "AGGU", "target": 10})]),
        Reply("VWRA 45%, AGGU 10%로 바꿨어요."),
    )
    ctx, client = client_for(project, provider=provider)
    res = client.post("/api/chat", json={"message": "VWRA 늘리고 채권 줄여 줘"}).json()
    assert res["ok"] and len(res["changes"]) == 2
    assert res["draft"]["dirty"] and res["chat"]["transcript"][-1]["role"] == "assistant"
    assert ctx.mock.submitted == []  # no order without the button
    assert client.get("/api/jobs/current").json()["job"] is None
    assert client.post("/api/chat/reset").json()["transcript"] == []


def test_contract_search_needs_ibkr(project):
    _, client = client_for(project)
    res = client.get("/api/contracts", params={"symbol": "VWRA"})
    assert res.status_code == 400 and "모의 계좌" in res.json()["detail"]


# IBKR mode with a fake Gateway ------------------------------------------------------


class FakeGateway:
    account_id = "DU123"

    def live_orders(self):
        return getattr(self, "open_orders", [])

    def tick_rules(self, conid):
        return [(0.0, 0.0001), (50.0, 0.01), (100.0, 0.02), (200.0, 0.05)]

    def __init__(self):
        self.orders = []
        self.replies = []
        self.positions_data = [{"conid": 101, "position": 10, "contractDesc": "VWRA"}]

    def auth_status(self):
        return {"authenticated": True, "connected": True}

    def iserver_accounts(self):
        return {"accounts": ["DU123"]}

    def portfolio_accounts(self):
        return [{"id": "DU123"}]

    def positions(self):
        return self.positions_data

    def ledger(self):
        return {"USD": {"cashbalance": 3000.0}}

    def snapshot(self, conids):
        from rebalancer.models import Quote

        prices = {101: 190, 102: 5.85, 103: 95, 104: 65, 105: 26, 106: 11.5}
        return {c: Quote(bid=prices[c] - 0.1, ask=prices[c] + 0.1, last=prices[c]) for c in conids}

    def search_stock(self, symbol):
        return {symbol: [{"name": symbol, "contracts": [{"conid": 999, "exchange": "LSEETF"}]}]}

    def contract_info(self, conid):
        return {"currency": "USD"}

    def place_order(self, body):
        self.orders.append(body)
        return [{"id": f"r{len(self.orders)}", "message": ["Price exceeds the 3% constraint."]}]

    def reply(self, reply_id, confirmed):
        self.replies.append((reply_id, confirmed))
        return [{"order_id": f"o{len(self.replies)}", "order_status": "Submitted"}] if confirmed else {}


def test_ibkr_flow_with_conid_lookup_and_warning_approval(project, monkeypatch):
    monkeypatch.setenv("IBKR_ACCOUNT_ID", "DU123")
    gateway = FakeGateway()
    ctx = App(project / "config.yaml", broker_kind="ibkr", today=date(2027, 1, 5), gateway=gateway)
    client = TestClient(create_app(ctx, {"testserver"}))
    client.headers.update({"X-Session-Token": ctx.token})

    assert client.get("/api/state").json()["broker"]["label"] == "IBKR 모의계좌"
    res = client.get("/api/holdings")
    assert res.status_code == 400 and set(res.json()["missing_conids"]) == {"VWRA", "AGGU", "IGLN", "SMH", "ZAPP", "WDGF"}
    found = client.get("/api/contracts", params={"symbol": "VWRA"}).json()["candidates"]
    assert found == [{"conid": 999, "exchange": "LSEETF", "currency": "USD", "name": "VWRA", "recommended": True}]

    draft = client.get("/api/state").json()["draft"]
    portfolio = draft["portfolio"]
    for i, inst in enumerate(portfolio["instruments"]):
        inst["conid"] = 101 + i
    client.put("/api/draft", json={"version": draft["version"], "portfolio": portfolio})
    assert client.post("/api/draft/save").status_code == 200
    holdings = client.get("/api/holdings", params={"refresh": True}).json()
    assert holdings["positions"][0]["symbol"] == "VWRA" and holdings["cash"] == 3000

    plan = client.post("/api/plan", json={}).json()
    job = client.post("/api/orders", json={"plan_id": plan["id"]}).json()
    job = wait_job(client, job["id"], "question")
    assert job["question"]["messages"] == ["Price exceeds the 3% constraint."]
    assert gateway.replies == []  # waits for the person
    seen = {job["question"]["id"]}
    client.post(f"/api/jobs/{job['id']}/answer", json={"question_id": job["question"]["id"], "approve": True})
    deadline = time.time() + 5
    while time.time() < deadline:  # decline every later warning, once each
        job = client.get(f"/api/jobs/{job['id']}").json()
        if job["status"] == "done":
            break
        q = job.get("question")
        if q and q["id"] not in seen:
            seen.add(q["id"])
            client.post(f"/api/jobs/{job['id']}/answer", json={"question_id": q["id"], "approve": False})
        time.sleep(0.01)
    assert job["status"] == "done"
    statuses = [o["status"] for o in job["orders"]]
    assert statuses[0] == "submitted" and set(statuses[1:]) == {"declined"}
    assert gateway.replies[0] == ("r1", True) and all(c is False for _, c in gateway.replies[1:])
    assert gateway.orders[0]["orderType"] == "LMT" and gateway.orders[0]["tif"] == "DAY"


def test_port_free_ignores_connections_left_from_a_previous_run():
    import socket

    from rebalancer.server import _port_free

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]
    assert not _port_free(port)  # something is listening: really in use
    client = socket.create_connection(("127.0.0.1", port))
    conn, _ = srv.accept()
    conn.close()  # the old server closes first while the client (a tunnel) stays connected
    srv.close()
    try:
        assert _port_free(port)  # only a leftover connection remains: free to start again
    finally:
        client.close()



def test_order_history_shows_runs_and_fills(project):
    ctx, client = client_for(project, example="month01.yaml", today=date(2027, 1, 5))
    plan = client.post("/api/plan", json={}).json()
    client.post("/api/orders", json={"plan_id": plan["id"]})
    for _ in range(300):
        job = client.get("/api/jobs/current").json()
        if job and job.get("status") in ("done", "finished", "completed", "question"):
            break
        time.sleep(0.01)
    hist = client.get("/api/orders/history").json()
    assert hist["runs"], hist
    orders = hist["runs"][0]["orders"]
    assert orders and all(o["outcome"] == "filled" and o["filled"] > 0 for o in orders)


def test_month_reopens_when_its_orders_never_filled(project):
    from rebalancer.state import State

    ctx, client = client_for(project, example="month01.yaml", today=date(2027, 1, 5))
    st = State(ctx.state_path)
    st.record_execution("2027-01", "contribution", "r", [{"symbol": "VWRA", "coid": "never-sent", "status": "submitted"}], None)
    st.save()
    month = client.get("/api/state").json()["month"]
    assert month["executed_at"] and month["unfilled"] is True and month["ended"] == ["VWRA"]


class FakeMailer:
    def __init__(self):
        self.sent = []
        self.ready = True

    def send(self, subject, body):
        self.sent.append((subject, body))


def test_unfilled_orders_are_mailed_once(project):
    from rebalancer.state import State

    ctx, _ = client_for(project, example="month01.yaml", today=date(2027, 1, 5))
    ctx.mailer = FakeMailer()
    st = State(ctx.state_path)
    st.record_execution(
        "2027-01",
        "contribution",
        "r",
        [{"symbol": "VWRA", "side": "BUY", "quantity": 2, "limit": 192.1, "coid": "never-filled", "status": "submitted"}],
        None,
    )
    st.save()
    assert ctx.check_orders()["mailed"] == ["VWRA"]
    subject, body = ctx.mailer.sent[0]
    assert "VWRA" in subject and "체결 없이 취소됨" in body
    assert ctx.check_orders()["mailed"] == []  # only once
    assert len(ctx.mailer.sent) == 1
    order = State(ctx.state_path).runs()[0][1]["orders"][0]
    assert order["outcome"] == "ended" and order["notified"] is True


def test_a_missing_ibkr_login_is_mailed_after_hours(project):
    from rebalancer.state import State

    ctx, _ = client_for(project, example="month01.yaml", today=date(2027, 1, 5))
    ctx.mailer = FakeMailer()
    st = State(ctx.state_path)
    st.record_execution("2027-01", "contribution", "r", [{"symbol": "IGLN", "coid": "x", "status": "submitted", "quantity": 2}], None)
    st.save()

    def down(coids):
        raise RuntimeError("not logged in")

    ctx._order_details = down
    assert ctx.check_orders(now=1000.0)["mailed"] == []
    assert ctx.check_orders(now=1000.0 + 4 * 3600)["mailed"] == ["login"]
    assert ctx.check_orders(now=1000.0 + 5 * 3600)["mailed"] == []
    assert "IGLN" in ctx.mailer.sent[0][1]


def test_no_mail_settings_means_no_checks(project):
    ctx, _ = client_for(project, example="month01.yaml", today=date(2027, 1, 5))
    assert ctx.mailer.ready is False
    assert ctx.check_orders() == {"open": 0, "mailed": []}


def test_order_history_pages_by_month_and_filters_unfilled(project):
    from rebalancer.state import State

    ctx, client = client_for(project, example="month01.yaml", today=date(2027, 1, 5))
    st = State(ctx.state_path)
    for m in range(1, 9):
        key = f"2026-{m:02d}"
        orders = [
            {"symbol": "VWRA", "side": "BUY", "quantity": 1, "coid": f"f{m}", "status": "submitted", "outcome": "filled", "filled": 1.0},
            {"symbol": "SMH", "side": "BUY", "quantity": 1, "coid": f"e{m}", "status": "submitted", "outcome": "ended", "filled": 0.0},
        ]
        st.record_execution(key, "contribution", "r", orders, None)
        st.data["executions"][key]["at"] = f"{key}-05T10:00:00"
    st.save()

    first = client.get("/api/orders/history").json()
    assert [r["month"] for r in first["runs"]] == [f"2026-{m:02d}" for m in range(8, 2, -1)]
    assert first["next_before"] == "2026-03"
    rest = client.get("/api/orders/history", params={"before": first["next_before"]}).json()
    assert [r["month"] for r in rest["runs"]] == ["2026-02", "2026-01"] and rest["next_before"] == ""

    only = client.get("/api/orders/history", params={"unfilled": "true"}).json()
    assert all(o["symbol"] == "SMH" for r in only["runs"] for o in r["orders"])
    assert client.get("/api/orders/history", params={"before": "bad"}).status_code == 400


def test_finished_conversations_can_be_read_again_and_deleted(project):
    provider = ScriptedProvider(Reply("지금 비중은 목표와 같아요."), Reply("두 번째 대화예요."))
    ctx, client = client_for(project, provider=provider)
    client.post("/api/chat", json={"message": "지금 비중 어때?"})
    assert client.get("/api/chats").json()["chats"] == []  # the current one is not listed yet
    client.post("/api/chat/reset")
    client.post("/api/chat", json={"message": "새 질문"})

    chats = client.get("/api/chats").json()["chats"]
    assert [c["title"] for c in chats] == ["지금 비중 어때?"] and chats[0]["messages"] == 1
    past = client.get(f"/api/chats/{chats[0]['id']}").json()
    assert [m["role"] for m in past["transcript"]] == ["user", "assistant"]
    assert (project / "chats" / f"{chats[0]['id']}.json").stat().st_mode & 0o777 == 0o600

    assert client.delete(f"/api/chats/{ctx.assistant.conversation_id}").status_code == 400  # not the open one
    assert client.delete(f"/api/chats/{chats[0]['id']}").json()["chats"] == []
    assert client.get("/api/chats/../config").status_code == 404
    assert client.get("/api/chats/" + "0" * 32).status_code == 404


def test_a_page_left_open_across_a_restart_can_take_the_new_token(project):
    ctx, client = client_for(project)
    client.headers["X-Session-Token"] = "from-before-the-restart"
    res = client.get("/api/state")
    assert res.status_code == 403 and res.json()["stale_token"] is True
    token = client.get("/api/session/token").json()["token"]
    assert token == ctx.token
    client.headers["X-Session-Token"] = token
    assert client.get("/api/state").status_code == 200
    assert client.get("/api/session/token", headers={"host": "evil.example"}).status_code == 403


def test_holdings_show_gains_against_the_average_cost(project, tmp_path):
    example = project / "examples" / "with-costs.yaml"
    example.write_text(
        "cash: 100\n"
        "positions: {VWRA: 2, IGLN: 2}\n"
        "avg_costs: {VWRA: 180.0, IGLN: 85.0}\n"
        "quotes:\n"
        "  VWRA: {bid: 189.9, ask: 190.1, last: 190.0}\n"
        "  IGLN: {bid: 79.9, ask: 80.1, last: 80.0}\n",
        encoding="utf-8",
    )
    _, client = client_for(project, example="with-costs.yaml")
    h = client.get("/api/holdings").json()
    by = {p["symbol"]: p for p in h["positions"]}
    assert by["VWRA"]["avg_cost"] == 180.0 and round(by["VWRA"]["pnl"], 2) == 20.0
    assert round(by["IGLN"]["pnl_pct"], 2) == round(-10 / 170 * 100, 2)
    r = h["returns"]
    assert r["cost"] == 530.0 and round(r["pnl"], 2) == 10.0


def test_a_fixed_holding_goes_through_the_draft_and_the_plan(project):
    _, client = client_for(project, example="month01.yaml", today=date(2027, 2, 5))
    draft = client.get("/api/state").json()["draft"]
    portfolio = draft["portfolio"]
    portfolio["allocations"] = [a for a in portfolio["allocations"] if a["symbol"] != "ZAPP"]
    portfolio["fixed"] = [{"symbol": "ZAPP", "mode": "amount", "value": 150, "label": "전력"}]
    view = client.put("/api/draft", json={"version": draft["version"], "portfolio": portfolio}).json()
    assert view["problems"] == [] and any(c["text"] == "ZAPP 고정 $150 추가" for c in view["changes"])

    plan = client.post("/api/plan", json={}).json()
    zapp = next(w for w in plan["weights"] if w["symbol"] == "ZAPP")
    assert zapp["fixed"] and not zapp["exit"] and zapp["target"] == pytest.approx(150 / (3000 - 20) * 100, rel=1e-3)
    assert any(s["sleeve"] == "fixed" for s in plan["sleeves"])

    client.post("/api/draft/save")
    saved = client.get("/api/state").json()["saved"]
    assert saved["fixed"] == [{"symbol": "ZAPP", "mode": "amount", "value": 150.0, "label": "전력"}]


def test_chat_can_set_and_remove_a_fixed_holding(project):
    provider = ScriptedProvider(
        Reply("", [ToolCall("a", "remove_allocation", {"sleeve": "satellite", "symbol": "ZAPP"}),
                   ToolCall("b", "set_fixed", {"symbol": "ZAPP", "mode": "shares", "value": 10})]),
        Reply("ZAPP을 10주로 고정했어요."),
        Reply("", [ToolCall("c", "remove_fixed", {"symbol": "ZAPP"})]),
        Reply("뺐어요."),
    )
    ctx, client = client_for(project, provider=provider)
    res = client.post("/api/chat", json={"message": "ZAPP은 10주로 고정해 줘"}).json()
    assert res["ok"] and res["changes"][-1] == "ZAPP 고정 10주 추가"
    assert res["draft"]["portfolio"]["fixed"] == [{"symbol": "ZAPP", "mode": "shares", "value": 10.0, "label": ""}]
    assert ctx.mock.submitted == []  # still no orders from the chat
    res = client.post("/api/chat", json={"message": "다시 빼 줘"}).json()
    assert res["draft"]["portfolio"]["fixed"] == []


class RecordingProvider(ScriptedProvider):
    def __init__(self, *steps):
        super().__init__(*steps)
        self.seen = []

    def complete(self, system, history, tools):
        self.seen.append([dict(t) for t in history])
        return super().complete(system, history, tools)


def test_a_past_conversation_can_be_continued(project):
    provider = RecordingProvider(Reply("VWRA는 40%예요."), Reply("두 번째 대화예요."), Reply("이어서 답해요."))
    ctx, client = client_for(project, provider=provider)
    client.post("/api/chat", json={"message": "VWRA 비중이 얼마야?"})
    first = ctx.assistant.conversation_id
    client.post("/api/chat/reset")
    client.post("/api/chat", json={"message": "다른 질문"})
    second = ctx.assistant.conversation_id

    chat = client.post(f"/api/chats/{first}/resume").json()
    assert [m["text"] for m in chat["transcript"]] == ["VWRA 비중이 얼마야?", "VWRA는 40%예요."]
    assert [c["id"] for c in client.get("/api/chats").json()["chats"]] == [second]  # the other one is kept

    client.post("/api/chat", json={"message": "그럼 50%로 올리면?"})
    seen = provider.seen[-1]
    assert [t["role"] for t in seen] == ["user", "assistant", "user"]
    assert seen[0]["text"] == "VWRA 비중이 얼마야?" and seen[1]["text"] == "VWRA는 40%예요."
    saved = client.get(f"/api/chats/{first}").json()
    assert [m["role"] for m in saved["transcript"]] == ["user", "assistant", "user", "assistant"]
    assert client.post("/api/chats/" + "0" * 32 + "/resume").status_code == 404


def test_the_chat_sees_share_counts_pending_orders_and_holdings_outside_the_list(project):
    example = project / "examples" / "chat-holdings.yaml"
    example.write_text(
        "cash: 500\n"
        "positions: {VWRA: 3, AGGU: 30, TSLA: 4}\n"
        "avg_costs: {VWRA: 180.0}\n"
        "pending:\n"
        "  - {symbol: SMH, side: BUY, quantity: 1, price: 101.4}\n"
        "quotes:\n"
        "  VWRA: {bid: 189.9, ask: 190.1, last: 190.0}\n"
        "  AGGU: {bid: 5.84, ask: 5.86, last: 5.85}\n"
        "  SMH: {bid: 101.0, ask: 101.2, last: 101.1}\n",
        encoding="utf-8",
    )
    ctx, _ = client_for(project, example="chat-holdings.yaml")
    h = ctx.assistant_context()["portfolio"]["holdings"]  # fetched even though the screen never asked
    by = {p["symbol"]: p for p in h["positions"]}
    assert by["VWRA"]["quantity"] == 3 and by["VWRA"]["avg_cost"] == 180.0 and by["AGGU"]["quantity"] == 30
    assert h["pending_orders"] == [{"symbol": "SMH", "side": "BUY", "quantity": 1.0, "limit_price": 101.4}]
    assert h["not_in_list"] == [{"name": "TSLA", "quantity": 4.0}]


def test_the_chat_uses_the_old_holdings_for_a_while_when_a_fetch_fails(project, monkeypatch):
    from rebalancer.server import ApiError

    ctx, client = client_for(project)
    client.get("/api/holdings")
    ctx._holdings["ts"] -= 3600  # an hour old: the chat fetches again
    calls = []

    def down(refresh=False):
        calls.append(refresh)
        raise ApiError(502, "IBKR 로그인이 필요해요.")

    monkeypatch.setattr(ctx, "holdings", down)
    h = ctx.draft_overview()["holdings"]
    assert h["positions"] and "IBKR 로그인이 필요해요" in h["note"]
    ctx.draft_overview()
    assert calls == [True]  # not tried again right away


def test_a_ticker_the_chat_adds_on_ibkr_gets_its_conid(project, monkeypatch):
    monkeypatch.setenv("IBKR_ACCOUNT_ID", "DU123")
    ctx = App(project / "config.yaml", broker_kind="ibkr", today=date(2027, 1, 5), gateway=FakeGateway())
    instrument = {"name": "Xtrackers Nasdaq 100", "exchange": "LSE", "currency": "USD"}
    text = ctx.set_fixed(symbol="XNAS", mode="amount", value=1000, instrument=instrument)
    assert text.endswith("(IBKR conid 999, LSEETF USD 자동 입력)")
    inst = next(i for i in ctx.draft.portfolio["instruments"] if i["symbol"] == "XNAS")
    assert inst["conid"] == 999

    class NoMatch(FakeGateway):
        def search_stock(self, symbol):
            return {symbol: [{"name": symbol, "contracts": [{"conid": 7, "exchange": "NASDAQ"}]}]}

    ctx = App(project / "config.yaml", broker_kind="ibkr", today=date(2027, 1, 5), gateway=NoMatch())
    text = ctx.set_fixed(symbol="XNAS", mode="amount", value=1000, instrument=instrument)
    assert "conid는 비워 뒀어요" in text


def test_chat_activity_needs_the_session_token(project):
    provider = ScriptedProvider(Reply("네."))
    ctx, client = client_for(project, provider=provider)
    assert client.get("/api/chat/activity").json() == {"activity": ""}
    ctx.assistant.activity = "웹에서 찾는 중이에요: VWRA"
    assert client.get("/api/chat/activity").json()["activity"] == "웹에서 찾는 중이에요: VWRA"
    client.headers.pop("X-Session-Token")
    assert client.get("/api/chat/activity").status_code == 403
