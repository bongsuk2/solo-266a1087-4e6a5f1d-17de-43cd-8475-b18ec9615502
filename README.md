# 去重备份登记服务

FastAPI + SQLite 的备份登记与配额核算服务，面向「多个项目共用一块去重数据」的备份仓。

## 核算规则

- **块只存一份**：`blocks` 表以摘要为主键记录块长度；`refs` 表记录「备份 → 摘要」的引用。
- **按项目均摊**：一个块按其引用项目数等分，每个引用项目各付一份。
  - 同一项目内重复引用（同一清单内重复、或同一项目多个备份引用同一块）只算一个引用者。
  - 余数字节（`length % 引用项目数`）按**项目编号升序**依次多分 1 字节。
  - 每个块的各项目分摊之和严格等于块长度。
- **配额核对使用登记后的用量**：新备份先按「现有引用 + 本清单」重新均摊，算出的该项目总量若超过配额则整份清单拒绝，事务回滚，不留任何部分登记。
- **并发**：所有写操作使用 `BEGIN IMMEDIATE`，配额检查与写入在同一事务内；SQLite 写锁 + `busy_timeout` 保证单进程多线程与多进程多 worker 下都不会超额。
- **删除**：删除备份始终成功（不存在则 404），即使导致其他项目用量上升甚至超额；删除后立即重算分摊，后续查询与新增都按**剩余引用**核算（超额项目的剩余额度为负，任何新增继续被拒）。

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

- `app/db.py` — SQLite 连接、事务（`BEGIN IMMEDIATE`）、WAL
- `app/accounting.py` — 纯函数分摊（便于单测与核对）
- `app/service.py` — 登记 / 删除 / 用量业务逻辑
- `app/schemas.py`、`app/main.py` — Pydantic 模型与路由
- `tests/test_api.py` — 端到端测试（分摊、幂等、冲突、配额、删除、并发）
