"""维护窗口：开启/结束、拒签拒开灯、已开灯单保留续报、查询与三方竞态。"""
from __future__ import annotations

import socket
import threading
import time

import httpx
import pytest
import uvicorn

from app import db
from app.demo import _one_maintenance_race_round

from test_api_flow import light, make_exhibit, make_order


def open_maintenance(client, exhibit_id, reason="例行维护", **extra):
    payload = {"reason": reason, **extra}
    return client.post(f"/api/exhibits/{exhibit_id}/maintenance", json=payload)


def close_maintenance(client, exhibit_id, **extra):
    return client.post(f"/api/exhibits/{exhibit_id}/maintenance/close", json=extra)


def make_lit_trio(client, limit=100.0):
    """经典布局：A=20、B=30、C=50，C 开灯。返回 (exhibit, a, b, c)。"""
    ex = make_exhibit(client, limit)
    eid = ex["id"]
    a = make_order(client, eid, 10, 2).json()
    b = make_order(client, eid, 10, 3).json()
    c = make_order(client, eid, 10, 5).json()
    assert light(client, c).status_code == 200
    return ex, a, b, c


# --------------------------------------------------------------------------- #
# 开启维护：同事务撤单、释放预留、保留已开灯单
# --------------------------------------------------------------------------- #
def test_open_maintenance_revokes_signed_and_keeps_lit(client):
    ex, a, b, c = make_lit_trio(client)
    eid = ex["id"]

    r = open_maintenance(client, eid, "更换灯管", window_no="MW-TEST-001", opened_by="curator-1")
    assert r.status_code == 201, r.text
    body = r.json()

    window = body["window"]
    assert window["window_no"] == "MW-TEST-001"
    assert window["reason"] == "更换灯管"
    assert window["status"] == "open"
    assert window["opened_by"] == "curator-1"
    assert window["revoked_count"] == 2
    assert window["released_lux_min"] == 50.0

    # 受影响单据：最近签发优先 [B, A]
    assert [o["order_id"] for o in body["affected_orders"]] == [b["id"], a["id"]]
    # 已开灯的 C 保留
    assert [o["order_id"] for o in body["kept_lit_orders"]] == [c["id"]]
    # 账面：C 预留 50，实耗 0
    assert body["exhibit_totals"]["reserved_lux_min"] == 50.0
    assert body["exhibit_totals"]["total_occupied_lux_min"] == 50.0

    ledger = client.get(f"/api/exhibits/{eid}/ledger").json()
    status = {o["id"]: o["status"] for o in ledger["orders"]}
    assert status == {a["id"]: "revoked", b["id"]: "revoked", c["id"]: "lit"}
    # 单据上能回溯到维护窗口编号
    b_view = next(o for o in ledger["orders"] if o["id"] == b["id"])
    assert b_view["revoked_by_window_no"] == "MW-TEST-001"
    assert "维护" in b_view["revoke_reason"]


def test_open_maintenance_without_signed_orders_is_noop(client):
    ex, a, b, c = make_lit_trio(client)
    eid = ex["id"]
    assert light(client, a).status_code == 200
    assert light(client, b).status_code == 200  # 全部开灯，没有 signed 单

    r = open_maintenance(client, eid, "全已开灯时开维护")
    assert r.status_code == 201
    body = r.json()
    assert body["window"]["revoked_count"] == 0
    assert body["window"]["released_lux_min"] == 0.0
    assert body["affected_orders"] == []
    assert len(body["kept_lit_orders"]) == 3


def test_open_maintenance_requires_reason_and_exhibit(client):
    ex = make_exhibit(client, 100)
    r = client.post(f"/api/exhibits/{ex['id']}/maintenance", json={"reason": "  "})
    assert r.status_code == 422
    r = client.post("/api/exhibits/9999/maintenance", json={"reason": "x"})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "EXHIBIT_NOT_FOUND"


def test_open_maintenance_twice_conflict(client):
    ex = make_exhibit(client, 100)
    assert open_maintenance(client, ex["id"], "第一次").status_code == 201
    r = open_maintenance(client, ex["id"], "第二次")
    assert r.status_code == 409
    detail = r.json()["error"]
    assert detail["code"] == "MAINTENANCE_ALREADY_OPEN"
    assert detail["details"]["open_window_no"]


def test_window_no_unique_across_exhibits(client):
    e1 = make_exhibit(client, 100)
    e2 = make_exhibit(client, 100)
    assert open_maintenance(client, e1["id"], "一", window_no="MW-DUP").status_code == 201
    r = open_maintenance(client, e2["id"], "二", window_no="MW-DUP")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "MAINTENANCE_WINDOW_NO_EXISTS"


def test_window_no_auto_generated(client):
    ex = make_exhibit(client, 100)
    r = open_maintenance(client, ex["id"], "自动编号")
    assert r.status_code == 201
    assert r.json()["window"]["window_no"].startswith("MW-")


# --------------------------------------------------------------------------- #
# 维护期间：拒签单、拒开灯；已开灯单可继续补报
# --------------------------------------------------------------------------- #
def test_signing_rejected_during_maintenance(client):
    ex, a, b, c = make_lit_trio(client)
    eid = ex["id"]
    opened = open_maintenance(client, eid, "封馆维护").json()

    r = make_order(client, eid, 10, 1)
    assert r.status_code == 409
    detail = r.json()["error"]
    assert detail["code"] == "EXHIBIT_UNDER_MAINTENANCE"
    assert detail["details"]["window_no"] == opened["window"]["window_no"]
    assert detail["details"]["reason"] == "封馆维护"


def test_light_rejected_during_maintenance(client):
    ex, a, b, c = make_lit_trio(client)
    eid = ex["id"]
    opened = open_maintenance(client, eid, "封馆维护").json()
    window_no = opened["window"]["window_no"]

    # B 已被维护撤销 → ORDER_REVOKED，并携带窗口编号
    r = light(client, b)
    assert r.status_code == 409
    detail = r.json()["error"]
    assert detail["code"] == "ORDER_REVOKED"
    assert detail["details"]["revoked_by_window_no"] == window_no

    # 重复开灯 C 仍是 ORDER_ALREADY_LIT（维护不改变既有语义）
    again = light(client, c)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "ORDER_ALREADY_LIT"


def test_lit_order_can_report_during_maintenance(client):
    ex, a, b, c = make_lit_trio(client)
    eid = ex["id"]
    open_maintenance(client, eid, "维护中续报")

    # C=10×5 报 m1=70：实耗 70 + 未报 4 分钟预留 40 = 110 > 100
    r = client.post("/api/reports", json={"order_id": c["id"],
                                          "readings": [{"minute_seq": 1, "lux": 70}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["order"]["actual_consumption_lux_min"] == 70.0
    # 维护期间 signed 单已被清空，无单可撤，允许账面超额
    assert body["revoked_orders"] == []
    assert body["exhibit_totals"]["over_limit"] is True
    assert body["exhibit_totals"]["total_occupied_lux_min"] == 110.0


# --------------------------------------------------------------------------- #
# 结束维护与查询
# --------------------------------------------------------------------------- #
def test_close_maintenance_resumes_signing(client):
    ex, a, b, c = make_lit_trio(client)
    eid = ex["id"]
    opened = open_maintenance(client, eid, "一轮维护").json()
    assert make_order(client, eid, 10, 1).status_code == 409

    r = close_maintenance(client, eid, closed_by="curator-2")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["window"]["status"] == "closed"
    assert body["window"]["closed_by"] == "curator-2"
    assert body["window"]["closed_at"]
    assert body["window"]["window_no"] == opened["window"]["window_no"]
    # 结束响应同样返回该窗口的受影响单据
    assert [o["order_id"] for o in body["affected_orders"]] == [b["id"], a["id"]]

    # 恢复签单；新单可正常开灯
    d = make_order(client, eid, 10, 1).json()
    assert d["status"] == "signed"
    assert light(client, d).status_code == 200

    # 已结束的窗口可以再次开启新窗口
    r2 = open_maintenance(client, eid, "第二轮维护")
    assert r2.status_code == 201


def test_close_without_open_window_conflict(client):
    ex = make_exhibit(client, 100)
    r = close_maintenance(client, ex["id"])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "MAINTENANCE_NOT_OPEN"

    open_maintenance(client, ex["id"], "开")
    assert close_maintenance(client, ex["id"]).status_code == 200
    again = close_maintenance(client, ex["id"])
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "MAINTENANCE_NOT_OPEN"


def test_maintenance_query_endpoints(client):
    ex, a, b, c = make_lit_trio(client)
    eid = ex["id"]

    # 未维护时
    r = client.get(f"/api/exhibits/{eid}/maintenance")
    assert r.status_code == 200
    assert r.json()["maintenance_active"] is False
    assert r.json()["current_window"] is None
    ledger0 = client.get(f"/api/exhibits/{eid}/ledger").json()
    assert ledger0["maintenance_active"] is False
    assert ledger0["current_maintenance_window"] is None

    # 开启后：查询返回维护状态与受影响单据
    opened = open_maintenance(client, eid, "查询验证", window_no="MW-Q-1").json()
    r = client.get(f"/api/exhibits/{eid}/maintenance")
    data = r.json()
    assert data["maintenance_active"] is True
    assert data["current_window"]["window_no"] == "MW-Q-1"
    assert data["window_count"] == 1
    affected = data["current_window"]["affected_orders"]
    assert [o["order_id"] for o in affected] == [b["id"], a["id"]]

    ledger1 = client.get(f"/api/exhibits/{eid}/ledger").json()
    assert ledger1["maintenance_active"] is True
    assert ledger1["current_maintenance_window"]["window_no"] == "MW-Q-1"

    # 展品列表也带维护标记
    summaries = client.get("/api/exhibits").json()
    mine = next(s for s in summaries if s["id"] == eid)
    assert mine["maintenance_active"] is True

    # 结束后：历史窗口保留，当前窗口清空
    close_maintenance(client, eid)
    data = client.get(f"/api/exhibits/{eid}/maintenance").json()
    assert data["maintenance_active"] is False
    assert data["current_window"] is None
    assert data["window_count"] == 1
    assert data["windows"][0]["status"] == "closed"
    assert [o["order_id"] for o in data["windows"][0]["affected_orders"]] == [b["id"], a["id"]]

    ledger2 = client.get(f"/api/exhibits/{eid}/ledger").json()
    assert ledger2["maintenance_active"] is False
    assert ledger2["maintenance_window_count"] == 1


def test_maintenance_query_exhibit_not_found(client):
    r = client.get("/api/exhibits/9999/maintenance")
    assert r.status_code == 404
    r = client.post("/api/exhibits/9999/maintenance/close", json={})
    assert r.status_code == 404


# --------------------------------------------------------------------------- #
# 竞态：维护开启 vs 凭单开灯 vs 签单（服务层真线程）
# --------------------------------------------------------------------------- #
def test_service_layer_maintenance_race_invariants(db_path):
    rounds = 20
    results = [_one_maintenance_race_round(i) for i in range(rounds)]
    bad = [r for r in results if not r["ok"]]
    assert not bad, bad
    light_winners = sum(1 for r in results if r["light_result"] == "200")
    sign_winners = sum(1 for r in results if r["sign_result"] == "201")
    print(f"\n[maintenance-race] {rounds} rounds, light 先提交 {light_winners}, "
          f"sign 先提交 {sign_winners}")


def test_demo_maintenance_endpoints(client):
    r1 = client.get("/api/demo/maintenance")
    assert r1.status_code == 200
    assert r1.json()["all_checks_passed"] is True

    r2 = client.post("/api/demo/maintenance-race?rounds=8")
    assert r2.status_code == 200
    data = r2.json()
    assert data["all_concurrent_rounds_ok"] is True
    assert data["invariant_violation_count"] == 0
    assert data["all_deterministic_checks_passed"] is True


# --------------------------------------------------------------------------- #
# 竞态：真实 uvicorn + HTTP 三方并发
# --------------------------------------------------------------------------- #
def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def live_server(tmp_path):
    db.configure(str(tmp_path / "http-maintenance-race.db"))
    db.init_db()

    from app.main import app

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="uvicorn-maintenance-test", daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            if httpx.get(base_url + "/health", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:  # pragma: no cover
        raise RuntimeError("uvicorn test server did not start")

    yield base_url

    server.should_exit = True
    thread.join(timeout=10)


def test_http_maintenance_race(live_server):
    rounds = 8
    light_first = sign_first = 0
    for i in range(rounds):
        with httpx.Client(base_url=live_server, timeout=30) as setup:
            ex = setup.post("/api/exhibits",
                            json={"name": f"维护并发-{i}", "lux_minute_limit": 120}).json()
            eid = ex["id"]
            a = setup.post("/api/orders",
                           json={"exhibit_id": eid, "planned_lux": 10, "minutes": 2}).json()
            b = setup.post("/api/orders",
                           json={"exhibit_id": eid, "planned_lux": 10, "minutes": 3}).json()
            c = setup.post("/api/orders",
                           json={"exhibit_id": eid, "planned_lux": 10, "minutes": 5}).json()
            r = setup.post(f"/api/orders/{c['id']}/light",
                           json={"voucher_code": c["voucher_code"]})
            assert r.status_code == 200

        barrier = threading.Barrier(3)
        box: dict = {}

        def maintenance_call():
            with httpx.Client(base_url=live_server, timeout=30) as cli:
                barrier.wait()
                resp = cli.post(f"/api/exhibits/{eid}/maintenance",
                                json={"reason": "HTTP 竞态维护"})
                box["mnt_status"] = resp.status_code
                box["mnt_body"] = resp.json()

        def light_call():
            with httpx.Client(base_url=live_server, timeout=30) as cli:
                barrier.wait()
                resp = cli.post(f"/api/orders/{b['id']}/light",
                                json={"voucher_code": b["voucher_code"]})
                box["light_status"] = resp.status_code
                box["light_body"] = resp.json()

        def sign_call():
            with httpx.Client(base_url=live_server, timeout=30) as cli:
                barrier.wait()
                resp = cli.post("/api/orders",
                                json={"exhibit_id": eid, "planned_lux": 10, "minutes": 1})
                box["sign_status"] = resp.status_code
                box["sign_body"] = resp.json()

        threads = [threading.Thread(target=f)
                   for f in (maintenance_call, light_call, sign_call)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert all(not t.is_alive() for t in threads)

        assert box["mnt_status"] == 201, box
        affected = [o["order_id"] for o in box["mnt_body"]["affected_orders"]]

        with httpx.Client(base_url=live_server, timeout=30) as cli:
            ledger = cli.get(f"/api/exhibits/{eid}/ledger").json()
        status_by_id = {o["id"]: o["status"] for o in ledger["orders"]}

        # 开灯 vs 维护
        if box["light_status"] == 200:
            light_first += 1
            assert status_by_id[b["id"]] == "lit"
            assert b["id"] not in affected
        else:
            assert box["light_status"] == 409
            assert box["light_body"]["error"]["code"] == "ORDER_REVOKED"
            assert status_by_id[b["id"]] == "revoked"
            assert b["id"] in affected

        # 签单 vs 维护
        if box["sign_status"] == 201:
            sign_first += 1
            d_id = box["sign_body"]["id"]
            assert status_by_id[d_id] == "revoked"  # 签出后被维护同事务撤销
            assert d_id in affected
        else:
            assert box["sign_status"] == 409
            assert box["sign_body"]["error"]["code"] == "EXHIBIT_UNDER_MAINTENANCE"

        # 结构性不变量
        assert a["id"] in affected
        assert status_by_id[c["id"]] == "lit"
        assert not [o for o in ledger["orders"] if o["status"] == "signed"]
        assert ledger["maintenance_active"] is True

    print(f"\n[http-maintenance-race] {rounds} rounds, "
          f"light 先提交 {light_first}, sign 先提交 {sign_first}")
