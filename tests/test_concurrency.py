"""并发不变量：补报撤单 vs 凭单开灯。

* 服务层多轮 Barrier 真线程竞赛；
* 真实 uvicorn + HTTP 多线程竞赛（同一套 SQLite 文件库）。
"""
from __future__ import annotations

import socket
import threading
import time

import httpx
import pytest
import uvicorn

from app import db
from app.demo import _one_concurrent_round


def test_service_layer_race_invariants(db_path):
    rounds = 25
    results = [_one_concurrent_round(i) for i in range(rounds)]
    bad = [r for r in results if not r["ok"]]
    assert not bad, bad
    # 两种调度结果都应在足够多轮次中出现（仅作观察输出，不做硬性比例断言）
    winners = {r["winner"] for r in results}
    print(f"\n[service-race] winners observed: {winners}")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def live_server(tmp_path):
    db.configure(str(tmp_path / "http-race.db"))
    db.init_db()

    from app.main import app

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="uvicorn-test", daemon=True)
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


def _setup_round_http(client: httpx.Client):
    ex = client.post("/api/exhibits", json={"name": "HTTP并发", "lux_minute_limit": 100}).json()
    eid = ex["id"]
    a = client.post("/api/orders", json={"exhibit_id": eid, "planned_lux": 10, "minutes": 2}).json()
    b = client.post("/api/orders", json={"exhibit_id": eid, "planned_lux": 10, "minutes": 3}).json()
    c = client.post("/api/orders", json={"exhibit_id": eid, "planned_lux": 10, "minutes": 5}).json()
    r = client.post(f"/api/orders/{c['id']}/light", json={"voucher_code": c["voucher_code"]})
    assert r.status_code == 200
    return eid, a, b, c


def test_http_report_vs_light_race(live_server):
    rounds = 8
    winners = set()
    for i in range(rounds):
        with httpx.Client(base_url=live_server, timeout=30) as setup:
            eid, a, b, c = _setup_round_http(setup)

        barrier = threading.Barrier(2)
        box: dict[str, int] = {}

        def report_call():
            with httpx.Client(base_url=live_server, timeout=30) as cli:
                barrier.wait()
                resp = cli.post("/api/reports", json={
                    "order_id": c["id"],
                    "readings": [{"minute_seq": 1, "lux": 40}],
                })
                box["report_status"] = resp.status_code
                box["report_body"] = resp.json()

        def light_call():
            with httpx.Client(base_url=live_server, timeout=30) as cli:
                barrier.wait()
                resp = cli.post(f"/api/orders/{b['id']}/light",
                                json={"voucher_code": b["voucher_code"]})
                box["light_status"] = resp.status_code
                box["light_body"] = resp.json()

        t1 = threading.Thread(target=report_call)
        t2 = threading.Thread(target=light_call)
        t1.start(); t2.start(); t1.join(30); t2.join(30)
        assert not t1.is_alive() and not t2.is_alive()

        assert box["report_status"] == 200, box
        light_ok = box["light_status"] == 200

        with httpx.Client(base_url=live_server, timeout=30) as cli:
            b_final = cli.get(f"/api/orders/{b['id']}").json()
            revoked_ids = [o["id"] for o in box["report_body"]["revoked_orders"]]

        if light_ok:
            winners.add("light_first")
            assert b_final["status"] == "lit"
            assert b["id"] not in revoked_ids
            assert revoked_ids == [a["id"]]
        else:
            winners.add("report_first")
            assert box["light_status"] == 409
            assert box["light_body"]["error"]["code"] == "ORDER_REVOKED"
            assert b_final["status"] == "revoked"
            assert revoked_ids[0] == b["id"]

    print(f"\n[http-race] {rounds} rounds, winners={winners}")
