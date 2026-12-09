# Strata P1.1 · G3 集成环境修复第 1 轮

已修复 libpq 对测试 schema DSN 的解码错误。Strata 本地 `main` 提交为 `2c217053c82050369509dc80cb9dac2827b72387`，提交说明为 `P1.1: fix libpq percent-encoding in integration test schema DSN`。真实 G3 待复跑。

## 完成项与文件

| 文件 | 变更 |
|---|---|
| `tests/test_ingest_integration.py:251` | `_dsn_for_schema` 使用 `urlencode(..., quote_via=quote)` 将选项分隔空格编码为 `%20`。解析输入查询参数时保留字面 `+`，再按 URI 百分号编码输出。 |
| `tests/test_ingest_integration.py:287` | 把 `await pool.open()` 放入同一 `try/finally`，使启动被取消时也进入关闭连接池的路径。 |
| `tests/test_ingest_dsn.py:7` | 新增默认单测。断言 URI 无 `+search_path`，libpq 解码为 `-c search_path=strata_p11_encoding_check`，既有 `application_name` 中的字面加号保留。 |

原始日志 `g3-integration-r1.log:75` 和 `:427` 记录了 `+search_path` 的 PostgreSQL FATAL 以及 7 项 fixture setup error。离线调用原实现也得到同一差异：`psycopg.conninfo.conninfo_to_dict` 解码为 `-c+search_path=...`，SQLAlchemy `make_url` 解码为 `-c search_path=...`。新增单测在修复前复现失败，修复后通过。带既有 `statement_timeout` 选项的 DSN 也经两个解析器核对，得到同一 `-c statement_timeout=1200 -c search_path=strata_p11_encoding_check`。

## Setup 顺检

- 搜查 `src/strata/` 与 `tests/` 的 `search_path`、URI 编解码和 `options` 配置，拼接点只有上述测试 helper。`src/strata/ingestion/ingest_snapshot.py:92` 从传入 DSN 读取配置。
- `vendor/AtlasRAG/migrations/env.py:12` 的 `database_url() -> URL` 从环境解析 URI，`:33` 的 `run_migrations_online() -> None` 使用该连接运行迁移。`alembic -c alembic.ini upgrade head --sql` 离线生成到 `20261207_0003`，`alembic_version` 和业务表均以非限定名称创建。迁移中未发现写死的 `public` 表名或 `TABLESPACE` 指令。fixture 为每例先创建唯一 schema，再用同一 DSN 执行迁移并建立应用连接池。
- `tests/test_ingest_integration.py:263` 的 fixture 只清理当次生成的同名 collection 与 schema。具体路径是清理 Milvus collection 并关闭客户端，再关闭 PG 池，最后由管理连接删除本测试 schema。`vendor/AtlasRAG/src/atlasrag/repositories/postgres/pool.py:41` 的 `open(self) -> None` 转交 `AsyncConnectionPool.open(wait=True, ...)`。本次把它纳入清理范围，未发现需要额外改动的 setup 问题。

## 验证命令与结果

从 `/home/melon/projects/Strata` 执行。所有最终检查退出 0。

```bash
/home/melon/projects/Strata/.venv/bin/python -m pytest
/home/melon/projects/Strata/.venv/bin/python -m ruff check src/strata tests
/home/melon/projects/Strata/.venv/bin/python -m mypy src/strata
/home/melon/projects/Strata/.venv/bin/python -m pytest --collect-only -q -m integration tests/test_ingest_integration.py
git diff HEAD^ HEAD --check
```

- 默认 pytest 收集 22 项，`15 passed, 7 deselected in 2.54s`。修复前的定向命令 `/home/melon/projects/Strata/.venv/bin/python -m pytest -q tests/test_ingest_dsn.py` 因检测到原 URI 中的 `+search_path` 失败，退出 1。
- Ruff 输出 `All checks passed!`。mypy 输出 `Success: no issues found in 9 source files`。
- G3 收集检查识别 7 项。离线迁移检查确认生成 `alembic_version`、`documents`、`document_elements`、`chunks`、`runtime_metadata`、`domain_security_state` 的 SQL。
- 提交范围仅两个测试文件。vendor 工作区干净，HEAD 为 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`，本轮沿用 4062 项通过的基线。未执行 git push。

## 假设、遗留与需要 Orchestrator 协助的事项

本轮以任务书中的 PostgreSQL URI 和现有本地容器栈为复跑环境。当前验证覆盖 DSN 解析、离线 SQL、默认测试和 G3 收集。请在真实容器栈上运行以下命令，确认 fixture 能建立连接池，并记录随后 7 项 G3 的实际结果。

```bash
cd /home/melon/projects/Strata
HF_HUB_OFFLINE=1 \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata_local_dev@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_REDIS_URL='redis://127.0.0.1:16379/0' \
/home/melon/projects/Strata/.venv/bin/python -m pytest -m integration tests/test_ingest_integration.py -vv -rs
```

