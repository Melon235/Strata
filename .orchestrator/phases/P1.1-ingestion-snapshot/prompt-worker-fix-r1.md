【Strata · P1.1 · 审查修复任务 · 第 1 轮】

你是 Strata 项目的实现者（Worker）。请根据 Orchestrator 风险甄别结论，定向修复 P1.1 第 1 轮审查中采纳的 6 项发现（`H-01`、`M-02`、`M-03`、`M-04`、`M-05`、`M-06`）。**明确忽略 `M-01`（判定为过度设计，请勿改动持锁断连脑裂框架），不改动 `vendor/AtlasRAG`，不执行 `git push`。**

请先阅读：
1. 执行协议：/home/melon/projects/Strata/.orchestrator/PROTOCOL.md
2. 审查报告：/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/review-r1.md
3. 甄别边界：/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/triage-r1.md

定向修复要求：
1. **H-01（同逻辑 KEP 跨物理版本串行化）**：
   - 将写锁粒度从物理 `D` 提升为**逻辑 `doc_id`**（如 `strata_kep_write:{doc_id}`），`ingest_document`、`reconcile_envelope`、`repair_current` 对同一逻辑 KEP 共用该锁（`reconcile_envelope` / `repair_current` 可按物理 `D` 从 `strata_content_versions` 查出 `doc_id` 再加锁，若本轮发布关闭了同一 `doc_id` 下的 `previous_d`，可直接在同一 `doc_id` 锁内收紧，彻底消除双锁竞争与跨 `D` 死锁风险）。
   - 确保同 KEP 的两个不同物理版本 `D0`、`D1` 并发导入相交区间时，胜方完成后败方在进入任何 vendor 构建之前即因区间冲突被拒，不留孤立 `current` 或向量，`verify()` 保持 `SAFE_TO_SERVE`。
   - 在 `tests/test_ingest_integration.py` 增加“两个不同 `D` + 屏障竞争发布相交有限区间”的回归测试，断言胜方可读、`generation` 只加 1、败方无遗留 `current`/向量、`verify()` 通过。
2. **M-02（`AtlasRagAdapter.verify()` 检测已发布 KEP 整文档缺失）**：
   - 在 `AtlasRagAdapter.verify()` 中除执行 vendor 全库核验外，核对 `strata_observations WHERE published = TRUE` 的所有去重 `(physical_document_id, physical_revision_id)` 是否均在 vendor `documents` 表存在且 `current_revision_id == physical_revision_id`；任一缺失或不符时返回 `UNSAFE_TO_SERVE`（保留现有对原生文档与逐 child 投影的核验）。
   - 在 `tests/test_ingest_integration.py` 增加回归测试：侧表已发布观察完整、但整份物理文档及向量被删除后，`verify()` 明确返回 `UNSAFE_TO_SERVE`。
3. **M-03（共享程序化入库入口 `ingest_snapshot` 强制校验冻结字节与解析一致性）**：
   - 让 `ParsedKepDocument` 保留 `kep_yaml_bytes: bytes`（由 `parse_kep` 填充），在共享入口 `ingest_snapshot`（或入库前校验步骤）强制校验：`git_blob_sha(doc.readme_bytes) == doc.entry.blob_sha`、`git_blob_sha(doc.kep_yaml_bytes) == doc.entry.kep_yaml_blob_sha`，并校验 `doc.metadata` 与 `doc.sections` 与由两份原文字节重新解析的结果一致（不满足则在物化和 PG/Milvus 写入前抛 `ValueError`）。
   - 在离线单元测试中补充首次入库传入伪造正文/元数据/行锚的负例，断言在物化与写库前即失败。
4. **M-04（修复未发布物理行非空主体的分支缩进缺陷）**：
   - 在 `src/strata/adapters/atlasrag_adapter.py:461–479` 中，对任意已存在的物理 `stored` 独立查询是否已有 `published = TRUE` 的 Strata 观察；若无已发布观察且 `stored.acl_principals` 非空（无论 `current_revision_id` 为 `None` 或其他值），在构建或恢复前统一拒绝并抛 `CanonicalDataError`。
   - 在 `tests/test_ingest_integration.py`（或离线/集成测试）补充“物理行存在、`current_revision_id is None`、已有非空主体”的恢复拒绝用例。
5. **M-05（精确 Git 物理行切分，保留 `U+2028` 等 Unicode 字符）**：
   - 将 `src/strata/ingestion/kep_parser.py`（及 `tests/test_kep_parser.py` 中用于独立断言的切片辅助函数）从 `str.splitlines()` 改为仅识别 `\r\n`、`\r`、`\n`（例如先规范化 `\r\n` / `\r` 为 `\n` 再按 `\n` 切分，去除文件末尾单个结束换行产生的尾空项），完整保留正文中的 `U+2028` 等 Unicode 字符。
   - 在 `tests/test_kep_parser.py` 补充覆盖 `CRLF` 与含 `U+2028` 的离线单测，直接基于原始字节 LF 边界独立断言正文保真、父子段 1-based 闭行号及字符偏移。
6. **M-06（强化 G3.7 状态码与 `section_role` 逐 child 断言）**：
   - 在 `tests/test_ingest_integration.py` 的 `test_g3_7` 中，对 dense 与 BM25 两个分支分别显式断言：正例分支状态为 `BranchStatus.OK`，正常负例（普通无 `strata` 行、区间外、不匹配 `doc_id`/`kep_status` 等）分支状态为 **`BranchStatus.EMPTY`**（绝不把 `UNAVAILABLE` 误当通过；显式空列表/空 `PublishedRevisionSet` 按短路契约断言）；
   - 通过查询 `strata_chunk_provenance` 逐条核对正例返回的每个 `chunk_id` 的实际 `section_role` 与查询过滤完全一致，并对 `normative`（含表格小节）与 `rejected_alternatives`（`Alternatives` 小节）分别断言命中预期目标小节 child。

验证与提交要求：
1. 在 Strata 根目录执行：
   - `/home/melon/projects/Strata/.venv/bin/python -m pytest`（全通过，含新增离线单测）
   - `/home/melon/projects/Strata/.venv/bin/python -m ruff check src/strata tests`
   - `/home/melon/projects/Strata/.venv/bin/python -m mypy src/strata`
   - `/home/melon/projects/Strata/.venv/bin/python -m pytest --collect-only -q -m integration tests/test_ingest_integration.py`
2. 确认 `vendor/AtlasRAG` 保持干净未改动（`strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`）。
3. 在 Strata 主仓 `main` 分支提交本次修复：`P1.1: address review-r1 findings`（暂存本次修改文件以及 `.orchestrator/phases/P1.1-ingestion-snapshot/` 下已有的 `worker-impl-r1.md`、`prompt-worker-g3-fix-1.md`、`worker-g3-fix-1.md`、`g3-integration-r1.log`、`g3-integration-r2.log`、`prompt-review-r1.md`、`review-r1.md`、`triage-r1.md`、`prompt-worker-fix-r1.md`；不要暂存被忽略文件，**禁止 `git push`**）。

报告产出：写入 `/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/worker-fix-r1.md`（逐项列出 6 项闭合位置、关键变更、验证命令与结果、commit SHA，以及供 Orchestrator 代跑 G3 的命令）。
最后一条回复只写报告的绝对路径。
