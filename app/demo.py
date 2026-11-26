"""可直接在 /docs 里 “Try it out → Execute” 的验收演示。

* ``late-report``：构造固定数字的迟报撤单场景并回放全过程；
* ``race``：真实多线程并发“补报（可能撤单）vs 凭单开灯”，
  每轮都用全新展品/单据，并校验不变量；另附两个确定性先后顺序样本；
* ``maintenance``：维护窗口全流程确定性剧本（开启→拒签/拒开灯→续报→结束恢复）；
* ``maintenance-race``：真实多线程三方并发“维护开启 vs 凭单开灯 vs 签单”，
  每轮校验不变量；另附三个确定性先后顺序样本。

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


# --------------------------------------------------------------------------- #
# 演示③：维护窗口全流程（确定性剧本）
# --------------------------------------------------------------------------- #
@router.api_route(
    "/maintenance",
    methods=["GET", "POST"],
    summary="演示③：维护窗口全流程（开启→拒签/拒开灯→已开灯单续报→结束恢复）",
)
def demo_maintenance() -> dict[str, Any]:
    """剧本：上限 100；A=20、B=30、C=50 全部签出，C 开灯并按计划补报 m1=10。

    馆员开启维护（记录窗口编号与原因）：同一事务撤销全部未开灯单 B、A（释放 50），
    已开灯的 C 保留实耗。维护期间签单 409、开灯 409，C 继续补报 m2=15 成功；
    结束维护后恢复签单。
    """
    setup = _setup_classic()
    exhibit_id = setup["exhibit"]["id"]
    a_id, b_id, c_id = setup["A"]["id"], setup["B"]["id"], setup["C"]["id"]

    # C 按计划照度在册补报 m1=10（不超额，账面仍 100：实耗10 + 预留90）
    ledger.submit_report(c_id, [(1, 10.0)])

    # 开启维护：同一事务撤销全部未开灯单（B、A），释放 50；C 保留
    opened = ledger.open_maintenance(
        exhibit_id,
        "更换展柜灯管，暂停新签单与开灯",
        window_no=f"MW-DEMO-{secrets.token_hex(3).upper()}",
        opened_by="curator-demo",
    )
    window_no = opened["window"]["window_no"]

    # 维护期间：签单 / 开灯被拒；已开灯的 C 可继续补报
    try:
        ledger.create_order(exhibit_id, 10, 1)
        sign_rejected: Any = {"unexpected": "维护中签单竟然成功"}
        sign_ok = False
    except LedgerError as exc:
        sign_rejected = exc.to_detail()
        sign_ok = exc.code == "EXHIBIT_UNDER_MAINTENANCE"

    try:
        ledger.light_order(b_id, setup["B"]["voucher_code"])
        light_rejected: Any = {"unexpected": "维护中开灯竟然成功"}
        light_ok = False
    except LedgerError as exc:
        light_rejected = exc.to_detail()
        light_ok = exc.code == "ORDER_REVOKED"

    continued = ledger.submit_report(c_id, [(2, 15.0)])
    ledger_during = ledger.get_ledger(exhibit_id)

    # 结束维护 → 恢复签单
    closed = ledger.close_maintenance(exhibit_id, closed_by="curator-demo")
    new_order = ledger.create_order(exhibit_id, 10, 1, note="维护结束后新签 D")
    final_ledger = ledger.get_ledger(exhibit_id)

    affected_ids = [o["order_id"] for o in opened["affected_orders"]]
    checks = [
        _check("维护开启撤销全部未开灯单 [B, A]（最近签发优先）",
               affected_ids == [b_id, a_id], f"affected={affected_ids}"),
        _check("释放预留 50 lux·min，窗口编号与原因已记录",
               opened["window"]["released_lux_min"] == 50.0
               and opened["window"]["window_no"] == window_no
               and "灯管" in opened["window"]["reason"],
               f"released={opened['window']['released_lux_min']}, no={window_no}"),
        _check("已开灯的 C 保留（lit，实耗 10 继续记账）",
               len(opened["kept_lit_orders"]) == 1
               and opened["kept_lit_orders"][0]["order_id"] == c_id
               and opened["kept_lit_orders"][0]["actual_consumption_lux_min"] == 10.0,
               f"kept_lit={opened['kept_lit_orders']}"),
        _check("维护中签单被拒 EXHIBIT_UNDER_MAINTENANCE", sign_ok, f"resp={sign_rejected}"),
        _check("维护中开灯被拒 ORDER_REVOKED（响应携带窗口编号）",
               light_ok and isinstance(light_rejected, dict)
               and light_rejected.get("details", {}).get("revoked_by_window_no") == window_no,
               f"resp={light_rejected}"),
        _check("维护中 C 继续补报 m2=15 成功，实耗 25",
               continued["order"]["actual_consumption_lux_min"] == 25.0,
               f"actual={continued['order']['actual_consumption_lux_min']}"),
        _check("台账显示维护中 + 当前窗口编号",
               ledger_during["maintenance_active"] is True
               and ledger_during["current_maintenance_window"]["window_no"] == window_no,
               f"active={ledger_during['maintenance_active']}, "
               f"window={ledger_during['current_maintenance_window']}"),
        _check("结束维护后窗口 closed 且恢复签单",
               closed["window"]["status"] == "closed" and new_order["status"] == "signed",
               f"window={closed['window']['status']}, new_order={new_order['status']}"),
        _check("最终台账：实耗 25 + 预留 40（C 余 3 分钟 30 + D 10）= 65",
               final_ledger["actual_consumption_lux_min"] == 25.0
               and final_ledger["total_occupied_lux_min"] == 65.0,
               f"actual={final_ledger['actual_consumption_lux_min']}, "
               f"occupied={final_ledger['total_occupied_lux_min']}"),
    ]
    return {
        "scenario": "maintenance-window-lifecycle",
        "setup": {
            "exhibit": setup["exhibit"],
            "orders_before": {
                "A_id": a_id, "B_id": b_id, "C_id": c_id,
                "layout": "A=10lux*2min=20; B=10*3=30; C=10*5=50（已开灯，已报 m1=10）; 合计=100",
            },
        },
        "maintenance_opened": opened,
        "during_maintenance": {
            "sign_rejected_response": sign_rejected,
            "light_rejected_response": light_rejected,
            "continued_report_batch": continued["report_batch_id"],
            "ledger": ledger_during,
        },
        "maintenance_closed": closed,
        "new_order_after_close": {"id": new_order["id"], "status": new_order["status"]},
        "final_ledger": final_ledger,
        "checks": checks,
        "all_checks_passed": all(c["ok"] for c in checks),
    }


# --------------------------------------------------------------------------- #
# 演示④：维护开启 vs 凭单开灯 vs 签单 三方真实并发
# --------------------------------------------------------------------------- #
def _one_maintenance_race_round(round_index: int) -> dict[str, Any]:
    """一轮三方竞态：Barrier 同时释放 维护开启 / B 开灯 / 签新单 D。

    布局：上限 120；A=20、B=30、C=50（C 已开灯），D=10×1 竞争签单。
    三个写事务在 SQLite 写锁上串行，先提交者决定结果。
    """
    s = _setup_classic(limit=120.0)
    exhibit_id = s["exhibit"]["id"]
    a_id, b_id, c_id = s["A"]["id"], s["B"]["id"], s["C"]["id"]
    b_voucher = s["B"]["voucher_code"]

    barrier = threading.Barrier(3)
    outcome: dict[str, Any] = {}

    def maintenance_worker() -> None:
        barrier.wait()
        try:
            outcome["maintenance"] = ("ok", ledger.open_maintenance(
                exhibit_id, "竞态演示：紧急维护", opened_by="curator-race"))
        except LedgerError as exc:  # pragma: no cover - 正常不会失败
            outcome["maintenance"] = ("error", exc.to_detail())
        except Exception as exc:  # pragma: no cover
            outcome["maintenance"] = ("exception", repr(exc))

    def light_worker() -> None:
        barrier.wait()
        try:
            outcome["light"] = ("ok", ledger.light_order(b_id, b_voucher))
        except LedgerError as exc:
            outcome["light"] = ("error", exc.to_detail())
        except Exception as exc:  # pragma: no cover
            outcome["light"] = ("exception", repr(exc))

    def sign_worker() -> None:
        barrier.wait()
        try:
            outcome["sign"] = ("ok", ledger.create_order(
                exhibit_id, 10, 1, note="竞态签单 D"))
        except LedgerError as exc:
            outcome["sign"] = ("error", exc.to_detail())
        except Exception as exc:  # pragma: no cover
            outcome["sign"] = ("exception", repr(exc))

    threads = [
        threading.Thread(target=maintenance_worker, name=f"mnt-{round_index}"),
        threading.Thread(target=light_worker, name=f"light-{round_index}"),
        threading.Thread(target=sign_worker, name=f"sign-{round_index}"),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    alive = [t.name for t in threads if t.is_alive()]

    m_kind, m_body = outcome.get("maintenance", ("missing", None))
    l_kind, l_body = outcome.get("light", ("missing", None))
    s_kind, s_body = outcome.get("sign", ("missing", None))

    affected_ids = [o["order_id"] for o in m_body["affected_orders"]] if m_kind == "ok" else []
    final_ledger = ledger.get_ledger(exhibit_id)
    status_by_id = {o["id"]: o["status"] for o in final_ledger["orders"]}
    d_id = s_body["id"] if s_kind == "ok" else None

    violations: list[str] = []
    if alive:
        violations.append(f"线程未在 30s 内结束: {alive}")
    if m_kind != "ok":
        violations.append(f"维护开启应当成功，实际 {m_kind}: {m_body}")

    # 开灯 vs 维护：L 200 ⇔ B lit 且不被撤；L 409 ⇔ B revoked 且在撤销列表
    if l_kind == "ok":
        if status_by_id.get(b_id) != "lit":
            violations.append(f"开灯成功但 B 最终={status_by_id.get(b_id)}")
        if b_id in affected_ids:
            violations.append("开灯成功的 B 仍被维护撤销")
    else:
        code = l_body.get("code") if isinstance(l_body, dict) else None
        if code != "ORDER_REVOKED":
            violations.append(f"开灯失败应为 ORDER_REVOKED，实际 {l_kind}: {l_body}")
        if status_by_id.get(b_id) != "revoked":
            violations.append(f"开灯被拒后 B 应为 revoked，实际 {status_by_id.get(b_id)}")
        if b_id not in affected_ids:
            violations.append("开灯被拒但 B 不在维护撤销列表")

    # 签单 vs 维护：S 201 ⇔ D 签出后被维护同事务撤销；S 409 ⇔ 维护先生效
    if s_kind == "ok":
        if status_by_id.get(d_id) != "revoked":
            violations.append(f"签单成功但 D 最终={status_by_id.get(d_id)}（应被维护撤销）")
        if d_id not in affected_ids:
            violations.append("签出的 D 不在维护撤销列表")
    else:
        code = s_body.get("code") if isinstance(s_body, dict) else None
        if code != "EXHIBIT_UNDER_MAINTENANCE":
            violations.append(f"签单失败应为 EXHIBIT_UNDER_MAINTENANCE，实际 {s_kind}: {s_body}")

    # 结构性不变量
    if a_id not in affected_ids:
        violations.append("A 未参与竞争，必须被维护撤销")
    if c_id in affected_ids or status_by_id.get(c_id) != "lit":
        violations.append("已开灯的 C 必须保留 lit 且不被撤销")
    if m_kind == "ok" and m_body["window"]["revoked_count"] != len(affected_ids):
        violations.append("窗口 revoked_count 与受影响单据数不一致")
    signed_left = [o["id"] for o in final_ledger["orders"] if o["status"] == "signed"]
    if signed_left:
        violations.append(f"维护生效后不应存在 signed 单: {signed_left}")

    return {
        "round": round_index,
        "light_result": "200" if l_kind == "ok" else (
            l_body.get("code") if isinstance(l_body, dict) else l_kind),
        "sign_result": "201" if s_kind == "ok" else (
            s_body.get("code") if isinstance(s_body, dict) else s_kind),
        "affected_order_ids": affected_ids,
        "B_final_status": status_by_id.get(b_id),
        "D_final_status": status_by_id.get(d_id) if d_id else "not_created",
        "violations": violations,
        "ok": not violations,
    }


def _maintenance_deterministic_sequences() -> dict[str, Any]:
    # ① 维护先提交：开灯 409 ORDER_REVOKED，签单 409 EXHIBIT_UNDER_MAINTENANCE
    s1 = _setup_classic(limit=120.0)
    eid1 = s1["exhibit"]["id"]
    m1 = ledger.open_maintenance(eid1, "确定性样本①：维护先提交")
    try:
        ledger.light_order(s1["B"]["id"], s1["B"]["voucher_code"])
        l1: Any = {"unexpected": "开灯竟然成功"}
        l1_ok = False
    except LedgerError as exc:
        l1 = exc.to_detail()
        l1_ok = exc.code == "ORDER_REVOKED"
    try:
        ledger.create_order(eid1, 10, 1)
        g1: Any = {"unexpected": "签单竟然成功"}
        g1_ok = False
    except LedgerError as exc:
        g1 = exc.to_detail()
        g1_ok = exc.code == "EXHIBIT_UNDER_MAINTENANCE"
    seq1 = {
        "ordering": "维护先提交 → 开灯 / 签单在后",
        "affected_order_ids": [o["order_id"] for o in m1["affected_orders"]],
        "light_response": l1,
        "sign_response": g1,
        "check_passed": (
            l1_ok and g1_ok
            and [o["order_id"] for o in m1["affected_orders"]] == [s1["B"]["id"], s1["A"]["id"]]
        ),
    }

    # ② 开灯先提交：B 保留 lit，维护只撤 A；随后签单被拒
    s2 = _setup_classic(limit=120.0)
    eid2 = s2["exhibit"]["id"]
    lit2 = ledger.light_order(s2["B"]["id"], s2["B"]["voucher_code"])
    m2 = ledger.open_maintenance(eid2, "确定性样本②：开灯先提交")
    try:
        ledger.create_order(eid2, 10, 1)
        g2_ok = False
    except LedgerError as exc:
        g2_ok = exc.code == "EXHIBIT_UNDER_MAINTENANCE"
    seq2 = {
        "ordering": "开灯先提交 → 维护在后 → 签单最后被拒",
        "light_status": lit2["status"],
        "affected_order_ids": [o["order_id"] for o in m2["affected_orders"]],
        "kept_lit_order_ids": [o["order_id"] for o in m2["kept_lit_orders"]],
        "sign_rejected_with_maintenance": g2_ok,
        "check_passed": (
            lit2["status"] == "lit"
            and [o["order_id"] for o in m2["affected_orders"]] == [s2["A"]["id"]]
            and s2["B"]["id"] in [o["order_id"] for o in m2["kept_lit_orders"]]
            and g2_ok
        ),
    }

    # ③ 签单先提交：D 签出，随后维护把 D 一并撤销（先提交维护的一方决定结果）
    s3 = _setup_classic(limit=120.0)
    eid3 = s3["exhibit"]["id"]
    d3 = ledger.create_order(eid3, 10, 1, note="确定性样本③：签单先提交")
    m3 = ledger.open_maintenance(eid3, "确定性样本③：维护随后提交")
    d3_final = ledger.get_order(d3["id"])
    seq3 = {
        "ordering": "签单先提交 → 维护在后（新签的 D 被维护同一事务撤销）",
        "signed_order_id": d3["id"],
        "affected_order_ids": [o["order_id"] for o in m3["affected_orders"]],
        "D_final_status": d3_final["status"],
        "D_revoked_by_window_no": d3_final["revoked_by_window_no"],
        "check_passed": (
            d3_final["status"] == "revoked"
            and d3["id"] in [o["order_id"] for o in m3["affected_orders"]]
            and d3_final["revoked_by_window_no"] == m3["window"]["window_no"]
        ),
    }
    return {"maintenance_first": seq1, "light_first": seq2, "sign_first": seq3}


@router.api_route(
    "/maintenance-race",
    methods=["GET", "POST"],
    summary="演示④：维护开启 vs 凭单开灯 vs 签单 三方真实并发（多轮，校验不变量）",
)
def demo_maintenance_race(
    rounds: int = Query(20, ge=1, le=200, description="并发轮数，每轮使用全新数据"),
) -> dict[str, Any]:
    """每轮用 Barrier 同时释放三个线程：

    * 线程 M：为展品开启维护窗口（同事务撤销全部未开灯单）；
    * 线程 L：拿未开灯单 B 的凭证请求开灯；
    * 线程 S：尝试签一张新单 D。

    不变量（三个写事务在 SQLite 写锁上全局串行，先提交者决定结果）：

    1. 开灯 200 ⇔ B 最终 lit 且不在撤销列表；开灯 409 ⇔ B revoked 且在撤销列表；
    2. 签单 201 ⇔ D 签出后被维护事务一并撤销（最终 revoked）；
       签单 409 ``EXHIBIT_UNDER_MAINTENANCE`` ⇔ 维护先生效，D 不存在；
    3. 已开灯的 C 永远保留 lit；维护生效后不存在 signed 单。
    """
    deterministic = _maintenance_deterministic_sequences()

    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i in range(1, rounds + 1):
            results.append(pool.submit(_one_maintenance_race_round, i).result())

    light_ok_rounds = sum(1 for r in results if r["light_result"] == "200")
    sign_ok_rounds = sum(1 for r in results if r["sign_result"] == "201")
    violations = [v for r in results for v in r["violations"]]

    return {
        "scenario": "maintenance-open-vs-light-vs-sign-race",
        "rounds": rounds,
        "light_committed_first_rounds": light_ok_rounds,
        "maintenance_blocked_light_rounds": rounds - light_ok_rounds,
        "sign_committed_first_rounds": sign_ok_rounds,
        "maintenance_blocked_sign_rounds": rounds - sign_ok_rounds,
        "invariant_violation_count": len(violations),
        "invariant_violations": violations[:20],
        "all_concurrent_rounds_ok": all(r["ok"] for r in results),
        "deterministic_orderings": deterministic,
        "all_deterministic_checks_passed": all(
            s["check_passed"] for s in deterministic.values()
        ),
        "sample_round": results[0] if results else None,
        "rounds_detail": results,
    }
