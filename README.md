# 纸本展品 · 定时展柜亮灯记账系统

布展员为定时展柜中的纸本展品申领亮灯单（计划照度 lux × 亮灯分钟），
FastAPI 提供接口，SQLite 记账。每件展品有累计光照上限（lux·分钟），
系统负责签单预留、凭单开灯、分批补报、最高值合并、迟报触发撤单，
并正确处理“补报撤单 vs 凭单开灯”的并发竞争。

---

## 1. 已完成的功能（对照需求）

| 需求 | 实现 |
| --- | --- |
| FastAPI 接口 + SQLite 记账 | `app/main.py` 全部接口；标准库 `sqlite3`，库文件落在 `/data/ledger.db`（Compose 命名卷） |
| 每件展品累计光照上限（lux·min） | `exhibits.lux_minute_limit`，建档时校验 > 0 |
| 额度够才签单并预留 | `POST /api/orders` 在 `BEGIN IMMEDIATE` 事务内核对 `实耗+预留+本单计划量 ≤ 上限`，不足返回 `409 QUOTA_EXCEEDED` 及额度明细；够则单据 `signed`，预留 `planned_lux × minutes` |
| 凭单开灯，有效且从未开过才放行 | `POST /api/orders/{id}/light` 校验单号、`voucher_code`、展柜号与状态；`lit` 重复开灯 → `409 ORDER_ALREADY_LIT`，`revoked` → `409 ORDER_REVOKED`，凭证错 → `403` |
| 按单号 + 分钟序号分批补报 | `POST /api/reports`，body 含 `order_id` 与 `readings:[{minute_seq,lux}]`，可任意分批；原始上报逐笔落 `reading_observations`，批次落 `report_batches` |
| 每分钟取最高实测值 | `minute_readings` 以 `(order_id, minute_seq)` 为主键，upsert 用 `MAX(old, new)`；同批重复分钟先在批内取 max |
| 未报分钟仍按计划照度占用 | `lit` 单预留 = `planned_lux × (minutes − 已报分钟数)` |
| 补报照实入账 | 已报分钟实耗 = 各分钟历史最高值之和；实测低于计划会释放差额，高于计划会推高总占用 |
| 超额则从最近签发的未开灯单依次撤销 | 同一事务内按 `orders.id DESC`（即签发顺序倒序）只挑 `status='signed'` 的单逐张撤销并记录原因/关联批次，直到 `实耗+预留 ≤ 上限` 或无单可撤 |
| 补报和撤单一起生效 | 批次写入、max 合并、循环撤单全部在**同一个 `BEGIN IMMEDIATE` 事务**，任何异常整体回滚 |
| 开灯在先保留该单，撤单在先拒绝开灯 | 开灯与撤单均为 SQLite 写事务，数据库级全局串行；开灯用 `UPDATE ... WHERE status='signed'` 条件更新。先提交者决定结果，只有两种合法终态（详见第 5 节） |
| 查询返回实耗、预留、各单状态 | `GET /api/exhibits/{id}/ledger` 返回 `actual_consumption_lux_min`、`reserved_lux_min`、`total_occupied_lux_min`、`remaining_quota_lux_min`、`over_limit` 及每张单的状态/读数/占用；另有 `GET /api/orders/{id}`、`GET /api/exhibits` |
| Docker Compose 启动 | `docker-compose.yml` + `Dockerfile`（python:3.11-slim、非 root、healthcheck、命名卷持久化） |
| 从 `/docs` 试跑两个验收场景 | 内置两个一键演示接口（GET/POST 均可）：`/api/demo/late-report`、`/api/demo/race?rounds=20`，Swagger UI 上直接 Execute |

### 占用口径

```
signed  ：实耗 0；预留 = 计划照度 × 全部分钟
lit     ：实耗 = Σ 每分钟历史最高实测 lux
          预留 = 计划照度 × 尚未补报的分钟数
revoked ：实耗 0、预留 0（仅未开灯单可被撤，故不会有已发生读数）

总占用 = 实耗 + 预留
```

无单可撤时允许 `over_limit=true`：灯已经开过、实测已经发生，不能通过删单抹掉实耗，
系统如实保留超额账面（这是需求明确给出的终止条件之一）。

---

## 2. 目录结构

```
/workspace
├── app/
│   ├── main.py        # FastAPI 路由、异常处理、lifespan 建表
│   ├── ledger.py      # 核心领域逻辑：签单/开灯/补报/ max 合并/撤单/台账
│   ├── db.py          # SQLite 连接、schema、BEGIN IMMEDIATE 事务
│   ├── schemas.py     # Pydantic 请求模型与 /docs 示例
│   ├── demo.py        # /docs 一键演示：迟报撤单 + 真并发竞赛
│   ├── errors.py      # LedgerError → 统一 JSON 错误
│   └── config.py      # LEDGER_DB 等环境变量配置
├── tests/
│   ├── test_api_flow.py       # 11 个顺序业务/校验/演示接口用例
│   └── test_concurrency.py    # 服务层 25 轮 + 真实 uvicorn/HTTP 8 轮并发
├── scripts/
│   └── demo_http.py           # 纯标准库黑盒验收脚本（可对 Compose 端口直接跑）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── requirements-dev.txt
└── README.md
```

---

## 3. Docker Compose 启动

```bash
cd /workspace
docker compose up --build
```

启动后：

- Swagger 文档：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/health>
- SQLite 账库：容器内 `/data/ledger.db`，由命名卷 `museum-lighting-ledger_ledger-data` 持久化，
  `docker compose down` 不丢账，加 `-v` 才会删卷。

停止：`docker compose down`。

---

## 4. 在 /docs 里试跑（验收剧本）

打开 <http://localhost:8000/docs>。

### 4.1 一键：迟报触发撤单

找到分组 **“演示场景（可直接在 /docs 试跑）”** →
`GET /api/demo/late-report` → **Try it out → Execute**。

内置固定数字剧本（上限 100 lux·min）：

| 单 | 计划 | 量 | 命运 |
| --- | --- | --- | --- |
| A（较早签发） | 10 lux × 2 min | 20 | 保留 `signed` |
| B（最新未开灯） | 10 lux × 3 min | 30 | 被撤 `revoked` |
| C（最晚签发，先开灯） | 10 lux × 5 min | 50 | `lit`，迟报 m1=40 lux |

C 迟报第 1 分钟实测 40 后：实耗 40 + C 剩余 4 分钟预留 40 + A20 + B30 = 130 > 100，
同一事务先撤最新未开灯单 B（−30），回到 100，A 保留。
响应里的 `checks` / `all_checks_passed` 给出逐条断言，`final_ledger` 是完整台账。

### 4.2 一键：补报与开灯并发

`GET /api/demo/race?rounds=20` → Execute（rounds 可调 1–200）。

每轮都新建一套 A/B/C 并把 C 开灯，然后用 `threading.Barrier` 同时释放：

- 补报线程：C 补报 m1=40（必然触发超额撤单）；
- 开灯线程：拿 B 的凭证给 B 开灯。

返回包含：

- `light_first_wins` / `report_first_wins`：两种真实调度结果的计数；
- `all_concurrent_rounds_ok`、`invariant_violation_count`：不变量校验；
- `deterministic_orderings`：两个确定先后顺序的样本
  （先撤后开 → `ORDER_REVOKED`；先开后撤 → B 保留、撤 A、总额 110 超额且无单可撤）；
- `sample_*_round` 与 `rounds_detail`。

必须始终成立的不变量：

1. 开灯 200 ⇔ B 最终 `lit`，且 B 不会出现在撤销列表，撤单转向 A；
2. 开灯 409 `ORDER_REVOKED` ⇔ B 最终 `revoked`，且 B 是撤销列表第一张；
3. 不允许“开灯成功但单被撤”或“开灯失败但单仍 signed”。

### 4.3 手工按接口顺序点

1. `POST /api/exhibits`，示例：`{"name":"北宋纸本小品","lux_minute_limit":100}` → 得到 `id=1`；
2. `POST /api/orders` 三次：`10×2`、`10×3`、`10×5`（exhibit_id 都填 1），
   分别保存返回的 `id` 与 `voucher_code`；第四张单会收到 `QUOTA_EXCEEDED`；
3. 对第三张单 `POST /api/orders/3/light`，body 粘贴其 `voucher_code`；
4. `POST /api/reports`：`{"order_id":3,"readings":[{"minute_seq":1,"lux":40}]}`，
   响应可见第二张单被撤销；
5. `GET /api/exhibits/1/ledger` 查看实耗 40 / 预留 60 / 各单状态；
6. 再对第二张单调 light，得到 `409 ORDER_REVOKED`。

### 4.4 命令行黑盒脚本（可选）

容器启动后，在宿主机：

```bash
python3 scripts/demo_http.py http://localhost:8000
```

脚本只用 Python 标准库，会跑完整迟报流程 + 12 轮真实 HTTP 并发竞赛。

---

## 5. 并发与原子性设计

- 所有写事务显式 `BEGIN IMMEDIATE`：事务一开始就拿 SQLite 写锁，
  “签单”“开灯”“补报+撤单”在数据库层全局串行；`busy_timeout=30s` 让竞争方排队。
  即使将来用多个 uvicorn 进程/副本共享同一个 SQLite 文件，该保证仍然成立
  （已用两个 uvicorn 进程同库、分别打不同端口做过跨进程竞赛验证）。
- “补报 + 撤单”是同一个事务：要么批次、max 读数、撤单全部提交，要么全部回滚。
- 开灯使用条件更新 `UPDATE orders SET status='lit' ... WHERE id=? AND status='signed'`
  并核对 `rowcount==1`。因此：
  - **开灯事务先拿锁提交** → B 为 `lit`，补报事务的撤单查询
    `WHERE status='signed' ORDER BY id DESC` 根本看不到 B，B 被保留；
  - **补报事务先拿锁提交** → B 已 `revoked`，开灯事务随后读到该状态并返回 409。
- SQLite 写锁保证两个事务不可能同时通过状态检查，无需应用内全局锁，
  也不存在“双方都成功”的交错。

---

## 6. 实测结果（交付前在本工作区真实执行）

本沙箱有 Python 3.11、可访问 PyPI，但**没有 Docker / Docker daemon**，
因此镜像构建与 `docker compose up` 未能在本机执行；改用 venv 安装
`fastapi==0.165.0`、`uvicorn==0.54.0` 后做了等价的真实进程验证。
Dockerfile / Compose 仅使用标准 python:3.11-slim + 已验证版本的依赖。

### 6.1 自动化测试

命令：`python -m pytest tests -q`

```
13 passed, 1 warning in 5.26s
```

覆盖：额度签单/拒绝、凭证与单次开灯、补报前置状态、分钟越界、
max 合并、未报分钟预留、迟报只撤最新单、连环撤多张、已开灯单保护与无单可撤时超额、
两个 /docs 演示接口、服务层 25 轮真线程竞赛、真实 uvicorn + httpx 的 8 轮 HTTP 竞赛。

并发测试的实际观察输出：

```
[service-race] winners observed: {'light_first', 'report_first'}
[http-race] 8 rounds, winners={'light_first', 'report_first'}
2 passed
```

### 6.2 黑盒脚本对真实 uvicorn 进程

命令：`python3 scripts/demo_http.py http://127.0.0.1:8000`（系统 Python，无第三方依赖）

```
=== A. 迟报撤单完整流程 ===
  ✅ C 凭单开灯成功 status=200
  ✅ C 迟报 m1=40lux 成功 batch=#1
  ✅ 同一事务撤销最新未开灯单 B: revoked=[2]
  ✅ 实耗=40.0（期望40）
  ✅ 预留=60.0（期望60）
  ✅ 总占用=100.0 超额=False
  ✅ 被撤的 B 再开灯被拒 status=409 code=ORDER_REVOKED

=== B. 真实 HTTP 并发（12 轮）===
  汇总：开灯先提交 6 轮，撤单先提交 6 轮；全部 12 轮不变量成立 ✅
```

### 6.3 内置 /docs 竞赛接口（30 轮）

```
light_first_wins = 26   report_first_wins = 4
all_concurrent_rounds_ok = True
invariant_violation_count = 0
deterministic both passed = True
先撤后开：ORDER_REVOKED
先开后撤：total=110.0 over=True（撤 A 后仍超，无单可撤，B 保留）
```

### 6.4 跨进程与持久化

- 两个独立 uvicorn 进程共享同一 SQLite 文件，补报打 8000、开灯打 8001，
  10 轮 Barrier 竞赛全部满足不变量（该环境调度下 10 轮均为补报先拿锁，
  未出现开灯先提交，但无任何异常交错；同进程 HTTP 竞赛已稳定观察到两种赢家）。
- 写入后杀掉并以同一个 `/tmp/e2e.db` 重启服务，
  `GET /api/exhibits/1/ledger` 仍为 `actual=40 reserved=60 occupied=100`，
  三张单状态分别为 lit / revoked / signed —— 记账持久化通过。
- `GET /docs` 与 `/openapi.json` 均 200；`docker-compose.yml` 通过 YAML 解析，
  服务名、端口、命名卷与 healthcheck 配置完整。

---

## 7. 本地裸机运行（不用 Docker）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt   # 运行服务只需 requirements.txt
LEDGER_DB=data/ledger.db uvicorn app.main:app --reload --port 8000
pytest tests -q
```

---

## 8. 余项与已知限制（如实说明）

1. **未在本沙箱实际执行 `docker compose up --build`**：环境没有 Docker daemon。
   已做的替代验证见第 6 节；首次在有 Docker 的机器构建时需要能访问 PyPI / Docker Hub。
2. **SQLite 单点**：适合单展柜/单馆规模与 Compose 单副本；
   若要多副本水平扩展，应换 Postgres（事务 SQL 基本可平移，需调整 upsert 语法）。
   当前用多进程 + 共享 SQLite 文件在低并发下也是安全的（写锁串行），但写吞吐有限。
3. **无鉴权/多租户**：`voucher_code` 是开灯凭证，但单据查询接口为方便 /docs 试跑
   会回显 voucher；生产环境应加布展员/展柜身份认证，并对查询中的凭证脱敏。
4. **时间模型简化**：分钟序号为 1..N 的逻辑序号，未接入真实时钟自动关单；
   不会随墙钟自动产生读数，所有实测值依赖补报。
5. **无分页/删除接口**：演示数据（名称含“演示/DEMO/并发”前缀）会持续累积，
   可直接清掉命名卷或 SQLite 文件重置；列表接口未分页。
6. **精度**：lux 支持小数，内部用 REAL 存储、输出统一 round 到 6 位小数并以 1e-9
   容差比较，避免浮点边界误判；若需严格十进制可改为整数毫 lux 或 NUMERIC。
7. 撤单只释放“未开灯 signed 单”的预留；已开灯单即使最终超额也保留并如实记账，
   这是题目“直到回到上限内或无单可撤”的预期行为，而非缺陷。
