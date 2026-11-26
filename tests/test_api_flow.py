"""顺序业务流：额度签单、凭单开灯、最高值合并、迟报撤单。"""
from __future__ import annotations


def make_exhibit(client, limit=100.0, code=None):
    payload = {"name": "测试纸本展品", "lux_minute_limit": limit}
    if code:
        payload["code"] = code
    r = client.post("/api/exhibits", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def make_order(client, exhibit_id, lux, minutes, **extra):
    payload = {"exhibit_id": exhibit_id, "planned_lux": lux, "minutes": minutes, **extra}
    r = client.post("/api/orders", json=payload)
    return r


def light(client, order, voucher=None):
    return client.post(
        f"/api/orders/{order['id']}/light",
        json={"voucher_code": voucher or order["voucher_code"]},
    )


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_exhibit_limit_must_be_positive(client):
    r = client.post("/api/exhibits", json={"name": "x", "lux_minute_limit": 0})
    assert r.status_code == 422


def test_signing_reserves_and_blocks_when_quota_full(client):
    ex = make_exhibit(client, 100)
    eid = ex["id"]

    assert make_order(client, eid, 10, 5).status_code == 201   # 50
    assert make_order(client, eid, 10, 3).status_code == 201   # 30 -> 80
    r = make_order(client, eid, 10, 2)                         # 20 -> 100
    assert r.status_code == 201

    blocked = make_order(client, eid, 1, 1)                    # +1 超额
    assert blocked.status_code == 409
    detail = blocked.json()["error"]
    assert detail["code"] == "QUOTA_EXCEEDED"
    assert detail["details"]["available_quota_lux_min"] == 0.0

    ledger = client.get(f"/api/exhibits/{eid}/ledger").json()
    assert ledger["reserved_lux_min"] == 100.0
    assert ledger["actual_consumption_lux_min"] == 0.0
    assert ledger["remaining_quota_lux_min"] == 0.0
    assert [o["status"] for o in ledger["orders"]] == ["signed", "signed", "signed"]


def test_light_requires_voucher_and_once_only(client):
    ex = make_exhibit(client, 50)
    order = make_order(client, ex["id"], 10, 5).json()

    bad = light(client, order, voucher="wrong-voucher")
    assert bad.status_code == 403
    assert bad.json()["error"]["code"] == "VOUCHER_INVALID"

    ok = light(client, order)
    assert ok.status_code == 200
    assert ok.json()["status"] == "lit"
    assert ok.json()["lit_at"]

    again = light(client, order)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "ORDER_ALREADY_LIT"


def test_report_rejected_before_lighting(client):
    ex = make_exhibit(client, 50)
    order = make_order(client, ex["id"], 10, 5).json()
    r = client.post("/api/reports", json={
        "order_id": order["id"], "readings": [{"minute_seq": 1, "lux": 12}]
    })
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "REPORT_ONLY_FOR_LIT_ORDER"


def test_report_minute_range_validation(client):
    ex = make_exhibit(client, 500)
    order = make_order(client, ex["id"], 10, 3).json()
    assert light(client, order).status_code == 200

    r = client.post("/api/reports", json={
        "order_id": order["id"], "readings": [{"minute_seq": 9, "lux": 12}]
    })
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "MINUTE_OUT_OF_RANGE"


def test_max_merge_and_unreported_minutes_keep_planned(client):
    ex = make_exhibit(client, 1000)
    order = make_order(client, ex["id"], 10, 3).json()
    light(client, order)

    # 第一批：m1=12, m2=8
    r1 = client.post("/api/reports", json={"order_id": order["id"], "readings": [
        {"minute_seq": 1, "lux": 12}, {"minute_seq": 2, "lux": 8}]})
    assert r1.status_code == 200, r1.text

    # 第二批：m1 报更小值 9（最高仍 12），m2 报更大值 11（最高变 11），m3=10
    r2 = client.post("/api/reports", json={"order_id": order["id"], "readings": [
        {"minute_seq": 1, "lux": 9}, {"minute_seq": 2, "lux": 11},
        {"minute_seq": 3, "lux": 10}]})
    assert r2.status_code == 200

    detail = client.get(f"/api/orders/{order['id']}").json()
    maxima = {m["minute_seq"]: m["max_lux"] for m in detail["readings"]}
    assert maxima == {1: 12.0, 2: 11.0, 3: 10.0}
    # 三分钟都已报：实耗 33，预留 0
    assert detail["actual_consumption_lux_min"] == 33.0
    assert detail["reserved_lux_min"] == 0.0

    # 未报分钟仍按计划占用：新单 5 分钟只报 m1=40
    o2 = make_order(client, ex["id"], 10, 5).json()
    light(client, o2)
    client.post("/api/reports", json={"order_id": o2["id"],
                                     "readings": [{"minute_seq": 1, "lux": 40}]})
    d2 = client.get(f"/api/orders/{o2['id']}").json()
    assert d2["actual_consumption_lux_min"] == 40.0
    assert d2["reserved_lux_min"] == 40.0  # 剩余 4 分钟 × 10


def test_late_report_revokes_newest_signed_order_only(client):
    ex = make_exhibit(client, 100)
    eid = ex["id"]
    a = make_order(client, eid, 10, 2).json()   # 20
    b = make_order(client, eid, 10, 3).json()   # 30 最新未开灯
    c = make_order(client, eid, 10, 5).json()   # 50
    light(client, c)

    r = client.post("/api/reports", json={"order_id": c["id"], "readings": [
        {"minute_seq": 1, "lux": 40}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert [o["id"] for o in body["revoked_orders"]] == [b["id"]]

    ledger = client.get(f"/api/exhibits/{eid}/ledger").json()
    status = {o["id"]: o["status"] for o in ledger["orders"]}
    assert status == {c["id"]: "lit", b["id"]: "revoked", a["id"]: "signed"}
    assert ledger["actual_consumption_lux_min"] == 40.0
    assert ledger["reserved_lux_min"] == 60.0
    assert ledger["total_occupied_lux_min"] == 100.0
    assert ledger["over_limit"] is False

    # 被撤的 B 再请求开灯 -> 409
    rejected = light(client, b)
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "ORDER_REVOKED"


def test_cascade_revokes_newest_first_until_within_limit(client):
    ex = make_exhibit(client, 100)
    eid = ex["id"]
    a = make_order(client, eid, 10, 2).json()   # 20
    b = make_order(client, eid, 10, 3).json()   # 30
    c = make_order(client, eid, 10, 5).json()   # 50
    light(client, c)

    # m1=60 -> 总占用 150；撤 B(-30)=120；再撤 A(-20)=100
    r = client.post("/api/reports", json={"order_id": c["id"], "readings": [
        {"minute_seq": 1, "lux": 60}]})
    ids = [o["id"] for o in r.json()["revoked_orders"]]
    assert ids == [b["id"], a["id"]]
    ledger = client.get(f"/api/exhibits/{eid}/ledger").json()
    assert ledger["total_occupied_lux_min"] == 100.0
    assert all(o["status"] == "revoked" for o in ledger["orders"] if o["id"] in (a["id"], b["id"]))


def test_lit_order_protected_even_if_it_is_newest_issuance(client):
    """开灯在先：竞争单已 lit，撤单只能找更早的 signed；无单可撤时保留超额实耗。"""
    ex = make_exhibit(client, 100)
    eid = ex["id"]
    a = make_order(client, eid, 10, 2).json()
    b = make_order(client, eid, 10, 3).json()
    c = make_order(client, eid, 10, 5).json()
    light(client, c)
    assert light(client, b).status_code == 200  # B 先开灯

    r = client.post("/api/reports", json={"order_id": c["id"], "readings": [
        {"minute_seq": 1, "lux": 40}]})
    body = r.json()
    assert [o["id"] for o in body["revoked_orders"]] == [a["id"]]
    assert body["exhibit_totals"]["over_limit"] is True
    assert body["exhibit_totals"]["total_occupied_lux_min"] == 110.0

    b_detail = client.get(f"/api/orders/{b['id']}").json()
    assert b_detail["status"] == "lit"


def test_demo_endpoints_all_checks_pass(client):
    r1 = client.get("/api/demo/late-report")
    assert r1.status_code == 200
    assert r1.json()["all_checks_passed"] is True

    r2 = client.post("/api/demo/race?rounds=8")
    assert r2.status_code == 200
    data = r2.json()
    assert data["all_concurrent_rounds_ok"] is True
    assert data["invariant_violation_count"] == 0
    assert data["both_deterministic_checks_passed"] is True
