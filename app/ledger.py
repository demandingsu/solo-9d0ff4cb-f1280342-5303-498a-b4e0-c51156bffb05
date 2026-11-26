"""核心记账领域逻辑（与 HTTP 框架无关，可被测试 / Demo / 脚本直接调用）。

占用口径（单位均为 lux·分钟）
-----------------------------
* ``signed``  已签单未开灯：``预留 = 计划照度 × 分钟数``，实耗 0；
* ``lit``     已开灯：
    - 已补报的分钟：实耗 = 每分钟历史最高实测值之和；
    - 未补报的分钟：仍按计划照度预留；
* ``revoked`` 已撤销：实耗 / 预留均为 0。

总占用 = 实耗 + 预留。签单时要求 ``总占用 + 本单计划量 <= 上限``；
补报提交后若超限，在同一个 ``BEGIN IMMEDIATE`` 事务内，从最近签发的
``signed`` 单开始（按 id 倒序）逐单撤销，直到回到上限内或没有可撤单。
"""
from __future__ import annotations

import secrets
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable

from . import config, db
from .errors import LedgerError

STATUS_LABELS = {
    "signed": "已签单·待开灯",
    "lit": "已开灯",
    "revoked": "已撤销",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def r6(value: float | int | None) -> float:
    if value is None:
        return 0.0
    return round(float(value) + 0.0, config.ROUND_DIGITS)


# --------------------------------------------------------------------------- #
# 展品
# --------------------------------------------------------------------------- #
def create_exhibit(
    name: str,
    lux_minute_limit: float,
    *,
    code: str | None = None,
    category: str = "paper",
) -> dict[str, Any]:
    db.init_db()
    ts = now_iso()
    with db.immediate_transaction() as conn:
        try:
            cur = conn.execute(
                """INSERT INTO exhibits(code, name, category, lux_minute_limit, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (code, name, category, float(lux_minute_limit), ts),
            )
        except sqlite3.IntegrityError as exc:
            raise LedgerError(
                "EXHIBIT_CODE_EXISTS",
                f"展品编号 {code!r} 已存在",
                status_code=409,
            ) from exc
        exhibit_id = cur.lastrowid
        row = conn.execute("SELECT * FROM exhibits WHERE id=?", (exhibit_id,)).fetchone()
    return dict(row)


def list_exhibits() -> list[dict[str, Any]]:
    db.init_db()
    with db.read_connection() as conn:
        rows = conn.execute("SELECT * FROM exhibits ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def list_exhibit_summaries() -> list[dict[str, Any]]:
    """展品列表 + 每个展品的实耗/预留/单状态计数，方便总览查询。"""
    summaries: list[dict[str, Any]] = []
    for exhibit in list_exhibits():
        ledger_view = get_ledger(exhibit["id"])
        status_counts = {"signed": 0, "lit": 0, "revoked": 0}
        for order in ledger_view["orders"]:
            status_counts[order["status"]] = status_counts.get(order["status"], 0) + 1
        summaries.append({
            **exhibit,
            "actual_consumption_lux_min": ledger_view["actual_consumption_lux_min"],
            "reserved_lux_min": ledger_view["reserved_lux_min"],
            "total_occupied_lux_min": ledger_view["total_occupied_lux_min"],
            "remaining_quota_lux_min": ledger_view["remaining_quota_lux_min"],
            "over_limit": ledger_view["over_limit"],
            "order_status_counts": status_counts,
        })
    return summaries


def _get_exhibit_row(conn: sqlite3.Connection, exhibit_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM exhibits WHERE id=?", (exhibit_id,)).fetchone()
    if row is None:
        raise LedgerError("EXHIBIT_NOT_FOUND", f"展品 {exhibit_id} 不存在", status_code=404)
    return row


# --------------------------------------------------------------------------- #
# 占用计算
# --------------------------------------------------------------------------- #
_AGGREGATE_SQL = """
SELECT o.*,
       COALESCE((SELECT SUM(m.max_lux)
                   FROM minute_readings m
                  WHERE m.order_id = o.id), 0.0) AS actual_sum,
       (SELECT COUNT(*)
          FROM minute_readings m
         WHERE m.order_id = o.id)               AS reported_count
  FROM orders o
 WHERE o.exhibit_id = ?
 ORDER BY o.id DESC
"""


def _order_amounts(row: sqlite3.Row | dict[str, Any]) -> tuple[float, float]:
    """返回某张单的 (实耗, 预留)。"""
    status = row["status"]
    planned_total = float(row["planned_lux"]) * int(row["minutes"])
    if status == "revoked":
        return 0.0, 0.0
    if status == "signed":
        return 0.0, planned_total
    # lit
    keys = row.keys()
    actual = float(row["actual_sum"]) if "actual_sum" in keys and row["actual_sum"] is not None else 0.0
    reported_count = int(row["reported_count"]) if "reported_count" in keys and row["reported_count"] is not None else 0
    unreported = max(0, int(row["minutes"]) - reported_count)
    reserved = float(row["planned_lux"]) * unreported
    return actual, reserved


def _totals(conn: sqlite3.Connection, exhibit_id: int) -> tuple[float, float, list[sqlite3.Row]]:
    rows = conn.execute(_AGGREGATE_SQL, (exhibit_id,)).fetchall()
    actual = 0.0
    reserved = 0.0
    for row in rows:
        a, r = _order_amounts(row)
        actual += a
        reserved += r
    return r6(actual), r6(reserved), rows


def _readings_map(conn: sqlite3.Connection, exhibit_id: int) -> dict[int, list[dict[str, Any]]]:
    rows = conn.execute(
        """
        SELECT m.order_id, m.minute_seq, m.max_lux, m.report_count, m.updated_at
          FROM minute_readings m
          JOIN orders o ON o.id = m.order_id
         WHERE o.exhibit_id = ?
         ORDER BY m.order_id, m.minute_seq
        """,
        (exhibit_id,),
    ).fetchall()
    grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        item = dict(row)
        item["max_lux"] = r6(item["max_lux"])
        grouped[row["order_id"]].append(item)
    return grouped


def _serialize_order(
    row: sqlite3.Row | dict[str, Any],
    readings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    d = dict(row)
    actual, reserved = _order_amounts(row)
    minutes = int(d["minutes"])
    reported_count = int(d.get("reported_count") or 0)
    planned_total = float(d["planned_lux"]) * minutes
    out: dict[str, Any] = {
        "id": d["id"],
        "order_no": d["order_no"],
        "voucher_code": d["voucher_code"],
        "exhibit_id": d["exhibit_id"],
        "case_code": d["case_code"],
        "note": d["note"],
        "planned_lux": r6(d["planned_lux"]),
        "minutes": minutes,
        "planned_total_lux_min": r6(planned_total),
        "status": d["status"],
        "status_label": STATUS_LABELS[d["status"]],
        "reported_minute_count": reported_count,
        "actual_consumption_lux_min": r6(actual),
        "reserved_lux_min": r6(reserved),
        "occupied_lux_min": r6(actual + reserved),
        "signed_at": d["signed_at"],
        "lit_at": d["lit_at"],
        "revoked_at": d["revoked_at"],
        "revoke_reason": d["revoke_reason"],
        "revoked_by_batch_id": d["revoked_by_batch_id"],
        "readings": readings or [],
    }
    return out


def get_ledger(exhibit_id: int) -> dict[str, Any]:
    """查询展品的实耗、预留与全部单子状态。"""
    db.init_db()
    with db.read_connection() as conn:
        exhibit = _get_exhibit_row(conn, exhibit_id)
        actual, reserved, rows = _totals(conn, exhibit_id)
        readings_map = _readings_map(conn, exhibit_id)
        orders = [_serialize_order(row, readings_map.get(row["id"], [])) for row in rows]

    limit = float(exhibit["lux_minute_limit"])
    occupied = r6(actual + reserved)
    return {
        "exhibit": {
            "id": exhibit["id"],
            "code": exhibit["code"],
            "name": exhibit["name"],
            "category": exhibit["category"],
            "lux_minute_limit": r6(limit),
            "created_at": exhibit["created_at"],
        },
        "actual_consumption_lux_min": actual,
        "reserved_lux_min": reserved,
        "total_occupied_lux_min": occupied,
        "remaining_quota_lux_min": r6(limit - occupied),
        "over_limit": occupied > limit + config.EPS,
        "order_count": len(orders),
        "orders": orders,
    }


def get_order(order_id: int) -> dict[str, Any]:
    db.init_db()
    with db.read_connection() as conn:
        row = conn.execute(_AGGREGATE_SQL.replace("WHERE o.exhibit_id = ?", "WHERE o.id = ?"),
                           (order_id,)).fetchone()
        if row is None:
            raise LedgerError("ORDER_NOT_FOUND", f"亮灯单 {order_id} 不存在", status_code=404)
        reading_rows = conn.execute(
            "SELECT minute_seq, max_lux, report_count, updated_at "
            "FROM minute_readings WHERE order_id=? ORDER BY minute_seq",
            (order_id,),
        ).fetchall()
        readings = []
        for rr in reading_rows:
            item = dict(rr)
            item["max_lux"] = r6(item["max_lux"])
            readings.append(item)
        return _serialize_order(row, readings)


# --------------------------------------------------------------------------- #
# 签单 + 预留
# --------------------------------------------------------------------------- #
def _new_order_no(conn: sqlite3.Connection) -> str:
    for _ in range(5):
        candidate = "LO-" + datetime.now(timezone.utc).strftime("%Y%m%d") + "-" + secrets.token_hex(3).upper()
        exists = conn.execute("SELECT 1 FROM orders WHERE order_no=?", (candidate,)).fetchone()
        if not exists:
            return candidate
    raise LedgerError("ORDER_NO_GEN_FAILED", "生成单号失败，请重试", status_code=500)


def create_order(
    exhibit_id: int,
    planned_lux: float,
    minutes: int,
    *,
    case_code: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """额度足够才签单，并把计划量全额预留。"""
    db.init_db()
    planned_total = float(planned_lux) * int(minutes)
    with db.immediate_transaction() as conn:
        exhibit = _get_exhibit_row(conn, exhibit_id)
        limit = float(exhibit["lux_minute_limit"])
        actual, reserved, _ = _totals(conn, exhibit_id)
        occupied = actual + reserved
        if occupied + planned_total > limit + config.EPS:
            raise LedgerError(
                "QUOTA_EXCEEDED",
                "累计光照额度不足，无法签单",
                status_code=409,
                details={
                    "exhibit_id": exhibit_id,
                    "lux_minute_limit": r6(limit),
                    "actual_consumption_lux_min": r6(actual),
                    "reserved_lux_min": r6(reserved),
                    "occupied_lux_min": r6(occupied),
                    "requested_planned_lux": r6(planned_lux),
                    "requested_minutes": minutes,
                    "requested_lux_min": r6(planned_total),
                    "available_quota_lux_min": r6(limit - occupied),
                },
            )

        order_no = _new_order_no(conn)
        voucher = secrets.token_hex(6)
        ts = now_iso()
        try:
            cur = conn.execute(
                """INSERT INTO orders(order_no, voucher_code, exhibit_id, case_code, note,
                                     planned_lux, minutes, status, signed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'signed', ?)""",
                (order_no, voucher, exhibit_id, case_code, note,
                 float(planned_lux), int(minutes), ts),
            )
        except sqlite3.IntegrityError as exc:  # 凭证/单号极小概率碰撞
            raise LedgerError("ORDER_CREATE_CONFLICT", "签单冲突，请重试", status_code=409) from exc
        order_id = cur.lastrowid
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        return _serialize_order(row, [])


# --------------------------------------------------------------------------- #
# 凭单开灯
# --------------------------------------------------------------------------- #
def light_order(
    order_id: int,
    voucher_code: str,
    *,
    case_code: str | None = None,
) -> dict[str, Any]:
    """单子有效（存在、凭证匹配、signed）且从未开过灯才放行。"""
    db.init_db()
    with db.immediate_transaction() as conn:
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise LedgerError("ORDER_NOT_FOUND", f"亮灯单 {order_id} 不存在", status_code=404)
        if not voucher_code or not secrets.compare_digest(str(row["voucher_code"]), str(voucher_code)):
            raise LedgerError("VOUCHER_INVALID", "亮灯凭证无效，拒绝开灯", status_code=403)
        if case_code and row["case_code"] and case_code != row["case_code"]:
            raise LedgerError(
                "CASE_MISMATCH",
                "展柜编号与签单展柜不一致，拒绝开灯",
                status_code=409,
                details={"order_case_code": row["case_code"], "request_case_code": case_code},
            )
        if row["status"] == "lit":
            raise LedgerError(
                "ORDER_ALREADY_LIT",
                "该单已开过灯，不能重复开灯",
                status_code=409,
                details={"order_id": order_id, "lit_at": row["lit_at"]},
            )
        if row["status"] == "revoked":
            raise LedgerError(
                "ORDER_REVOKED",
                "该单已因累计光照超额被撤销，拒绝开灯",
                status_code=409,
                details={"order_id": order_id, "revoked_at": row["revoked_at"],
                         "revoke_reason": row["revoke_reason"]},
            )

        ts = now_iso()
        cur = conn.execute(
            "UPDATE orders SET status='lit', lit_at=? "
            "WHERE id=? AND status='signed' AND voucher_code=?",
            (ts, order_id, voucher_code),
        )
        if cur.rowcount != 1:
            # 并发下被别的事务抢先改了状态（理论上 IMMEDIATE 锁内不会发生）
            fresh = conn.execute("SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()
            raise LedgerError(
                "ORDER_STATE_CONFLICT",
                "开灯状态竞争失败，请刷新后确认",
                status_code=409,
                details={"current_status": fresh["status"] if fresh else None},
            )
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        return _serialize_order(row, [])


# --------------------------------------------------------------------------- #
# 分批补报 + 最高值合并 + 超额撤单（同一事务）
# --------------------------------------------------------------------------- #
Reading = tuple[int, float]


def submit_report(order_id: int, readings: Iterable[Reading]) -> dict[str, Any]:
    db.init_db()
    items = list(readings)
    if not items:
        raise LedgerError("EMPTY_REPORT", "补报内容不能为空", status_code=422)

    with db.immediate_transaction() as conn:
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise LedgerError("ORDER_NOT_FOUND", f"亮灯单 {order_id} 不存在", status_code=404)
        if row["status"] != "lit":
            raise LedgerError(
                "REPORT_ONLY_FOR_LIT_ORDER",
                "只有已开灯的单子才能补报照度",
                status_code=409,
                details={"order_id": order_id, "status": row["status"],
                         "status_label": STATUS_LABELS[row["status"]]},
            )

        minutes = int(row["minutes"])
        bad_minutes = sorted({int(m) for m, _ in items if int(m) < 1 or int(m) > minutes})
        if bad_minutes:
            raise LedgerError(
                "MINUTE_OUT_OF_RANGE",
                f"分钟序号必须在 1..{minutes} 之间",
                status_code=422,
                details={"order_id": order_id, "minutes": minutes,
                         "invalid_minute_seq": bad_minutes},
            )
        bad_lux = [lux for _, lux in items if lux is None or float(lux) < 0]
        if bad_lux:
            raise LedgerError("LUX_INVALID", "照度必须是非负数", status_code=422)

        ts = now_iso()
        batch_cur = conn.execute(
            "INSERT INTO report_batches(order_id, received_at, item_count) VALUES (?, ?, ?)",
            (order_id, ts, len(items)),
        )
        batch_id = batch_cur.lastrowid

        conn.executemany(
            "INSERT INTO reading_observations(batch_id, order_id, minute_seq, lux, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [(batch_id, order_id, int(seq), float(lux), ts) for seq, lux in items],
        )

        # 本批次内同一分钟多条：先在批次内取 max 与条数
        batch_max: dict[int, float] = {}
        batch_count: dict[int, int] = defaultdict(int)
        for seq, lux in items:
            seq = int(seq)
            lux = float(lux)
            batch_count[seq] += 1
            if seq not in batch_max or lux > batch_max[seq]:
                batch_max[seq] = lux

        for seq, max_lux in batch_max.items():
            conn.execute(
                """
                INSERT INTO minute_readings(order_id, minute_seq, max_lux, report_count, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(order_id, minute_seq) DO UPDATE SET
                    max_lux      = MAX(minute_readings.max_lux, excluded.max_lux),
                    report_count = minute_readings.report_count + excluded.report_count,
                    updated_at   = excluded.updated_at
                """,
                (order_id, seq, max_lux, batch_count[seq], ts),
            )

        exhibit_id = int(row["exhibit_id"])
        exhibit = _get_exhibit_row(conn, exhibit_id)
        limit = float(exhibit["lux_minute_limit"])

        # 补报与撤单一起生效：在本事务内循环撤销最近签发的未开灯单
        revoked: list[dict[str, Any]] = []
        while True:
            actual, reserved, _ = _totals(conn, exhibit_id)
            occupied = actual + reserved
            if occupied <= limit + config.EPS:
                break
            victim = conn.execute(
                "SELECT * FROM orders WHERE exhibit_id=? AND status='signed' "
                "ORDER BY id DESC LIMIT 1",
                (exhibit_id,),
            ).fetchone()
            if victim is None:
                break  # 无单可撤：已发生的实耗保留，允许账面超额

            freed = float(victim["planned_lux"]) * int(victim["minutes"])
            reason = (
                f"补报批次 #{batch_id} 入账后总占用 {r6(occupied)} lux·min "
                f"超过上限 {r6(limit)} lux·min，按最近签发未开灯单优先撤销"
            )
            revoke_ts = now_iso()
            cur = conn.execute(
                "UPDATE orders SET status='revoked', revoked_at=?, revoke_reason=?, "
                "revoked_by_batch_id=? WHERE id=? AND status='signed'",
                (revoke_ts, reason, batch_id, victim["id"]),
            )
            if cur.rowcount != 1:
                raise LedgerError(
                    "REVOKE_CONFLICT",
                    "撤单时状态发生竞争，事务回滚",
                    status_code=409,
                    details={"order_id": victim["id"]},
                )
            revoked.append({
                "id": victim["id"],
                "order_no": victim["order_no"],
                "exhibit_id": victim["exhibit_id"],
                "planned_lux": r6(victim["planned_lux"]),
                "minutes": victim["minutes"],
                "freed_lux_min": r6(freed),
                "revoked_at": revoke_ts,
                "revoke_reason": reason,
            })

        actual, reserved, order_rows = _totals(conn, exhibit_id)
        occupied = r6(actual + reserved)

        merged_rows = conn.execute(
            "SELECT minute_seq, max_lux, report_count, updated_at "
            "FROM minute_readings WHERE order_id=? ORDER BY minute_seq",
            (order_id,),
        ).fetchall()
        merged = []
        for mr in merged_rows:
            d = dict(mr)
            d["max_lux"] = r6(d["max_lux"])
            merged.append(d)

        target = next((o for o in order_rows if o["id"] == order_id), None)
        order_summary = _serialize_order(target, merged) if target is not None else None

        return {
            "report_batch_id": batch_id,
            "order_id": order_id,
            "received_items": len(items),
            "merged_minute_readings": merged,
            "order": order_summary,
            "revoked_orders": revoked,
            "exhibit_totals": {
                "exhibit_id": exhibit_id,
                "lux_minute_limit": r6(limit),
                "actual_consumption_lux_min": actual,
                "reserved_lux_min": reserved,
                "total_occupied_lux_min": occupied,
                "remaining_quota_lux_min": r6(limit - occupied),
                "over_limit": occupied > limit + config.EPS,
            },
        }
