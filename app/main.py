"""FastAPI 入口：纸本展品亮灯记账服务。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
文档：
    http://localhost:8000/docs
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import __version__, db, ledger
from .demo import router as demo_router
from .errors import LedgerError
from .schemas import (
    ExhibitCreate,
    LightRequest,
    MaintenanceClose,
    MaintenanceOpen,
    OrderCreate,
    ReportCreate,
)

tags_metadata = [
    {"name": "展品与查询", "description": "展品建档、额度台账查询（实耗 / 预留 / 各单状态）"},
    {"name": "亮灯单", "description": "布展员申领、凭单开灯、单据查询"},
    {"name": "补报", "description": "开灯后按单号 + 分钟序号分批补报实测照度"},
    {"name": "维护窗口", "description": "馆员开启/结束展品维护：维护中拒绝新签单与开灯，未开灯单同事务撤销"},
    {"name": "演示场景（可直接在 /docs 试跑）", "description": "迟报撤单、补报与开灯并发、维护窗口竞态的一键剧本"},
]


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="纸本展品 · 定时展柜亮灯记账系统",
    description=(
        "每件纸本展品有累计光照上限（lux·分钟）。\n\n"
        "1. 布展员填计划照度与分钟数申领亮灯单，额度够才签单并**预留**；\n"
        "2. 展柜凭 voucher 请求开灯，单子有效且从未开过灯才放行；\n"
        "3. 开灯后按单号 + 分钟序号分批补报，同分钟取最高实测值，"
        "未报分钟仍按计划照度占用；\n"
        "4. 补报入账后若 **实耗 + 预留 > 上限**，同一事务内从最近签发的"
        "未开灯单开始依次撤销；\n"
        "5. 馆员可为展品开启维护窗口（记录窗口编号与原因）：开启的同一事务内"
        "撤销全部未开灯单并释放预留，维护期间拒绝新签单与凭单开灯，"
        "已开灯单保留实耗、可继续补报，结束维护后恢复；\n"
        "6. 开灯/签单与撤单、维护开启的竞争由 SQLite `BEGIN IMMEDIATE` 写事务"
        "串行化：先提交的一方决定结果。\n\n"
        "👉 打开 `/docs`，找到「演示场景」分组，可直接 Execute 验收剧本。"
    ),
    version=__version__,
    openapi_tags=tags_metadata,
    lifespan=lifespan,
)
app.include_router(demo_router)


@app.exception_handler(LedgerError)
async def ledger_error_handler(_request: Request, exc: LedgerError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": exc.to_detail()})


@app.get("/", tags=["默认"], summary="服务信息")
def root() -> dict:
    return {
        "service": "museum-lighting-ledger",
        "version": __version__,
        "docs": "/docs",
        "health": "/health",
        "demo_endpoints": [
            "/api/demo/late-report",
            "/api/demo/race?rounds=20",
            "/api/demo/maintenance",
            "/api/demo/maintenance-race?rounds=20",
        ],
    }


@app.get("/health", tags=["默认"], summary="健康检查（含 SQLite 连通性）")
def health() -> dict:
    db.init_db()
    with db.read_connection() as conn:
        value = conn.execute("SELECT 1").fetchone()[0]
    return {"status": "ok" if value == 1 else "degraded", "database": db.get_db_path()}


# --------------------------------------------------------------------------- #
# 展品
# --------------------------------------------------------------------------- #
@app.post("/api/exhibits", response_model=None, status_code=201,
          tags=["展品与查询"], summary="建立纸本展品与累计光照上限")
def create_exhibit(payload: ExhibitCreate) -> dict:
    return ledger.create_exhibit(
        name=payload.name,
        lux_minute_limit=payload.lux_minute_limit,
        code=payload.code,
        category=payload.category,
    )


@app.get("/api/exhibits", tags=["展品与查询"], summary="展品列表（含实耗/预留汇总与单状态计数）")
def list_exhibits() -> list[dict]:
    return ledger.list_exhibit_summaries()


@app.get("/api/exhibits/{exhibit_id}/ledger", tags=["展品与查询"],
         summary="额度台账：实耗、预留用量、各单状态与每分钟读数")
def exhibit_ledger(exhibit_id: int) -> dict:
    return ledger.get_ledger(exhibit_id)


# --------------------------------------------------------------------------- #
# 亮灯单
# --------------------------------------------------------------------------- #
@app.post("/api/orders", status_code=201, tags=["亮灯单"],
          summary="申领亮灯单：校验额度并预留 plan_lux × minutes")
def create_order(payload: OrderCreate) -> dict:
    return ledger.create_order(
        exhibit_id=payload.exhibit_id,
        planned_lux=payload.planned_lux,
        minutes=payload.minutes,
        case_code=payload.case_code,
        note=payload.note,
    )


@app.get("/api/orders/{order_id}", tags=["亮灯单"],
         summary="查询单张亮灯单（状态、每分钟最高实测、占用）")
def get_order(order_id: int) -> dict:
    return ledger.get_order(order_id)


@app.post("/api/orders/{order_id}/light", tags=["亮灯单"],
          summary="展柜凭单请求开灯（有效且从未开过灯才放行）")
def light_order(order_id: int, payload: LightRequest) -> dict:
    return ledger.light_order(
        order_id=order_id,
        voucher_code=payload.voucher_code,
        case_code=payload.case_code,
    )


# --------------------------------------------------------------------------- #
# 补报
# --------------------------------------------------------------------------- #
@app.post("/api/reports", tags=["补报"],
          summary="按单号 + 分钟序号分批补报照度（最高值合并，超额则同事务撤单）")
def submit_report(payload: ReportCreate) -> dict:
    return ledger.submit_report(
        order_id=payload.order_id,
        readings=[(item.minute_seq, item.lux) for item in payload.readings],
    )


# --------------------------------------------------------------------------- #
# 维护窗口
# --------------------------------------------------------------------------- #
@app.post("/api/exhibits/{exhibit_id}/maintenance", status_code=201, tags=["维护窗口"],
          summary="开启维护：同一事务撤销全部未开灯单并释放预留，维护中拒签单/开灯")
def open_maintenance(exhibit_id: int, payload: MaintenanceOpen) -> dict:
    return ledger.open_maintenance(
        exhibit_id=exhibit_id,
        reason=payload.reason,
        window_no=payload.window_no,
        opened_by=payload.opened_by,
    )


@app.post("/api/exhibits/{exhibit_id}/maintenance/close", tags=["维护窗口"],
          summary="结束当前维护窗口：签单 / 开灯恢复正常")
def close_maintenance(exhibit_id: int, payload: MaintenanceClose) -> dict:
    return ledger.close_maintenance(exhibit_id=exhibit_id, closed_by=payload.closed_by)


@app.get("/api/exhibits/{exhibit_id}/maintenance", tags=["维护窗口"],
         summary="维护状态查询：当前窗口 + 历史窗口及各自受影响单据")
def maintenance_status(exhibit_id: int) -> dict:
    return ledger.get_maintenance_status(exhibit_id)
