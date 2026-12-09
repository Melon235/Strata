【Strata · P1.1 · G3 集成测试实跑报错修复】

Orchestrator 在真实 Strata 容器栈（Postgres `15432` + Milvus `29530` + Redis `16379` + 本地缓存 Qwen3）上代跑了 G3：
```bash
HF_HUB_OFFLINE=1 \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata_local_dev@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_REDIS_URL='redis://127.0.0.1:16379/0' \
/home/melon/projects/Strata/.venv/bin/python -m pytest -m integration tests/test_ingest_integration.py -vv -rs
```
完整日志已保存至：`/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/g3-integration-r1.log`

**实测报错（7 项均在 fixture `env` setup 阶段 `await pool.open()` 失败）：**
- `WARNING psycopg.pool:pool_async.py:758 error connecting in 'pool-7': connection failed: connection to server at "127.0.0.1", port 15432 failed: FATAL: unrecognized configuration parameter "+search_path"`
- 根因定位：`tests/test_ingest_integration.py:251-256` 的 `_dsn_for_schema` 调用了默认 `urlencode(query)`（`quote_via=quote_plus`），将 `options=-c search_path=<schema>` 中的空格编码成了 `+`（`-c+search_path=...`），libpq / psycopg 原生 URI 解析不将 `+` 视为空格，导致 Postgres 收到非法参数名 `+search_path`。
- 注意：Alembic 子进程能过是因为 SQLAlchemy 使用 `parse_qsl` 把 `+` 还原为空格，而 `PostgresPool` 直传 URI 给 `psycopg` / libpq。

修复要求：
1. 修复 `tests/test_ingest_integration.py` 的 `_dsn_for_schema`（使用 `urlencode(query, quote_via=quote)` 或等价的 libpq 兼容 `%20` 编码），并顺查 `src/strata/` 与 `tests/` 中是否还有其他拼接 Postgres URI `options` 的位置；顺手加一条离线单测断言 `_dsn_for_schema` 输出不含 `+search_path` 且可被 `psycopg.conninfo.conninfo_to_dict` 正确解析为 `-c search_path=...`。
2. 顺检 `tests/test_ingest_integration.py` 是否有其他类似仅在真实 PG/Milvus 下会暴露的明显 setup 问题（如 schema 清理、`alembic` 表空间等）。
3. 重跑 Strata 离线 `pytest`、`ruff check src/strata tests`、`mypy src/strata`（本轮未改 `vendor/AtlasRAG` 则无需重跑 vendor 4062 基线），在 Strata `main` 分支提交修复：`P1.1: fix libpq percent-encoding in integration test schema DSN`（不要暂存忽略文件，禁止 `git push`）。

报告产出：写入 `/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/worker-g3-fix-1.md`。
最后一条回复只写报告的绝对路径。
