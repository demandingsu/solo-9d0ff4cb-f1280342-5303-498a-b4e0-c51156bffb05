"""可直接在 /docs 里 “Try it out → Execute” 的两个验收演示。

* ``late-report``：构造固定数字的迟报撤单场景并回放全过程；
* ``race``：真实多线程并发“补报（可能撤单）vs 凭单开灯”，
  每轮都用全新展品/单据，并校验不变量；另附两个确定性先后顺序样本。

这些接口会写入名称带 ``DEMO-`` 前缀的演示数据，不影响手工创建的数据。
"""
from __future__ import annotations

import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import APIRouter, Query

from . import ledger
from .errors import LedgerError

router = APIRouter(prefix="/api/demo", tags=["演示场景（可直接在 /docs 试跑）"])


def _setup_classic(limit: float = 100.0) -> dict[str, Any]:
    """创建经典数字布局：A=10×2=20，B=10×3=30，C=10×5=50，合计正好 100。

    C 随即开灯；B 是“最近签发的未开灯单”（C 已开灯，不在撤单候选内）。
    """
    code = f"DEMO-{secrets.token_hex(4)}"
    exhibit = ledger.create_exhibit(
        name="演示用纸本展品（可删除）", lux_minute_limit=limit, code=code, category="paper"
    )
    aid = exhibit["id"]
    order_a = ledger.create_order(aid, 10, 2, case_code="CASE-OLD", note="较早签发 A")
    order_b = ledger.create_order(aid, 10, 3, case_code="CASE-NEW", note="竞争焦点 B：最新未开灯单")
    order_c = ledger.create_order(aid, 10, 5, case_code="CASE-LIT", note="随后开灯并迟报的 C")
    lit_c = ledger.light_order(order_c["id"], order_c["voucher_code"], case_code="CASE-LIT")
    return {"exhibit": exhibit, "A": order_a, "B": order_b, "C": order_c, "C_lit": lit_c}


def _check(name: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail}


@router.api_route(
    "/late-report",
    methods=["GET", "POST"],
    summary="演示①：迟报触发撤单（固定剧本，GET 即可在 /docs 一键执行）",
)
def demo_late_report() -> dict[str, Any]:
    """剧本：上限 100；A=20、B=30、C=50 全部签出。

    C 开灯后迟报第 1 分钟实测 40 lux（计划仅 10）：实耗 40、C 剩余分钟预留 40、
    A/B 预留 50，总占用 130 > 100。同一事务内先撤最新未开灯单 B（释放 30），
    回到 100；A 保留。
    """
    setup = _setup_classic()
    exhibit_id = setup["exhibit"]["id"]
    b_id = setup["B"]["id"]
    a_id = setup["A"]["id"]
    c_id = setup["C"]["id"]

    report = ledger.submit_report(c_id, [(1, 40.0)])
    final_ledger = ledger.get_ledger(exhibit_id)

    orders_by_id = {o["id"]: o for o in final_ledger["orders"]}
    revoked_ids = [o["id"] for o in report["revoked_orders"]]

    checks = [
        _check("最新未开灯单 B 被撤销", revoked_ids == [b_id], f"report.revoked_orders={revoked_ids}, 期望 [{b_id}]"),
        _check("较早的 A 仍为 signed", orders_by_id[a_id]["status"] == "signed",
               f"A.status={orders_by_id[a_id]['status']}"),
        _check("已开灯的 C 保持 lit", orders_by_id[c_id]["status"] == "lit",
               f"C.status={orders_by_id[c_id]['status']}"),
        _check("实耗=40", final_ledger["actual_consumption_lux_min"] == 40.0,
               f"actual={final_ledger['actual_consumption_lux_min']}"),
        _check("预留=60（C 未报4分钟40 + A20）",
               final_ledger["reserved_lux_min"] == 60.0,
               f"reserved={final_ledger['reserved_lux_min']}"),
        _check("总占用回到上限 100",
               final_ledger["total_occupied_lux_min"] == 100.0
               and not final_ledger["over_limit"],
               f"occupied={final_ledger['total_occupied_lux_min']}, "
               f"over={final_ledger['over_limit']}"),
    ]
    return {
        "scenario": "late-report-revocation",
        "setup": {
            "exhibit": setup["exhibit"],
            "orders_before": {
                "A_id": a_id, "B_id": b_id, "C_id": c_id,
                "layout": "A=10lux*2min=20; B=10*3=30; C=10*5=50; 合计=100",
            },
        },
        "late_report_request": {"order_id": c_id, "readings": [{"minute_seq": 1, "lux": 40}]},
        "report_result": report,
        "final_ledger": final_ledger,
        "checks": checks,
        "all_checks_passed": all(c["ok"] for c in checks),
    }


def _one_concurrent_round(round_index: int) -> dict[str, Any]:
    s = _setup_classic()
    b = s["B"]
    c_id = s["C"]["id"]
    a_id = s["A"]["id"]
    b_id = b["id"]

    barrier = threading.Barrier(2)
    outcome: dict[str, Any] = {}

    def report_worker() -> None:
        barrier.wait()
        try:
            outcome["report"] = ("ok", ledger.submit_report(c_id, [(1, 40.0)]))
        except LedgerError as exc:  # pragma: no cover - 正常情况下不会失败
            outcome["report"] = ("error", exc.to_detail())
        except Exception as exc:  # pragma: no cover
            outcome["report"] = ("exception", repr(exc))

    def light_worker() -> None:
        barrier.wait()
        try:
            outcome["light"] = ("ok", ledger.light_order(b_id, b["voucher_code"]))
        except LedgerError as exc:
            outcome["light"] = ("error", exc.to_detail())
        except Exception as exc:  # pragma: no cover
            outcome["light"] = ("exception", repr(exc))

    t1 = threading.Thread(target=report_worker, name=f"report-{round_index}")
    t2 = threading.Thread(target=light_worker, name=f"light-{round_index}")
    t1.start(); t2.start()
    t1.join(timeout=30); t2.join(timeout=30)
    alive = [t.name for t in (t1, t2) if t.is_alive()]

    report_kind, report_body = outcome.get("report", ("missing", None))
    light_kind, light_body = outcome.get("light", ("missing", None))

    final_b = ledger.get_order(b_id)
    revoked_ids: list[int] = []
    if report_kind == "ok":
        revoked_ids = [o["id"] for o in report_body["revoked_orders"]]

    violations: list[str] = []
    if alive:
        violations.append(f"线程未在 30s 内结束: {alive}")
    if report_kind != "ok":
        violations.append(f"补报应当成功，实际 {report_kind}: {report_body}")

    light_won = light_kind == "ok"
    if light_won:
        if final_b["status"] != "lit":
            violations.append(f"开灯成功但 B 最终状态={final_b['status']}")
        if b_id in revoked_ids:
            violations.append("开灯成功的 B 仍被补报事务撤销")
        if revoked_ids != [a_id]:
            violations.append(f"开灯在先时应只撤销 A({a_id})，实际撤销 {revoked_ids}")
    else:
        if not (light_kind == "error" and isinstance(light_body, dict)
                and light_body.get("code") == "ORDER_REVOKED"):
            violations.append(f"开灯失败原因应为 ORDER_REVOKED，实际 {light_kind}: {light_body}")
        if final_b["status"] != "revoked":
            violations.append(f"开灯被拒后 B 应为 revoked，实际 {final_b['status']}")
        if not revoked_ids or revoked_ids[0] != b_id:
            violations.append(f"撤单在先时 B 应最先被撤，实际撤销 {revoked_ids}")

    # 终态与开灯响应必须一致
    if light_won and isinstance(light_body, dict) and light_body.get("status") != "lit":
        violations.append("开灯 200 响应体状态不是 lit")

    return {
        "round": round_index,
        "winner": "light_first" if light_won else "report_first",
        "light_http": "200" if light_won else (
            light_body.get("code") if isinstance(light_body, dict) else light_kind),
        "revoked_order_ids": revoked_ids,
        "B_final_status": final_b["status"],
        "violations": violations,
        "ok": not violations,
    }


def _deterministic_sequences() -> dict[str, Any]:
    # 顺序一：补报+撤单先提交，随后开灯 -> 必须被拒
    s1 = _setup_classic()
    r1 = ledger.submit_report(s1["C"]["id"], [(1, 40.0)])
    try:
        ledger.light_order(s1["B"]["id"], s1["B"]["voucher_code"])
        seq1_light: Any = {"unexpected": "开灯竟然成功"}
        seq1_ok = False
    except LedgerError as exc:
        seq1_light = exc.to_detail()
        seq1_ok = exc.code == "ORDER_REVOKED"
    seq1 = {
        "ordering": "撤单（补报事务）在先 → 开灯在后",
        "report_revoked_ids": [o["id"] for o in r1["revoked_orders"]],
        "light_response": seq1_light,
        "check_passed": seq1_ok,
    }

    # 顺序二：开灯先提交，补报撤单后发生 -> B 保留，撤 A，可能仍超额（无单可撤）
    s2 = _setup_classic()
    lit = ledger.light_order(s2["B"]["id"], s2["B"]["voucher_code"])
    r2 = ledger.submit_report(s2["C"]["id"], [(1, 40.0)])
    ledger2 = ledger.get_ledger(s2["exhibit"]["id"])
    seq2 = {
        "ordering": "开灯在先 → 补报撤单在后",
        "light_status": lit["status"],
        "report_revoked_ids": [o["id"] for o in r2["revoked_orders"]],
        "protected_order_id": s2["B"]["id"],
        "A_final_status": next(o["status"] for o in ledger2["orders"] if o["id"] == s2["A"]["id"]),
        "B_final_status": next(o["status"] for o in ledger2["orders"] if o["id"] == s2["B"]["id"]),
        "totals": r2["exhibit_totals"],
        "check_passed": (
            lit["status"] == "lit"
            and [o["id"] for o in r2["revoked_orders"]] == [s2["A"]["id"]]
            and r2["exhibit_totals"]["over_limit"] is True  # 撤 A 后 110 > 100，无单可撤
        ),
    }
    return {"report_then_light": seq1, "light_then_report": seq2}


@router.api_route(
    "/race",
    methods=["GET", "POST"],
    summary="演示②：补报撤单 与 凭单开灯 真实并发（多轮，校验不变量）",
)
def demo_race(rounds: int = Query(20, ge=1, le=200, description="并发轮数，每轮使用全新数据")) -> dict[str, Any]:
    """每轮用 Barrier 同时释放两个线程：

    * 线程 R：对已开灯的 C 补报第 1 分钟 40 lux（触发超额撤单）；
    * 线程 L：拿最新未开灯单 B 的凭证请求开灯。

    不变量：开灯事务与撤单事务在 SQLite 写锁上全局串行，
    **要么** B 先变 lit 而被保留（撤单转向 A），
    **要么** B 先变 revoked 而开灯收到 ORDER_REVOKED。
    不允许出现“开灯 200 但单子被撤”或“开灯失败但单子仍是 signed”。
    """
    deterministic = _deterministic_sequences()

    results: list[dict[str, Any]] = []
    # 串行跑每一轮（轮内是真并发），避免把 20*2 个线程再同时放大
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i in range(1, rounds + 1):
            results.append(pool.submit(_one_concurrent_round, i).result())

    light_wins = sum(1 for r in results if r["winner"] == "light_first")
    report_wins = rounds - light_wins
    violations = [v for r in results for v in r["violations"]]
    sample_light = next((r for r in results if r["winner"] == "light_first"), None)
    sample_report = next((r for r in results if r["winner"] == "report_first"), None)

    return {
        "scenario": "report-revocation-vs-lighting-race",
        "rounds": rounds,
        "light_first_wins": light_wins,
        "report_first_wins": report_wins,
        "invariant_violation_count": len(violations),
        "invariant_violations": violations[:20],
        "all_concurrent_rounds_ok": all(r["ok"] for r in results),
        "deterministic_orderings": deterministic,
        "both_deterministic_checks_passed": (
            deterministic["report_then_light"]["check_passed"]
            and deterministic["light_then_report"]["check_passed"]
        ),
        "sample_light_first_round": sample_light,
        "sample_report_first_round": sample_report,
        "rounds_detail": results,
    }
