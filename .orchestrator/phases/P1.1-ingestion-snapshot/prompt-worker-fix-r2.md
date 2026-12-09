【Strata · P1.1 · 审查修复任务 · 第 2 轮（最终收口）】

你是 Strata 项目的实现者（Worker）。请根据 Orchestrator 第 2 轮甄别结论，仅闭合 **H-01 剩余边界**（明确忽略 `M-07`，保持 `PARSER_VERSION = "strata-kep-parser-v1"` 不变；不改动 `vendor/AtlasRAG`；禁止 `git push`）。

请先阅读：
1. 第 2 轮复审报告：/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/review-r2.md
2. 第 2 轮甄别边界：/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/triage-r2.md

定向修复要求（保持最简、零过度设计）：
1. **闭合 H-01（中断未发布 `current` 阻断相交快照构建）**：
   - 在 `src/strata/adapters/atlasrag_adapter.py` 的 `_stage`（已有逻辑 KEP 锁内、调用任何 vendor 构建之前）：
     检查同一 `doc_id` 是否存在**其他未发布观察**（`o.published = FALSE` 且 `o.observation_id <> pending.observation_id` 且 `o.physical_document_id <> d`），满足：
     - 其对应的 vendor `documents.current_revision_id IS NOT NULL`（且该物理文档尚无已发布观察）；且
     - 其区间 `[o.valid_from_ts, o.valid_to_ts)` 与本次待发区间 `[pending.valid_from_ts, pending.declared_valid_to_ts)` 相交（或为同逻辑 KEP 必须先收尾的未决物理 `current`）。
     一旦发现，在进入构建前即抛出 `ObservationConflict`，报错信息明确指出须先恢复的 `snapshot_id`（同时确保重放 A 自身因为 `observation_id == pending.observation_id` 正常放行恢复！）。
   - 注意同步检查：在 `_publish`（同样持逻辑锁）无需重复复杂机制，因为所有对同一 `doc_id` 的写入都串行在 `strata_kep_write:{doc_id}` 下，`_stage` 拦截即已保证 B 不会进入构建。
2. **补充回归测试**：
   - 在 `tests/test_ingest_integration.py` 新增 1 项集成测试（如 `test_interrupted_publish_blocks_overlapping_snapshot_until_recovered`）：
     1. 同一 KEP 的 A（`[10, 25)`）与 B（`[20, 30)`，不同 status/blob 对应不同物理 `D`）；
     2. 让 A 在 vendor `publish` 提交后、Strata `_publish` 前中断并释放锁；
     3. 顺序导入 B：断言 B 在构建前抛出 `ObservationConflict`（报错提及 A 的 `snapshot_id`）、未创建 B 的观察/物理文档/向量、`generation` 未变；
     4. 重放 A：断言 A 正常恢复发布、`generation` 只递增 1、A 可检索、B 仍因区间冲突被拒、`adapter.verify()` 返回 `SAFE_TO_SERVE`。
3. **验证与提交**：
   - 运行 Strata 离线 `pytest`、`ruff check src/strata tests`、`mypy src/strata` 及 `--collect-only -m integration tests/test_ingest_integration.py`（预期收集 11 项）；
   - 确认 `vendor/AtlasRAG` 干净锁定在 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`；
   - 在 Strata `main` 提交：`P1.1: guard overlapping snapshot ingest against unfinished published current`（暂存本次修改文件以及 `.orchestrator/phases/P1.1-ingestion-snapshot/` 下的 `worker-g3-fix-2.md`、`g3-integration-r4-m04.log`、`prompt-review-r2.md`、`review-r2.md`、`triage-r2.md`、`prompt-worker-fix-r2.md`；禁止 `git push`）。

报告产出：写入 `/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/worker-fix-r2.md`（含修订行号、验证命令与结果、commit SHA、以及供 Orchestrator 定向复跑新用例的命令）。
最后一条回复只写报告的绝对路径。
