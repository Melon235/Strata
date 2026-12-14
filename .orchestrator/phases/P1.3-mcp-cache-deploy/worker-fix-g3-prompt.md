# [TASK_ID: P1.3-worker-fix-g3] 修复宿主机 G3 唯一失败的测试断言（`tests/test_e2e_revocation.py:507`）

宿主机已完成全部 G2 与 G3 首轮实测：
- **G2 真实 Docker 三段网络隔离**：已通过（`.orchestrator/phases/P1.3-mcp-cache-deploy/g2-docker-isolation.log`）；
- **G3 宿主机真实 `strata.mcp_server` + 甲/乙隔离 `codex exec`**：已通过（`.orchestrator/phases/P1.3-mcp-cache-deploy/g3-codex-live.log`）；
- **G3 宿主机 `tests/test_e2e_revocation.py`**：**10 passed, 1 failed**（日志：`/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/g3-e2e-r1.log`）。

## 唯一失败原因
- 位置：`tests/test_e2e_revocation.py:506-508`（`test_t6_same_physical_generation_then_new_physical_pg_marker`）
- 失败日志：
  ```
  first = (await env.admit(same)).documents[0]
  > assert first.reused and await env.generation() == initial_generation + 1
  AssertionError: assert (False)
  + where False = IngestDocReport(doc_id='KEP-9901', observation_id='...', physical_document_id='doc_e0b05304...', physical_revision_id='rev_0c7aca52...', reused=False).reused
  ```
- 根因：在 `src/strata/adapters/atlasrag_adapter.py:1007-1054` 中，`IngestDocReport.reused=True` 表示同一 `(snapshot_id, doc_id)` 已发布的**幂等重放**（不推进 `corpus_generation`）；而本测试导入的是复用同一物理 `(document_id, revision_id)` 的**新快照观察** `"prior-same-observation"`，它确实复用既有物理版本（不触发 AtlasRAG `build`，不置 `query_cache_invalidation_required`，推进 `corpus_generation + 1`），但因为发布了新观察所以 `first.reused` 必然为 `False`！

## 最小修复要求
1. 仅修正 `tests/test_e2e_revocation.py` 的该处断言：在 `env.admit(same)` 之前从 PG 查出 `KEP-9901` 原已发布物理 `(physical_document_id, physical_revision_id)`（或与原观察记录比对），然后断言：
   - `not first.reused`（新观察已发布）；
   - `(first.physical_document_id, first.physical_revision_id) == original_physical_pair`（复用同一物理版本，而非新建物理文档）；
   - `await env.generation() == initial_generation + 1` 且 `not await marker()`；
   - 保持后续 `second = (await env.admit(changed)).documents[0]` 的新建物理文档、置 `marker()` 与 `recover_if_due`/fence 轮换断言不变（顺便核对第 524–529 行与 `StrataCacheFreshnessOwner` 终审 P1-01 规则是否严丝合缝！注意 P1-01 规则：当 `recover_if_due()` 轮换出新 fence 后，首次请求走 `BYPASSED` 并触发 `enforce()` 建立新 fence，还是直接更新？请按 `src/strata/cache.py:477-489` 真实行为逐行核对第 525–529 行！）。
2. 不修改任何业务源码与 `vendor/AtlasRAG`（除非确认有真实业务缺陷）。
3. 运行离线 `pytest`、`ruff check src tests`、`mypy src`，在 `main` 上提交干净的 git commit。
4. 将简短修复报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/worker-fix-g3.md`，仅简要汇报报告路径与 commit SHA。
