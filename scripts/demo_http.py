#!/usr/bin/env python3
"""对运行中的服务做黑盒验收（仅用标准库，容器外也能跑）。

用法：
    python3 scripts/demo_http.py [BASE_URL]
    BASE_URL 默认 http://localhost:8000

内容：
    A. 手工走一遍“迟报触发撤单”的完整 HTTP 流程；
    B. 多轮真实 HTTP 并发：补报撤单 vs 凭单开灯，校验不变量；
    C. 维护窗口全流程：开启→拒签/拒开灯→已开灯单续报→结束恢复；
    D. 多轮真实 HTTP 三方并发：维护开启 vs 凭单开灯 vs 签单。

更省事的 /docs 一键版本：
    GET/POST  /api/demo/late-report
    GET/POST  /api/demo/race?rounds=20
    GET/POST  /api/demo/maintenance
    GET/POST  /api/demo/maintenance-race?rounds=20
"""
from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
import uuid

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
ROUNDS = 12


def call(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def must(cond: bool, msg: str) -> None:
    print(("  ✅ " if cond else "  ❌ ") + msg)
    if not cond:
        raise SystemExit("验收失败：" + msg)


def scenario_late_report() -> None:
    print("\n=== A. 迟报撤单完整流程（上限100；A=20 B=30 C=50）===")
    st, ex = call("POST", "/api/exhibits", {
        "name": "黑盒验收-纸本展品", "lux_minute_limit": 100,
        "code": f"HTTP-DEMO-{uuid.uuid4().hex[:8]}",
    })
    assert st == 201, (st, ex)
    eid = ex["id"]
    print(f"  建展品 id={eid} limit=100")

    orders = []
    for lux, minutes, tag in [(10, 2, "A 较早"), (10, 3, "B 最新未开灯"), (10, 5, "C 开灯迟报")]:
        st, o = call("POST", "/api/orders",
                     {"exhibit_id": eid, "planned_lux": lux, "minutes": minutes,
                      "case_code": f"CASE-{tag[0]}"})
        assert st == 201, (st, o)
        orders.append(o)
        print(f"  签单 {tag}: id={o['id']} {lux}lux×{minutes}min "
              f"= {lux * minutes} 状态={o['status']}")
    a, b, c = orders

    st, lit = call("POST", f"/api/orders/{c['id']}/light",
                   {"voucher_code": c["voucher_code"]})
    must(st == 200 and lit["status"] == "lit", f"C 凭单开灯成功 status={st}")

    st, rep = call("POST", "/api/reports", {
        "order_id": c["id"],
        "readings": [{"minute_seq": 1, "lux": 40}],
    })
    must(st == 200, f"C 迟报 m1=40lux 成功 batch=#{rep.get('report_batch_id')}")
    revoked = [o["id"] for o in rep["revoked_orders"]]
    must(revoked == [b["id"]], f"同一事务撤销最新未开灯单 B: revoked={revoked}")

    st, ledger = call("GET", f"/api/exhibits/{eid}/ledger")
    must(ledger["actual_consumption_lux_min"] == 40.0,
         f"实耗={ledger['actual_consumption_lux_min']}（期望40）")
    must(ledger["reserved_lux_min"] == 60.0,
         f"预留={ledger['reserved_lux_min']}（期望60：C余4分钟40 + A20）")
    must(ledger["total_occupied_lux_min"] == 100.0 and not ledger["over_limit"],
         f"总占用={ledger['total_occupied_lux_min']} 超额={ledger['over_limit']}（期望100/false）")

    st, rejected = call("POST", f"/api/orders/{b['id']}/light",
                        {"voucher_code": b["voucher_code"]})
    must(st == 409 and rejected["error"]["code"] == "ORDER_REVOKED",
         f"被撤的 B 再开灯被拒 status={st} code={rejected.get('error', {}).get('code')}")


def scenario_race() -> None:
    print(f"\n=== B. 补报撤单 vs 凭单开灯 真实 HTTP 并发（{ROUNDS} 轮）===")
    light_wins = report_wins = 0
    for rnd in range(1, ROUNDS + 1):
        _, ex = call("POST", "/api/exhibits",
                     {"name": f"并发验收-{rnd}", "lux_minute_limit": 100})
        eid = ex["id"]
        _, a = call("POST", "/api/orders", {"exhibit_id": eid, "planned_lux": 10, "minutes": 2})
        _, b = call("POST", "/api/orders", {"exhibit_id": eid, "planned_lux": 10, "minutes": 3})
        _, c = call("POST", "/api/orders", {"exhibit_id": eid, "planned_lux": 10, "minutes": 5})
        call("POST", f"/api/orders/{c['id']}/light", {"voucher_code": c["voucher_code"]})

        barrier = threading.Barrier(2)
        box: dict = {}

        def report_worker():
            barrier.wait()
            box["report"] = call("POST", "/api/reports", {
                "order_id": c["id"], "readings": [{"minute_seq": 1, "lux": 40}]})

        def light_worker():
            barrier.wait()
            box["light"] = call("POST", f"/api/orders/{b['id']}/light",
                                {"voucher_code": b["voucher_code"]})

        t1, t2 = threading.Thread(target=report_worker), threading.Thread(target=light_worker)
        t1.start(); t2.start(); t1.join(); t2.join()

        rep_st, rep = box["report"]
        light_st, light = box["light"]
        _, b_final = call("GET", f"/api/orders/{b['id']}")
        revoked_ids = [o["id"] for o in rep.get("revoked_orders", [])]

        assert rep_st == 200, box
        if light_st == 200:
            light_wins += 1
            assert b_final["status"] == "lit" and b["id"] not in revoked_ids
            assert revoked_ids == [a["id"]], revoked_ids
            print(f"  round {rnd:02d}: 开灯在先 → B 保留(lit)，撤 A {revoked_ids}")
        else:
            report_wins += 1
            assert light_st == 409 and light["error"]["code"] == "ORDER_REVOKED"
            assert b_final["status"] == "revoked" and revoked_ids[0] == b["id"]
            print(f"  round {rnd:02d}: 撤单在先 → B revoked，开灯返回 409，撤单 {revoked_ids}")

    print(f"\n  汇总：开灯先提交 {light_wins} 轮，撤单先提交 {report_wins} 轮；"
          f"全部 {ROUNDS} 轮不变量成立 ✅")


def scenario_maintenance() -> None:
    print("\n=== C. 维护窗口全流程（上限100；A=20 B=30 C=50，C 已开灯）===")
    st, ex = call("POST", "/api/exhibits", {
        "name": "黑盒验收-维护展品", "lux_minute_limit": 100,
        "code": f"HTTP-MNT-{uuid.uuid4().hex[:8]}",
    })
    assert st == 201, (st, ex)
    eid = ex["id"]

    orders = []
    for lux, minutes in [(10, 2), (10, 3), (10, 5)]:
        st, o = call("POST", "/api/orders",
                     {"exhibit_id": eid, "planned_lux": lux, "minutes": minutes})
        assert st == 201, (st, o)
        orders.append(o)
    a, b, c = orders
    call("POST", f"/api/orders/{c['id']}/light", {"voucher_code": c["voucher_code"]})

    window_no = f"MW-HTTP-{uuid.uuid4().hex[:6].upper()}"
    st, opened = call("POST", f"/api/exhibits/{eid}/maintenance",
                      {"reason": "黑盒验收：更换灯管", "window_no": window_no,
                       "opened_by": "curator-http"})
    must(st == 201 and opened["window"]["window_no"] == window_no,
         f"维护开启成功 status={st} 窗口={window_no}")
    affected = [o["order_id"] for o in opened["affected_orders"]]
    must(affected == [b["id"], a["id"]] and opened["window"]["released_lux_min"] == 50.0,
         f"同一事务撤销全部未开灯单 [B,A] 并释放 50: affected={affected}")
    must([o["order_id"] for o in opened["kept_lit_orders"]] == [c["id"]],
         "已开灯的 C 保留（保留实耗、可继续补报）")

    st, blocked = call("POST", "/api/orders",
                       {"exhibit_id": eid, "planned_lux": 10, "minutes": 1})
    must(st == 409 and blocked["error"]["code"] == "EXHIBIT_UNDER_MAINTENANCE",
         f"维护中签单被拒 status={st} code={blocked.get('error', {}).get('code')}")

    st, rejected = call("POST", f"/api/orders/{b['id']}/light",
                        {"voucher_code": b["voucher_code"]})
    must(st == 409 and rejected["error"]["code"] == "ORDER_REVOKED"
         and rejected["error"]["details"].get("revoked_by_window_no") == window_no,
         f"维护中开灯被拒并携带窗口编号 status={st}")

    st, rep = call("POST", "/api/reports",
                   {"order_id": c["id"], "readings": [{"minute_seq": 1, "lux": 12}]})
    must(st == 200 and rep["order"]["actual_consumption_lux_min"] == 12.0,
         f"维护中已开灯单 C 继续补报成功 batch=#{rep.get('report_batch_id')}")

    st, ledger = call("GET", f"/api/exhibits/{eid}/ledger")
    must(ledger["maintenance_active"] is True
         and ledger["current_maintenance_window"]["window_no"] == window_no,
         "台账返回维护状态与当前窗口编号")

    st, closed = call("POST", f"/api/exhibits/{eid}/maintenance/close",
                      {"closed_by": "curator-http"})
    must(st == 200 and closed["window"]["status"] == "closed",
         f"结束维护 status={st} 窗口状态={closed['window']['status']}")

    st, d = call("POST", "/api/orders",
                 {"exhibit_id": eid, "planned_lux": 10, "minutes": 1})
    must(st == 201 and d["status"] == "signed", "结束维护后恢复签单")


def scenario_maintenance_race() -> None:
    print(f"\n=== D. 维护开启 vs 凭单开灯 vs 签单 真实 HTTP 三方并发（{ROUNDS} 轮）===")
    light_first = sign_first = 0
    for rnd in range(1, ROUNDS + 1):
        _, ex = call("POST", "/api/exhibits",
                     {"name": f"维护并发验收-{rnd}", "lux_minute_limit": 120})
        eid = ex["id"]
        _, a = call("POST", "/api/orders", {"exhibit_id": eid, "planned_lux": 10, "minutes": 2})
        _, b = call("POST", "/api/orders", {"exhibit_id": eid, "planned_lux": 10, "minutes": 3})
        _, c = call("POST", "/api/orders", {"exhibit_id": eid, "planned_lux": 10, "minutes": 5})
        call("POST", f"/api/orders/{c['id']}/light", {"voucher_code": c["voucher_code"]})

        barrier = threading.Barrier(3)
        box: dict = {}

        def maintenance_worker():
            barrier.wait()
            box["mnt"] = call("POST", f"/api/exhibits/{eid}/maintenance",
                              {"reason": "三方竞态：紧急维护"})

        def light_worker():
            barrier.wait()
            box["light"] = call("POST", f"/api/orders/{b['id']}/light",
                                {"voucher_code": b["voucher_code"]})

        def sign_worker():
            barrier.wait()
            box["sign"] = call("POST", "/api/orders",
                               {"exhibit_id": eid, "planned_lux": 10, "minutes": 1})

        threads = [threading.Thread(target=w)
                   for w in (maintenance_worker, light_worker, sign_worker)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        mnt_st, mnt = box["mnt"]
        light_st, light = box["light"]
        sign_st, sign = box["sign"]
        _, ledger = call("GET", f"/api/exhibits/{eid}/ledger")
        status_by_id = {o["id"]: o["status"] for o in ledger["orders"]}
        affected = [o["order_id"] for o in mnt["affected_orders"]]

        assert mnt_st == 201, box
        if light_st == 200:
            light_first += 1
            assert status_by_id[b["id"]] == "lit" and b["id"] not in affected
            light_desc = "开灯先提交 → B 保留(lit)"
        else:
            assert light_st == 409 and light["error"]["code"] == "ORDER_REVOKED"
            assert status_by_id[b["id"]] == "revoked" and b["id"] in affected
            light_desc = "维护先提交 → B revoked，开灯 409"

        if sign_st == 201:
            sign_first += 1
            d_id = sign["id"]
            assert status_by_id[d_id] == "revoked" and d_id in affected
            sign_desc = f"签单先提交 → D#{d_id} 签出后被维护同事务撤销"
        else:
            assert sign_st == 409 and sign["error"]["code"] == "EXHIBIT_UNDER_MAINTENANCE"
            sign_desc = "维护先提交 → 签单 409"

        assert a["id"] in affected and status_by_id[c["id"]] == "lit"
        assert not [o for o in ledger["orders"] if o["status"] == "signed"]
        print(f"  round {rnd:02d}: {light_desc}；{sign_desc}")

    print(f"\n  汇总：开灯先提交 {light_first} 轮，签单先提交 {sign_first} 轮；"
          f"全部 {ROUNDS} 轮不变量成立 ✅")


def main() -> None:
    st, health = call("GET", "/health")
    if st != 200:
        raise SystemExit(f"服务不可用：{BASE}/health -> {st} {health}")
    print(f"服务健康：{BASE} db={health.get('database')}")
    scenario_late_report()
    scenario_race()
    scenario_maintenance()
    scenario_maintenance_race()
    print("\n🎉 黑盒验收全部通过。也可在浏览器打开 " + BASE + "/docs 点选演示接口。")


if __name__ == "__main__":
    main()
