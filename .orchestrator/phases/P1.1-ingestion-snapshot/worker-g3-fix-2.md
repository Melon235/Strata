# Strata P1.1 · G3 修复第 2 轮

M-04 集成测试的准备 SQL 已改为绑定 JSONB 参数。修复提交为 `main@61d9489f25d8e2a7a95ad0010a0eab5fc020f9bc`，提交说明为 `P1.1: pass JSONB parameter when seeding documents.acl_principals in M-04 test`。

## 完成项

- `g3-integration-r3.log:10–19`、`:90–96` 记录了修复前真机的 `1 failed, 9 passed in 725.08s`。M-04 到达了 `PARSED` 后的测试准备步骤，PostgreSQL 在读取 ACL 参数时抛出 `InvalidTextRepresentation`。
- `tests/test_ingest_integration.py:66`、`:903–910` 使用 `Jsonb(["alice"])` 注入测试 ACL。通过 `rg -n -i 'acl_principals|update\s+documents|insert\s+into\s+documents' tests/test_ingest_integration.py` 核对，这是该文件中唯一一处裸 SQL 写入 `documents.acl_principals`。原有断言继续检查空 current、拒绝恢复、发布状态、generation 和 ACL。
- 实际 DDL 将 `documents.acl_principals` 定义为 `JSONB`（`vendor/AtlasRAG/migrations/versions/20261203_0002_stage13_mcp_acl.py:16`），vendor 的 `DocumentRepository.update_security_metadata` 也使用 `Jsonb`（`vendor/AtlasRAG/src/atlasrag/repositories/postgres/documents.py:169`、`:221`）。`strata_kep_acl.acl_principals` 的 `TEXT[]` 定义见 `src/strata/ingestion/schema.py:17`。

## 变更文件

- `tests/test_ingest_integration.py`。
- `.orchestrator/phases/P1.1-ingestion-snapshot/` 下的 `worker-fix-r1.md`、`g3-integration-r3.log`、`prompt-worker-g3-fix-2.md`。原始 pytest 日志保留其行尾空格。

## 验证

| 命令 | 结果 |
| --- | --- |
| `/home/melon/projects/Strata/.venv/bin/python -m pytest` | `21 passed, 10 deselected in 2.60s`，退出 0。 |
| `/home/melon/projects/Strata/.venv/bin/python -m ruff check src/strata tests` | `All checks passed!`。 |
| `/home/melon/projects/Strata/.venv/bin/python -m mypy src/strata` | `Success: no issues found in 9 source files`。 |
| `/home/melon/projects/Strata/.venv/bin/python -m pytest --collect-only -q -m integration tests/test_ingest_integration.py::test_recovery_rejects_granted_unpublished_document_without_current` | `1 test collected in 0.98s`。 |
| `/home/melon/projects/Strata/.venv/bin/python -`，用 `psycopg.adapt.Transformer.get_dumper(..., PyFormat.AUTO)` 检查绑定参数 | 裸 `list` 的 OID 为 `0`，载荷为 `{alice}`。`Jsonb` 的 OID 为 `3802`，载荷为 `["alice"]`，两项断言通过。 |
| `git diff HEAD^ HEAD --check -- tests/test_ingest_integration.py` | 退出 0。 |
| `git -C vendor/AtlasRAG status --porcelain --untracked-files=all`、`branch --show-current`、`rev-parse HEAD` | vendor 工作区干净，位于 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。 |

## 假设与遗留

验收沿用上轮的本地容器栈和 CUDA Qwen3 缓存。本轮实测了 psycopg 参数编码，真实 PostgreSQL 上的 M-04 恢复拒绝断言待 Orchestrator 复跑。

## 需要 Orchestrator 协助

在已准备的容器栈上定向复跑 M-04，预期该用例通过。

```bash
cd /home/melon/projects/Strata
HF_HUB_OFFLINE=1 \
STRATA_TEST_EMBEDDING_DEVICE=cuda \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata_local_dev@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_REDIS_URL='redis://127.0.0.1:16379/0' \
/home/melon/projects/Strata/.venv/bin/python -m pytest -m integration tests/test_ingest_integration.py::test_recovery_rejects_granted_unpublished_document_without_current -vv -rs
```
