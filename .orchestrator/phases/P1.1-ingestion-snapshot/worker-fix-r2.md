# Strata P1.1 · 第 2 轮审查修复报告

H-01 的发布中断边界已补上构建前拦截和集成回归。Strata 本地提交为 `main@86a467844a6425a2f447efdcacebfc3c26f4ec9c`，提交说明为 `P1.1: guard overlapping snapshot ingest against unfinished published current`。离线测试全部通过，新增用例待 Orchestrator 在真实容器栈上定向复跑。

## H-01 修订

- `src/strata/adapters/atlasrag_adapter.py:435–465` 在现有逻辑 KEP 锁内查询同一 KEP 的相交未发布观察。命中其他观察、其他物理 D、vendor 已有非空 current 且该 D 没有任何已发布观察时，在构建前抛出 `ObservationConflict` 并给出须先恢复的 `snapshot_id`。重放原观察可继续走现有恢复流程。临界区与构建顺序见 `:999–1035`，vendor 的 `documents.current_revision_id` 列见 `vendor/AtlasRAG/migrations/versions/20260928_0001_stage2_persistence.py:13–19`。
- `tests/test_ingest_integration.py:886–949` 新增 `test_interrupted_publish_blocks_overlapping_snapshot_until_recovered`。A 与 B 是同一 KEP 的两个物理 D，区间分别为 `[10,25)` 和 `[20,30)`。测试在 A 的 vendor current 和向量提交后中断 Strata 发布，随后验证 B 在构建前被拒绝、报错指向 A、B 无观察或物理残留，generation 保持原值。A 重放发布后，generation 只加 1，dense 与 BM25 均可检索 A，B 继续由已发布区间冲突拦截，全库核验须为 `SAFE_TO_SERVE`。

## 提交范围

- `src/strata/adapters/atlasrag_adapter.py` 和 `tests/test_ingest_integration.py`。
- `.orchestrator/phases/P1.1-ingestion-snapshot/` 下的 `worker-g3-fix-2.md`、`g3-integration-r4-m04.log`、`prompt-review-r2.md`、`review-r2.md`、`triage-r2.md`、`prompt-worker-fix-r2.md`。

## 验证

| 命令 | 结果 |
| --- | --- |
| `/home/melon/projects/Strata/.venv/bin/python -m pytest` | 收集 32 项，`21 passed, 11 deselected in 2.46s`。 |
| `/home/melon/projects/Strata/.venv/bin/python -m ruff check src/strata tests` | `All checks passed!`。 |
| `/home/melon/projects/Strata/.venv/bin/python -m mypy src/strata` | `Success: no issues found in 9 source files`。 |
| `/home/melon/projects/Strata/.venv/bin/python -m pytest --collect-only -q -m integration tests/test_ingest_integration.py` | `11 tests collected in 0.92s`，包含新增 H-01 用例。 |
| `PYTHONPATH=src /home/melon/projects/Strata/.venv/bin/python -`，以 SQLite 内存表执行实际 `_stage` 查验 SQL | 9 项离线分支检查通过。覆盖相交拦截、原观察重放和同 D 排除、左右相邻区间、文档缺失、current 为空、物理 D 已有已发布观察、不同 KEP、以及 A 发布后的既有区间冲突。 |
| `git diff HEAD^ HEAD --check` | 退出 0。 |
| `git -C vendor/AtlasRAG status --short --branch --untracked-files=all` 与 `git -C vendor/AtlasRAG rev-parse HEAD` | 工作区干净，锁定在 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。 |

## 假设与遗留

- 采用甄别记录指定的半开区间相交规则。若存在多个符合条件的遗留观察，按 `snapshot_id` 排序后提示首个须恢复的快照。
- M-07 按甄别结论忽略。`src/strata/ingestion/kep_parser.py:42` 仍为 `PARSER_VERSION = "strata-kep-parser-v1"`。
- 本轮完成离线验证和 G3 收集。实际持锁、Milvus 检索和发布恢复由下述真机用例验收。

## 需要 Orchestrator 协助

在既有 Postgres、Milvus、Redis 和 CUDA Qwen3 环境中定向复跑新增回归，预期该用例通过。

```bash
cd /home/melon/projects/Strata
HF_HUB_OFFLINE=1 \
STRATA_TEST_EMBEDDING_DEVICE=cuda \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata_local_dev@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_REDIS_URL='redis://127.0.0.1:16379/0' \
/home/melon/projects/Strata/.venv/bin/python -m pytest -m integration tests/test_ingest_integration.py::test_interrupted_publish_blocks_overlapping_snapshot_until_recovered -vv -rs
```
