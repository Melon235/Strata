【Strata · P1.1 · 实现任务】

你是 Strata 项目的实现者（Worker）。请严格按定稿设计文档完成子阶段 P1.1 的全部代码实现、单元测试、集成测试编写与本地自检。

请先阅读：
1. 执行协议：/home/melon/projects/Strata/.orchestrator/PROTOCOL.md（特别注意离线限制、双仓提交约定与禁止 `git push`）
2. 上位设计：/home/melon/projects/Strata/docs/strata_design_v0_3.md
3. P1.0 勘察定稿：/home/melon/projects/Strata/docs/atlasrag-recon.md
4. P1.1 定稿设计：/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/design-final.md
5. 已准备好的冻结清单与原文：/home/melon/projects/Strata/data/snapshots/manifest.json（及 `data/snapshots/raw/3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994/` 下 3 篇 KEP）

实现范围与关键要求（全部细节以 `design-final.md` 为准）：
1. **`vendor/AtlasRAG` 最小扩展（`strata/m1` 分支单独提交）**：
   - `BuildResources` 可选 `chunk_builder` 与 `strata_metadata_provider`、`DocumentBuildRunner` 初始安全元数据（空主体）、`DocumentRecoveryService` 同步复用自定义 `chunk_builder` 与投影提供器、Part I 指纹绑定 Strata 固定行为版本（排除可变区间/ACL/快照号）；
   - `IndexStructuredMetadataV1` 路径 A 可选 `strata: StrataMetadataProjection | None = None`（`None` 时省略 `"strata"` 键，完整保留原键与 `null` 值），注入 `candidate.py` / `records.py` / 候选与全库 `verification.py` / `current_repair.py` / `recovery.py`；`MilvusIndexProvider` 新增按 child 主键原地更新 `structured_metadata` JSON 的方法（保留 `dense_vector` 等全部字段并 Strong 回读核验）；
   - 新增内部 `StrataScopeFilter`（必填 `target_commit_ts`、固定 `TEXT_CHILD`）与唯一内部构造入口 `build_strata_scope(...)`（不改公共 `QueryFilters` 与企业 MCP schema），接入 `RetrievalFilterCompiler` 与 `HybridRetrievalService`（显式 `PublishedRevisionSet`、缺参/冲突抛 `InvariantViolationError`、空集短路）。
   - 在 `vendor/AtlasRAG` 新增针对性单测，并跑完整默认测试集确认 0 failed、0 error（沿用 P1.0 离线回环命令即可，注意如变更了测试集计数请给出归因）。
2. **Strata 主仓实现（`main` 分支提交）**：
   - `src/strata/models.py`：`ChunkMetadata`、冻结清单/解析/入库模型、双 blob 核验、`kep-number` 校验、关系 ID 归一化（`/keps/.../3939-...` → `KEP-3939`）；
   - `src/strata/ingestion/kep_parser.py`：H2 白名单、任意层级黑名单子树剔除与禁入行区间、H2–H4 父段边界（H5/H6 归 H4）、含 Markdown 表格与 Note 完整保真、围栏代码与正文按空行切 child 满足 `validate_parsed_document` / `validate_chunk_set` / 存储往返；
   - `src/strata/ingestion/schema.py`：幂等 DDL 5 张轻量表（`strata_corpus_state`、`strata_kep_acl`、`strata_content_versions`、`strata_observations`、`strata_chunk_provenance`）及复合唯一键/复合外键；
   - `src/strata/adapters/atlasrag_adapter.py` 与 `src/strata/ingestion/ingest_snapshot.py`：物化路径、同 `D` session advisory lock、步骤 1–3 幂等/中断恢复/原地扩区/明确后继关闭前任并收紧前任外包、固定域/密级守卫的 `set_kep_acl`（遵循 PG 触发器 `20261207_0003` 真实语义）、CLI 入口与 `STRATA_KEP_SUBSET` 支持；
   - 测试：`tests/test_kep_parser.py`（全离线覆盖 G1.1–G1.6）与 `tests/test_ingest_integration.py`（标 `@pytest.mark.integration`，完整覆盖 G3.1–G3.7，默认读取环境变量 `STRATA_TEST_POSTGRES_DSN` / `STRATA_TEST_MILVUS_URI` / `STRATA_TEST_REDIS_URL`，缺省指向 `postgresql://strata:strata_local_dev@127.0.0.1:15432/strata`、`http://127.0.0.1:29530`、`redis://127.0.0.1:16379/0`，并在测试中做好数据隔离或按独立测试 collection/schema 清理以便重复运行）。
3. **验证与提交（G1–G4）**：
   - 运行 Strata 默认单测（`/home/melon/projects/Strata/.venv/bin/python -m pytest`）、`ruff check src/strata tests`、`mypy src/strata`；
   - 运行 `vendor/AtlasRAG` 变更模块 `ruff` / `mypy` 与完整默认 `pytest` 基线；
   - 尝试运行集成测试：若离线沙箱无法连本机 `127.0.0.1:15432/29530`，严禁绕过沙箱，按 PROTOCOL.md 在报告的「需要 Orchestrator 协助」小节给出确切运行命令，由 Orchestrator 在真实容器栈上代跑验收；
   - 分别提交：`vendor/AtlasRAG`（`strata/m1` 分支：`P1.1: minimal AtlasRAG extensions for Strata path-A ingestion`）与 Strata 主仓（`main` 分支：`P1.1: implement KEP parser, side-tables, and path-A ingestion`；含 `.gitignore`、`data/snapshots/manifest.json`、`.orchestrator/phases/P1.1-ingestion-snapshot/` 已有阶段文档与全部源码/测试，不含忽略目录与运行态；**禁止 `git push`**）。

报告产出：
将完整实现与验证报告写入 `/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/worker-impl-r1.md`（含两仓 HEAD SHA、改动文件清单、G1/G2/G4 命令与完整输出计数、G3 集成测试代跑命令、假设与遗留）。
最后一条回复只写报告的绝对路径。
