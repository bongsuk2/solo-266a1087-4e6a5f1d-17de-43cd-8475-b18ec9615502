# 去重备份登记服务

FastAPI + SQLite 的备份登记、配额核算与按秒计费服务，面向「多个项目共用一块去重数据」的备份仓。

## 核算规则

- **块只存一份**：`blocks` 表以摘要为主键记录块长度；`refs` 表记录「备份 → 摘要」的引用。
- **按项目均摊**：一个块按其引用项目数等分，每个引用项目各付一份。
  - 同一项目内重复引用（同一清单内重复、或同一项目多个备份引用同一块）只算一个引用者。
  - 余数字节（`length % 引用项目数`）按**项目编号升序**依次多分 1 字节。
  - 每个块的各项目分摊之和严格等于块长度。
- **配额核对使用登记后的用量**：新备份先按「现有引用 + 本清单」重新均摊，算出的该项目总量若超过配额则整份清单拒绝，事务回滚，不留任何部分登记。
- **并发**：所有写操作使用 `BEGIN IMMEDIATE`，配额检查与写入在同一事务内；SQLite 写锁 + `busy_timeout` 保证单进程多线程与多进程多 worker 下都不会超额。
- **删除**：删除备份始终成功（不存在则 404），即使导致其他项目用量上升甚至超额；删除后立即重算分摊，后续查询与新增都按**剩余引用**核算（超额项目的剩余额度为负，任何新增继续被拒）。

## 计费规则

- **UTC 整秒粒度**：每个项目每个生效整秒记录一份用量字节（`billing_usage` 表），某秒的行从该秒起生效，直到下一行。
- **变更即记账、同秒最后生效**：登记或删除备份时，在**同一个写事务**内对所有受影响项目重算用量并写入生效秒；同一秒多次写入按最后生效的用量计费（`UPSERT`）。失败回滚与原样重放（幂等）都不会写计费行，账单不变。
- **首次启用按卷内已有用量起算**：服务首次启动（或旧卷升级）时，以当前 UTC 整秒为计费起点，把卷内各项目的现有用量（含零用量项目）播种为基线，起点持久化在 `billing_meta` 中；之后重启保持不变。
- **只查已结束区间**：账单区间含起点、不含终点 `[start, end)`，终点不得晚于当前整秒。
- **起点早于计费起点即拒绝**：返回 `422 START_BEFORE_BILLING`，并给出 `earliest_queryable`（最早可查时刻）。
- **持久化与一致性**：账单完全由持久化的整秒行计算，挂原卷重启后同一已结束区间结果不变；写事务串行化保证并发写入下同一区间结果稳定。
- 账单按用量不变的连续秒合并为分段，返回每段 `start`/`end`/`used_bytes`/`byte_seconds`，以及整个区间的 `total_byte_seconds`（各段字节秒之和）。

## 幂等与冲突

| 情况 | 结果 |
| --- | --- |
| 同一 `backup_id`，同一项目、同一清单（块顺序/长度一致） | `200`，返回原登记，`idempotent_replay=true` |
| 同一 `backup_id`，内容不同 | `409 BACKUP_CONFLICT` |
| 同一摘要已在仓中登记为别的长度（无论同号异号） | `409 DIGEST_LENGTH_CONFLICT` |
| 同一清单内同一摘要给出两个不同长度 | `409 DIGEST_LENGTH_CONFLICT` |

## 启动

```bash
docker compose up --build
# 服务监听 http://127.0.0.1:8000，数据卷 registry-data
```

本地开发（无需 Docker）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

## API 示例

```bash
# 建项目（配额单位：字节）
curl -s -X POST localhost:8000/projects \
  -H 'content-type: application/json' \
  -d '{"project_id":"p1","quota_bytes":1000}'

# 登记备份；同一清单内重复的块只算一份引用
curl -s -X POST localhost:8000/backups \
  -H 'content-type: application/json' \
  -d '{"backup_id":"b1","project_id":"p1",
       "blocks":[{"digest":"sha256:aa","length":100},{"digest":"sha256:aa","length":100}]}'

# 同号同清单重传 -> 200 + idempotent_replay=true
# 同号异内容    -> 409 BACKUP_CONFLICT
# 同摘要异长度  -> 409 DIGEST_LENGTH_CONFLICT
# 超配额        -> 409 QUOTA_EXCEEDED（整份清单不生效）

# 查询用量（含每块的分摊明细）
curl -s localhost:8000/projects/p1/usage

# 删除备份（总是成功；其他项目可能因此超额）
curl -s -X DELETE localhost:8000/backups/b1

# 查看计费状态（计费起点 = 最早可查时刻）
curl -s localhost:8000/billing/status

# 查询账单：UTC 整秒、含起点不含终点，只接受已结束区间
curl -s "localhost:8000/projects/p1/bill?start=2026-12-01T00:00:00Z&end=2026-12-01T01:00:00Z"
# 200 -> {"project_id":"p1","start":"...","end":"...","billing_start":"...",
#         "segments":[{"start":"...","end":"...","used_bytes":50,"byte_seconds":180000}, ...],
#         "total_byte_seconds":180000}
# 起点早于计费起点 -> 422 START_BEFORE_BILLING（含 earliest_queryable）
# 终点晚于当前整秒 -> 422 RANGE_NOT_ENDED
# 非整秒 / end<=start -> 422 INVALID_TIME_RANGE
```

一键计费演示（两项目共用 100 字节块，随登记/删除产生 0/100/50/100 分段，并核对字节秒、
同秒最后生效、幂等与拒绝不改账单、越界拒绝）：

```bash
BASE_URL=http://127.0.0.1:8000 python3 examples/billing_demo.py
```

一键演示（三个项目共用一个 100 字节块，先 34/33/33 分摊，删除 p3 后变 50/50）：

```bash
BASE_URL=http://127.0.0.1:8000 python3 examples/demo.py
```

并发配额校验（20 个请求抢 50 字节配额、每块 10 字节，应恰好 5 成功 15 拒绝）：

```bash
BASE_URL=http://127.0.0.1:8000 python3 examples/concurrency_check.py
```

## 测试

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
```

## 结构

- `app/db.py` — SQLite 连接、事务（`BEGIN IMMEDIATE`）、WAL、计费表结构
- `app/accounting.py` — 纯函数分摊（便于单测与核对）
- `app/billing.py` — 纯函数整秒解析、分段与字节秒计算
- `app/service.py` — 登记 / 删除 / 用量 / 计费播种 / 账单业务逻辑
- `app/schemas.py`、`app/main.py` — Pydantic 模型与路由
- `tests/test_api.py` — 端到端测试（分摊、幂等、冲突、配额、删除、并发）
- `tests/test_billing.py` — 计费纯函数单测
- `tests/test_billing_api.py` — 账单 API 端到端（同秒最后生效、失败/重放不改账单、
  越界拒绝、旧卷播种、并发、挂原卷重启一致性）
- `examples/billing_demo.py` — 可运行的账单 API 示例
