"""SQLite 连接、表结构与事务辅助。

并发正确性的关键点：
* 每个业务调用使用独立连接；
* 所有写事务显式 ``BEGIN IMMEDIATE``，在事务开始即取得写锁，
  SQLite 据此把所有“签单”“开灯”“补报+撤单”“维护开启/结束”事务全局串行化
  （即使将来用多个 uvicorn 进程也成立）；
* ``busy_timeout`` 让抢锁方排队等待而不是立刻收到 SQLITE_BUSY；
* 开灯使用带 ``status='signed'`` 条件的 UPDATE 并核对 rowcount，
  与撤单事务竞争时必有唯一赢家。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from . import config

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS exhibits (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    code               TEXT UNIQUE,
    name               TEXT NOT NULL,
    category           TEXT NOT NULL DEFAULT 'paper',
    lux_minute_limit   REAL NOT NULL CHECK (lux_minute_limit > 0),
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no              TEXT NOT NULL UNIQUE,
    voucher_code          TEXT NOT NULL UNIQUE,
    exhibit_id            INTEGER NOT NULL REFERENCES exhibits(id),
    case_code             TEXT,
    note                  TEXT,
    planned_lux           REAL NOT NULL CHECK (planned_lux >= 0),
    minutes               INTEGER NOT NULL CHECK (minutes > 0),
    status                TEXT NOT NULL DEFAULT 'signed'
                              CHECK (status IN ('signed', 'lit', 'revoked')),
    signed_at             TEXT NOT NULL,
    lit_at                TEXT,
    revoked_at            TEXT,
    revoke_reason         TEXT,
    revoked_by_batch_id   INTEGER
);

CREATE INDEX IF NOT EXISTS idx_orders_exhibit_id ON orders(exhibit_id, id);
CREATE INDEX IF NOT EXISTS idx_orders_revocable
    ON orders(exhibit_id, status, id DESC);

CREATE TABLE IF NOT EXISTS report_batches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     INTEGER NOT NULL REFERENCES orders(id),
    received_at  TEXT NOT NULL,
    item_count   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS reading_observations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id     INTEGER NOT NULL REFERENCES report_batches(id),
    order_id     INTEGER NOT NULL REFERENCES orders(id),
    minute_seq   INTEGER NOT NULL,
    lux          REAL NOT NULL CHECK (lux >= 0),
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_observations_order_minute
    ON reading_observations(order_id, minute_seq);

-- 每张单、每一分钟只保留“最高实测值”以及累计上报条数
CREATE TABLE IF NOT EXISTS minute_readings (
    order_id      INTEGER NOT NULL REFERENCES orders(id),
    minute_seq    INTEGER NOT NULL,
    max_lux       REAL NOT NULL CHECK (max_lux >= 0),
    report_count  INTEGER NOT NULL DEFAULT 1,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (order_id, minute_seq)
);

-- 展品维护窗口：馆员开启/结束维护，记录窗口编号与原因。
-- 开启的同一事务内撤销该展品全部未开灯单并释放预留；
-- 窗口 open 期间拒绝新签单与凭单开灯，已开灯单保留实耗、可继续补报。
CREATE TABLE IF NOT EXISTS maintenance_windows (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    window_no         TEXT NOT NULL UNIQUE,
    exhibit_id        INTEGER NOT NULL REFERENCES exhibits(id),
    reason            TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'open'
                          CHECK (status IN ('open', 'closed')),
    opened_by         TEXT,
    closed_by         TEXT,
    opened_at         TEXT NOT NULL,
    closed_at         TEXT,
    revoked_count     INTEGER NOT NULL DEFAULT 0,
    released_lux_min  REAL NOT NULL DEFAULT 0.0
);

-- 同一展品同一时间只允许一个进行中的维护窗口
CREATE UNIQUE INDEX IF NOT EXISTS idx_maintenance_one_open_per_exhibit
    ON maintenance_windows(exhibit_id) WHERE status = 'open';

CREATE INDEX IF NOT EXISTS idx_maintenance_exhibit
    ON maintenance_windows(exhibit_id, id DESC);

-- 维护开启时被撤销的未开灯单（受影响单据台账）
CREATE TABLE IF NOT EXISTS maintenance_revocations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    window_id      INTEGER NOT NULL REFERENCES maintenance_windows(id),
    order_id       INTEGER NOT NULL REFERENCES orders(id),
    freed_lux_min  REAL NOT NULL,
    revoked_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_maintenance_revocations_window
    ON maintenance_revocations(window_id, id);
"""

# 旧版本账库（无维护窗口功能时创建）需要补列/补表的前向迁移
_MIGRATIONS = (
    # orders 记录“被哪个维护窗口撤销”（补报撤单仍用 revoked_by_batch_id）
    ("orders", "revoked_by_window_id",
     "ALTER TABLE orders ADD COLUMN revoked_by_window_id INTEGER"),
)

_db_path: str | None = None
_initialized = False


def configure(path: str | None = None) -> None:
    """允许测试 / 应用启动时显式指定数据库路径。"""
    global _db_path, _initialized
    _db_path = path
    _initialized = False


def get_db_path() -> str:
    return _db_path or config.DATABASE_PATH


def connect() -> sqlite3.Connection:
    """新建一个自动提交模式的连接（事务由调用方显式管理）。"""
    path = get_db_path()
    if path != ":memory:":
        config.ensure_db_dir(path)
    conn = sqlite3.connect(
        path,
        timeout=config.DB_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,  # autocommit；手动 BEGIN/COMMIT
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(config.DB_BUSY_TIMEOUT_MS)}")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """对旧账库做幂等的前向迁移（补缺失列）。"""
    for table, column, ddl in _MIGRATIONS:
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(ddl)


def init_db() -> None:
    """建表、迁移并启用 WAL（幂等）。"""
    global _initialized
    if _initialized:
        return
    path = get_db_path()
    if path != ":memory:":
        config.ensure_db_dir(path)
    conn = connect()
    try:
        # WAL 只对文件库有意义；内存库保持默认即可
        if path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA_SQL)
        _migrate(conn)
    finally:
        conn.close()
    _initialized = True


@contextmanager
def immediate_transaction() -> Iterator[sqlite3.Connection]:
    """运行一个 ``BEGIN IMMEDIATE`` 写事务，异常时整体回滚。"""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


@contextmanager
def read_connection() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()
