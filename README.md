# 纸本展品 · 定时展柜亮灯记账系统

布展员为定时展柜中的纸本展品申领亮灯单（计划照度 lux × 亮灯分钟），
FastAPI 提供接口，SQLite 记账。每件展品有累计光照上限（lux·分钟），
系统负责签单预留、凭单开灯、分批补报、最高值合并、迟报触发撤单，
并正确处理“补报撤单 vs 凭单开灯”的并发竞争。

v1.1 新增**展品维护窗口**：馆员可为展品开启/结束维护（记录窗口编号与原因），
开启的同一事务内撤销全部未开灯单并释放预留；维护生效后拒绝新签单与凭单开灯，
已开灯单保留实耗、可继续补报；维护开启与签单/开灯的竞态同样由
SQLite 写事务串行化，先提交的一方决定结果。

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
| **开启/结束维护，记录窗口编号和原因** | `POST /api/exhibits/{id}/maintenance`（body：`reason` 必填、`window_no` 可选缺省自动生成 `MW-日期-随机`、`opened_by`）；`POST /api/exhibits/{id}/maintenance/close` 结束。窗口落 `maintenance_windows`，编号全库唯一，同一展品同时最多一个 open 窗口（部分唯一索引保证） |
| **维护生效后拒绝新签单和开灯** | 签单/开灯事务内先查 open 窗口：签单 → `409 EXHIBIT_UNDER_MAINTENANCE`（details 带窗口编号/原因）；被维护撤销的单开灯 → `409 ORDER_REVOKED`（details 带 `revoked_by_window_no`） |
| **同一事务撤销所有未开灯单、释放预留** | 开启维护的 `BEGIN IMMEDIATE` 事务内把该展品全部 `signed` 单置 `revoked`（记录 `revoked_by_window_id`、原因），逐张落 `maintenance_revocations`，窗口记录 `revoked_count` 与 `released_lux_min`；任何异常整体回滚 |
| **已开灯单保留实耗并可继续补报** | 撤单查询只挑 `status='signed'`，`lit` 单不动；维护期间 `POST /api/reports` 对已开灯单照常可用（无 signed 单可撤时允许账面超额，如实记账） |
| **先提交维护的一方决定结果** | 维护开启、签单、开灯都是 `BEGIN IMMEDIATE` 写事务，在 SQLite 写锁上全局串行：维护先提交 → 签单 409、开灯 409；开灯先提交 → 该单 lit 被保留；签单先提交 → 新单随后被维护事务一并撤销（详见第 5 节） |
| **查询返回维护状态和受影响单据** | `GET /api/exhibits/{id}/maintenance` 返回当前窗口 + 历史窗口及各自 `affected_orders`；`GET /api/exhibits/{id}/ledger` 增加 `maintenance_active` / `current_maintenance_window`，每张单带 `revoked_by_window_no`；开启/结束响应均含受影响单据列表 |
| 查询返回实耗、预留、各单状态 | `GET /api/exhibits/{id}/ledger` 返回 `actual_consumption_lux_min`、`reserved_lux_min`、`total_occupied_lux_min`、`remaining_quota_lux_min`、`over_limit` 及每张单的状态/读数/占用；另有 `GET /api/orders/{id}`、`GET /api/exhibits` |
| Docker Compose 启动 | `docker-compose.yml` + `Dockerfile`（python:3.11-slim、非 root、healthcheck、命名卷持久化） |
| 从 `/docs` 试跑验收场景 | 内置四个一键演示接口（GET/POST 均可）：`/api/demo/late-report`、`/api/demo/race?rounds=20`、`/api/demo/maintenance`、`/api/demo/maintenance-race?rounds=20`，Swagger UI 上直接 Execute |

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

### 维护窗口口径

```
open    ：维护中。开启事务内已撤销全部 signed 单（释放其预留）；
          签单 / 开灯一律 409；lit 单保留实耗、可继续补报
closed  ：已结束。签单 / 开灯恢复正常；被撤单保持 revoked 不复活

窗口台账：window_no（唯一）、reason、opened_by/at、closed_by/at、
          revoked_count、released_lux_min、affected_orders（逐单 freed_lux_min）
```

---

## 2. 目录结构

```
/workspace
├── app/
│   ├── main.py        # FastAPI 路由、异常处理、lifespan 建表
│   ├── ledger.py      # 核心领域逻辑：签单/开灯/补报/max 合并/撤单/维护窗口/台账
│   ├── db.py          # SQLite 连接、schema、前向迁移、BEGIN IMMEDIATE 事务
│   ├── schemas.py     # Pydantic 请求模型与 /docs 示例
│   ├── demo.py        # /docs 一键演示：迟报撤单 + 两类真并发竞赛 + 维护全流程
│   ├── errors.py      # LedgerError → 统一 JSON 错误
│   └── config.py      # LEDGER_DB 等环境变量配置
├── tests/
│   ├── test_api_flow.py       # 11 个顺序业务/校验/演示接口用例
│   ├── test_concurrency.py    # 补报 vs 开灯：服务层 25 轮 + 真实 uvicorn/HTTP 8 轮
│   └── test_maintenance.py    # 维护窗口 16 例：业务/查询/服务层与 HTTP 三方竞态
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

### 4.3 一键：维护窗口全流程

`GET /api/demo/maintenance` → Execute。

固定剧本（上限 100；A=20、B=30、C=50，C 已开灯并已报 m1=10）：

1. 馆员开启维护（自动生成窗口编号，原因“更换展柜灯管”）：
   同一事务撤销全部未开灯单 B、A（释放 50），已开灯的 C 保留实耗 10；
2. 维护期间：签单 → `409 EXHIBIT_UNDER_MAINTENANCE`；
   给 B 开灯 → `409 ORDER_REVOKED`（响应带 `revoked_by_window_no`）；
   C 继续补报 m2=15 → 200，实耗 25；
3. 台账查询返回 `maintenance_active=true` 与当前窗口编号；
4. 结束维护 → 签新单 D 成功，最终占用 65。

响应里的 `checks` / `all_checks_passed` 给出逐条断言。

### 4.4 一键：维护开启 vs 开灯 vs 签单 三方并发

`GET /api/demo/maintenance-race?rounds=20` → Execute（rounds 可调 1–200）。

每轮新建布局（上限 120；A=20、B=30、C=50，C 已开灯），用 `threading.Barrier`
同时释放三个线程：

- 维护线程：为展品开启维护窗口（同事务撤销全部未开灯单）；
- 开灯线程：拿 B 的凭证给 B 开灯；
- 签单线程：尝试签一张新单 D（10×1）。

返回包含：

- `light_committed_first_rounds` / `maintenance_blocked_light_rounds`、
  `sign_committed_first_rounds` / `maintenance_blocked_sign_rounds`：两种结局计数；
- `all_concurrent_rounds_ok`、`invariant_violation_count`：不变量校验；
- `deterministic_orderings`：三个确定先后顺序的样本
  （维护先 → 开灯/签单均 409；开灯先 → B 保留只撤 A；签单先 → D 签出后被维护同事务撤销）；
- `sample_round` 与 `rounds_detail`。

必须始终成立的不变量：

1. 开灯 200 ⇔ B 最终 `lit` 且不在维护撤销列表；开灯 409 ⇔ B `revoked` 且在撤销列表；
2. 签单 201 ⇔ D 签出后被维护事务一并撤销（最终 `revoked`）；
   签单 409 `EXHIBIT_UNDER_MAINTENANCE` ⇔ 维护先生效、D 不存在；
3. 已开灯的 C 永远保留 `lit`；维护生效后该展品不存在 `signed` 单。

### 4.5 手工按接口顺序点

1. `POST /api/exhibits`，示例：`{"name":"北宋纸本小品","lux_minute_limit":100}` → 得到 `id=1`；
2. `POST /api/orders` 三次：`10×2`、`10×3`、`10×5`（exhibit_id 都填 1），
   分别保存返回的 `id` 与 `voucher_code`；第四张单会收到 `QUOTA_EXCEEDED`；
3. 对第三张单 `POST /api/orders/3/light`，body 粘贴其 `voucher_code`；
4. `POST /api/reports`：`{"order_id":3,"readings":[{"minute_seq":1,"lux":40}]}`，
   响应可见第二张单被撤销；
5. `GET /api/exhibits/1/ledger` 查看实耗 40 / 预留 60 / 各单状态；
6. 再对第二张单调 light，得到 `409 ORDER_REVOKED`；
7. `POST /api/exhibits/1/maintenance`：`{"reason":"更换灯管","window_no":"MW-2026-001"}`，
   响应中 `affected_orders` 列出被撤的第一张单、`kept_lit_orders` 列出保留的第三张单；
8. 维护期间 `POST /api/orders` → `409 EXHIBIT_UNDER_MAINTENANCE`；
   第三张单继续 `POST /api/reports` 补报 → 200；
9. `GET /api/exhibits/1/maintenance` 查看当前窗口与受影响单据；
10. `POST /api/exhibits/1/maintenance/close`：`{"closed_by":"curator-wang"}`，之后可重新签单。

### 4.6 命令行黑盒脚本（可选）

容器启动后，在宿主机：

```bash
python3 scripts/demo_http.py http://localhost:8000
```

脚本只用 Python 标准库，会跑完整迟报流程 + 12 轮“补报 vs 开灯”并发 +
维护窗口全流程 + 12 轮“维护 vs 开灯 vs 签单”三方并发。

---

## 5. 并发与原子性设计

- 所有写事务显式 `BEGIN IMMEDIATE`：事务一开始就拿 SQLite 写锁，
  “签单”“开灯”“补报+撤单”“维护开启/结束”在数据库层全局串行；
  `busy_timeout=30s` 让竞争方排队。
  即使将来用多个 uvicorn 进程/副本共享同一个 SQLite 文件，该保证仍然成立
  （已用两个 uvicorn 进程同库、分别打不同端口做过跨进程竞赛验证）。
- “补报 + 撤单”是同一个事务：要么批次、max 读数、撤单全部提交，要么全部回滚。
- “维护开启 + 撤销全部未开灯单”也是同一个事务：窗口记录、逐单撤销、
  `maintenance_revocations` 台账、`revoked_count/released_lux_min` 汇总
  要么全部生效，要么整体回滚。
- 开灯使用条件更新 `UPDATE orders SET status='lit' ... WHERE id=? AND status='signed'`
  并核对 `rowcount==1`。因此：
  - **开灯事务先拿锁提交** → B 为 `lit`，补报事务的撤单查询
    `WHERE status='signed' ORDER BY id DESC` 根本看不到 B，B 被保留；
  - **补报事务先拿锁提交** → B 已 `revoked`，开灯事务随后读到该状态并返回 409。
- 维护开启与签单/开灯的竞态同理（同一套写锁串行化）：
  - **维护先提交** → 全部 `signed` 单已撤销且窗口 open：
    签单事务读到 open 窗口 → `409 EXHIBIT_UNDER_MAINTENANCE`；
    开灯事务读到单子 `revoked` → `409 ORDER_REVOKED`（带窗口编号）；
  - **开灯先提交** → 该单已 `lit`，维护事务的撤销查询只挑 `signed`，
    该单保留实耗、维护期间可继续补报；
  - **签单先提交** → 新单已 `signed`，维护事务随后把它一并撤销，
    体现在开启响应的 `affected_orders` 中（“先提交维护的一方决定结果”
    对签单的镜像：签单先提交则单被撤，维护先提交则签不出）。
- 同一展品同时最多一个 open 窗口，由部分唯一索引
  `idx_maintenance_one_open_per_exhibit` 在数据库层保证；
  窗口编号 `window_no` 全库唯一。
- SQLite 写锁保证两个事务不可能同时通过状态检查，无需应用内全局锁，
  也不存在“双方都成功”的交错。

---

## 6. 实测结果（交付前在本工作区真实执行）

本沙箱有 Python 3.11、可访问 PyPI，但**没有 Docker / Docker daemon**，
因此镜像构建与 `docker compose up` 未能在本机执行；改用 venv 安装
`fastapi==0.165.0`、`uvicorn==0.54.0` 后做了等价的真实进程验证。
Dockerfile / Compose 仅使用标准 python:3.11-slim + 已验证版本的依赖，
本次改动未引入任何新第三方依赖（维护窗口全部基于标准库 sqlite3）。

### 6.1 自动化测试

命令：`python -m pytest tests -q`

```
29 passed, 1 warning in 11.11s
```

覆盖：额度签单/拒绝、凭证与单次开灯、补报前置状态、分钟越界、
max 合并、未报分钟预留、迟报只撤最新单、连环撤多张、已开灯单保护与无单可撤时超额；
维护窗口：开启撤单/释放预留/保留已开灯单、维护中拒签拒开灯、已开灯单续报、
重复开启 409、窗口编号唯一、结束后恢复、查询返回维护状态与受影响单据、
两个 /docs 维护演示接口、服务层 20 轮三方竞态、真实 uvicorn + HTTP 8 轮三方竞态。

并发测试的实际观察输出：

```
[service-race] winners observed: {'report_first', 'light_first'}
[http-race] 8 rounds, winners={'report_first', 'light_first'}
[maintenance-race] 20 rounds, light 先提交 15, sign 先提交 9
[http-maintenance-race] 8 rounds, light 先提交 4, sign 先提交 4
```

### 6.2 黑盒脚本对真实 uvicorn 进程

命令：`python3 scripts/demo_http.py http://127.0.0.1:8000`（系统 Python，无第三方依赖）

```
=== A. 迟报撤单完整流程 ===（全部 ✅，同 v1.0）
=== B. 补报撤单 vs 凭单开灯（12 轮）===
  汇总：开灯先提交 3 轮，撤单先提交 9 轮；全部 12 轮不变量成立 ✅
=== C. 维护窗口全流程 ===
  ✅ 维护开启成功 窗口=MW-HTTP-XXXXXX
  ✅ 同一事务撤销全部未开灯单 [B,A] 并释放 50
  ✅ 已开灯的 C 保留（保留实耗、可继续补报）
  ✅ 维护中签单被拒 409 EXHIBIT_UNDER_MAINTENANCE
  ✅ 维护中开灯被拒 409 ORDER_REVOKED 并携带窗口编号
  ✅ 维护中已开灯单 C 继续补报成功
  ✅ 台账返回维护状态与当前窗口编号
  ✅ 结束维护；✅ 结束后恢复签单
=== D. 维护开启 vs 凭单开灯 vs 签单 三方并发（12 轮）===
  汇总：开灯先提交 2 轮，签单先提交 3 轮；全部 12 轮不变量成立 ✅
```

### 6.3 内置 /docs 演示接口（真实 HTTP 调用）

```
GET /api/demo/maintenance            → all_checks_passed = True（9 项断言）
GET /api/demo/maintenance-race?rounds=30
  → invariant_violation_count = 0，all_concurrent_rounds_ok = True
  → light 先提交 17 轮 / sign 先提交 17 轮（两种结局均稳定出现）
  → 三个确定性样本（维护先 / 开灯先 / 签单先）全部 passed
GET /api/demo/race?rounds=30（v1.0 场景回归）→ 不变量 0 违规
```

### 6.4 跨进程、持久化与旧库迁移

- 两个独立 uvicorn 进程共享同一 SQLite 文件（维护打 8123、开灯/签单打 8124），
  10 轮 Barrier 三方竞赛全部满足不变量（该环境调度下 10 轮均为维护先拿锁，
  未出现开灯/签单先提交，但无任何异常交错；同进程 HTTP 竞赛已稳定观察到全部结局）。
- 开启维护后杀掉进程并以同一 SQLite 文件重启，
  `GET /api/exhibits/{id}/maintenance` 仍返回 `maintenance_active=true`
  与原窗口编号/原因 —— 维护状态持久化通过。
- 用 v1.0 旧 schema 手工建库（无维护表、orders 无 `revoked_by_window_id` 列），
  新代码启动时自动完成前向迁移（`CREATE TABLE IF NOT EXISTS` + `ALTER TABLE`），
  旧数据保留，维护开启/撤单/查询全部正常。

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
   若要多副本水平扩展，应换 Postgres（事务 SQL 基本可平移，需调整 upsert 语法；
   “每展品一个 open 窗口”的部分唯一索引 Postgres 同样支持）。
   当前用多进程 + 共享 SQLite 文件在低并发下也是安全的（写锁串行），但写吞吐有限。
3. **无鉴权/多租户**：`voucher_code` 是开灯凭证，维护接口的 `opened_by/closed_by`
   只是自报文本字段；单据查询接口为方便 /docs 试跑会回显 voucher。
   生产环境应加布展员/展柜/馆员身份认证，并对查询中的凭证脱敏。
4. **时间模型简化**：分钟序号为 1..N 的逻辑序号，未接入真实时钟自动关单；
   不会随墙钟自动产生读数，所有实测值依赖补报。维护窗口也只有手工开启/结束，
   没有计划任务自动开关。
5. **维护语义边界**：维护撤销只针对 `signed` 单；已开灯单在维护期间继续占用额度
   （实耗+未报分钟预留），若此时补报推高总占用超过上限，系统如实记录
   `over_limit=true` 而不会撤销已开灯单。被维护撤销的单不随维护结束而复活，
   需要时馆员重新签单。
6. **无分页/删除接口**：演示数据（名称含“演示/DEMO/并发”前缀）会持续累积，
   可直接清掉命名卷或 SQLite 文件重置；列表接口未分页。
7. **精度**：lux 支持小数，内部用 REAL 存储、输出统一 round 到 6 位小数并以 1e-9
   容差比较，避免浮点边界误判；若需严格十进制可改为整数毫 lux 或 NUMERIC。
8. 撤单只释放“未开灯 signed 单”的预留；已开灯单即使最终超额也保留并如实记账，
   这是题目“直到回到上限内或无单可撤”的预期行为，而非缺陷。
