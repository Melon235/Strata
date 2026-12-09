【Strata · P1.1 · G3 新增 M-04 测试 SQL 类型修复】

Orchestrator 已在真实容器栈 + CUDA 上代跑了全部 10 项 G3 集成测试（日志：`/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/g3-integration-r3.log`）：
- **9/10 通过**（包括原 7 项、强化后的 M-06 G3.7、新增 H-01 跨 D 并发竞争与 M-02 整文档缺失核验）；
- **仅 1 项在测试准备 SQL 报错**：`tests/test_ingest_integration.py::test_recovery_rejects_granted_unpublished_document_without_current`（第 902 行）：
  ```
  UPDATE documents SET acl_principals=%s WHERE document_id=%s
  params = (['alice'], 'doc_...')
  psycopg.errors.InvalidTextRepresentation: invalid input syntax for type json
  DETAIL: Token "alice" is invalid.
  CONTEXT: JSON data, line 1: {alice...
  ```
- 根因：vendor `documents.acl_principals` 列类型为 `JSONB`（而 `strata_kep_acl.acl_principals` 是 `TEXT[]`），直接传 Python `list` 给裸 `psycopg` 被序列化成 PG 数组 `{alice}`。

修复要求：
1. 修复 `tests/test_ingest_integration.py:902`（改用 `psycopg.types.json.Jsonb(["alice"])` 或 `DocumentRepository.update_security_metadata(...)` 走真实仓储接口），并检查 `tests/test_ingest_integration.py` 是否有其他裸 SQL 写 `documents.acl_principals` 的位置。
2. 顺手跑 Strata 离线 `pytest`、`ruff check src/strata tests`、`mypy src/strata`，确认全部通过且 `vendor/AtlasRAG` 干净未改动。
3. 在 Strata `main` 分支提交：`P1.1: pass JSONB parameter when seeding documents.acl_principals in M-04 test`（暂存本次测试改动以及 `.orchestrator/phases/P1.1-ingestion-snapshot/` 下的 `worker-fix-r1.md`、`g3-integration-r3.log`、`prompt-worker-g3-fix-2.md`；**禁止 `git push`**）。

报告产出：写入 `/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/worker-g3-fix-2.md`。
最后一条回复只写报告的绝对路径。
