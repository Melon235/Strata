# Strata P1.1 · 第 1 轮审查修复报告

6 个采纳项已完成实现与测试编写。Strata 本地 `main` 提交为 `ffa0147ed40060a5b8cef3841d768dea5924bbe0`，提交说明为 `P1.1: address review-r1 findings`。默认测试 21 项通过，G3 收集到 10 项，待 Orchestrator 在容器栈上验收。AtlasRAG 工作区干净，分支和 HEAD 为 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。本轮在本地完成提交。

## 逐项闭合

| 编号 | 修订位置与结果 | 回归覆盖 |
| --- | --- | --- |
| H-01 | `src/strata/adapters/atlasrag_adapter.py:376`、`:391`、`:420`、`:969`、`:1017`、`:1061`。导入、外包收紧和 current 修复共用 `strata_kep_write:{doc_id}` 上的 PG session advisory lock。登记持锁重查重叠区间，跨 D 前任的外包在同一临界区直接收紧。 | `tests/test_ingest_integration.py:684` 将两个不同 D 的相交区间 `[10,25)`、`[20,30)` 置于发布竞争中。首个写者登记后暂停，由 `pg_locks` 和 `pg_blocking_pids` 确认第二个写者在等待。断言胜方可经 dense 与 BM25 检索，generation 只加 1，败方无观察、物理文档或向量，全库核验为 `SAFE_TO_SERVE`。既有同 D 双向扩区测试同步使用逻辑锁。 |
| M-02 | `src/strata/adapters/atlasrag_adapter.py:1026`。保留 vendor 全库核验、逐 child 投影和原有计数。额外对照已发布观察的去重 `(D,R)` 与 `documents.current_revision_id`，整文档缺失、current 为空或修订不一致时合并 `STRATA_PUBLISHED_CURRENT_MISMATCH` 并返回 `UNSAFE_TO_SERVE`。 | `tests/test_ingest_integration.py:535` 先验证健康态，再删除 Milvus 向量及 vendor 文档和段，确认发布侧表完整且核验明确拒绝服务。 |
| M-03 | `src/strata/models.py:171`、`:304`、`:315`，`src/strata/ingestion/kep_parser.py:195`，`src/strata/ingestion/ingest_snapshot.py:71`。解析对象保留 `kep_yaml_bytes`。共享入口在调用 adapter 之前逐份核对两个 Git blob，并从原字节重算元数据、父子段及排除行区间。输入不一致时抛 `ValueError`。 | `tests/test_kep_parser.py:288` 的 4 个离线用例覆盖 README、YAML、解析元数据和 child 行锚被篡改。批次首项合法时也断言整个 adapter 零调用，覆盖物化和写库前拒绝。`tests/test_ingest_integration.py:584` 用冻结清单的提交时间冲突继续覆盖已发布观察身份校验。 |
| M-04 | `src/strata/adapters/atlasrag_adapter.py:175`、`:480`。对已存在且域与密级正确的物理行统一检查发布观察。尚未发布且主体非空时，在进入构建或恢复前抛 `CanonicalDataError`，涵盖 `current_revision_id IS NULL`。 | `tests/test_ingest_integration.py:885` 中断在实际 `PARSED` 边界，为隔离库中的物理行设置非空主体，再重放并断言恢复未启动，generation 和发布状态保持原值。 |
| M-05 | `src/strata/ingestion/kep_parser.py:122`，`tests/test_kep_parser.py:52`。只将 CRLF、CR、LF 识别为行边界，去除单个末尾换行产生的尾空项。保留行内 U+2028。 | `tests/test_kep_parser.py:214` 分别覆盖 LF 和 CRLF，按原始 LF 字节独立核对父段闭区间 `3–7`、子段闭区间 `3–4` 和 `6–7`，以及字符偏移和文本保真。 |
| M-06 | `tests/test_ingest_integration.py:1131`、`:1175`、`:1186`、`:1236`。G3.7 对两路分别断言正例 `OK`、正常零命中 `EMPTY`。通过 PG 溯源逐个核对返回 child 的物理对和 `section_role`，两路均须命中 `Preemption Retry Matrix` 表格 child（19–22 行）和 `Alternatives > Reuse backoffLimit directly` 正文 child（45–46 行）的对应正例。 | 普通行无 `strata`、外包之外、逻辑 KEP 不匹配和状态不匹配均走实际检索断言。PG 无匹配切面、显式空过滤列表和空 `PublishedRevisionSet` 断言两路 `EMPTY`，并用测试替身确保查询嵌入和两路搜索调用数均为零。 |

核对的 vendor 接口包括 `DocumentBuildRunner.build`（`vendor/AtlasRAG/src/atlasrag/application/document_build.py:332`）、`CurrentIndexRepairService.reconcile_current`（`vendor/AtlasRAG/src/atlasrag/services/sync/current_repair.py:297`）、`GlobalKnowledgeVerificationService.verify`（`vendor/AtlasRAG/src/atlasrag/services/sync/verification.py:170`）、`GlobalSafetyResult`（`vendor/AtlasRAG/src/atlasrag/services/sync/models.py:542`）及 `documents` DDL（`vendor/AtlasRAG/migrations/versions/20260928_0001_stage2_persistence.py:13`）。删除回归使用 `MilvusIndexProvider.delete_document`（`vendor/AtlasRAG/src/atlasrag/providers/index/milvus.py:911`）以及 `chunks`、`elements`、`documents` 的本地仓储删除接口（`vendor/AtlasRAG/src/atlasrag/repositories/postgres/chunks.py:211`、`vendor/AtlasRAG/src/atlasrag/repositories/postgres/elements.py:151`、`vendor/AtlasRAG/src/atlasrag/repositories/postgres/documents.py:122`）。恢复断点使用 `DocumentBuildServices.persist_parsed`（`vendor/AtlasRAG/src/atlasrag/services/indexing/build.py:179`）。规范化与检索契约分别见 `vendor/AtlasRAG/src/atlasrag/domain/ingestion/elements.py:55`、`vendor/AtlasRAG/src/atlasrag/domain/enums.py:29`、`vendor/AtlasRAG/src/atlasrag/services/local_evidence/scope.py:220`、`:258` 和 `vendor/AtlasRAG/src/atlasrag/services/local_evidence/retrieval.py:223`。

## 验证

| 命令 | 结果 |
| --- | --- |
| `/home/melon/projects/Strata/.venv/bin/python -m pytest` | 31 项收集，`21 passed, 10 deselected in 2.32s`，退出 0。 |
| `/home/melon/projects/Strata/.venv/bin/python -m ruff check src/strata tests` | `All checks passed!`，退出 0。 |
| `/home/melon/projects/Strata/.venv/bin/python -m mypy src/strata` | `Success: no issues found in 9 source files`，退出 0。 |
| `/home/melon/projects/Strata/.venv/bin/python -m pytest --collect-only -q -m integration tests/test_ingest_integration.py` | `10 tests collected in 0.86s`，退出 0。原 7 项与新增 H-01、M-02、M-04 三项均可收集。 |
| `git diff HEAD^ HEAD --check -- src/strata tests` | 退出 0。已有 `g3-integration-r1.log` 中的 pytest 输出带行尾空格，已有 `worker-g3-fix-1.md` 带文件尾空行，均按原始内容提交。 |
| `git -C vendor/AtlasRAG status --short --branch` 与 `git -C vendor/AtlasRAG rev-parse HEAD` | 工作区干净，分别输出 `## strata/m1` 和 `ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。 |

修复前运行 `/home/melon/projects/Strata/.venv/bin/python -m pytest -q tests/test_kep_parser.py -k 'physical_line_anchors or first_ingest_rejects'`，新增的 6 个离线用例均失败，覆盖行号漂移和输入进入 adapter 的路径。修复后均通过。另以 `PYTHONPATH=src /home/melon/projects/Strata/.venv/bin/python -` 读取冻结清单，核对 3 篇 README 的行拆分与既有结果相同、3 份原 YAML 的 blob 一致，并验证 G3.7 两个目标 child 的行锚及查询词。

## 提交范围

- 源码与测试共 6 个文件。`src/strata/adapters/atlasrag_adapter.py`、`src/strata/ingestion/ingest_snapshot.py`、`src/strata/ingestion/kep_parser.py`、`src/strata/models.py`、`tests/test_ingest_integration.py`、`tests/test_kep_parser.py`。
- `.orchestrator/phases/P1.1-ingestion-snapshot/` 下 9 份已有阶段记录。`worker-impl-r1.md`、`prompt-worker-g3-fix-1.md`、`worker-g3-fix-1.md`、`g3-integration-r1.log`、`g3-integration-r2.log`、`prompt-review-r1.md`、`review-r1.md`、`triage-r1.md`、`prompt-worker-fix-r1.md`。

## 假设与遗留

- 外包收紧和 Strata current 修复以 `strata_content_versions` 为物理 D 到逻辑 KEP 的权威映射，缺失映射时拒绝操作。M-01 按甄别维持原专用持锁连接、发布前探活和退出关闭语义。
- 本阶段三篇冻结 README 的物理行、锚点和构建版本保持一致。旧版真实 G3 的 7 项通过记录见同目录 `g3-integration-r2.log`，修复后的 10 项真实 G3 待复跑。此次沙箱验证涵盖离线测试和集成收集。

## 需要 Orchestrator 协助

请在已有 Postgres、Milvus 和 Redis 容器栈及本地 Qwen3 缓存上运行以下命令。命令采用上轮使用的 CUDA 设备。预期收集并执行 10 项，记录各项的通过、失败、错误或跳过状态。

```bash
cd /home/melon/projects/Strata
HF_HUB_OFFLINE=1 \
STRATA_TEST_EMBEDDING_DEVICE=cuda \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata_local_dev@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_REDIS_URL='redis://127.0.0.1:16379/0' \
/home/melon/projects/Strata/.venv/bin/python -m pytest -m integration tests/test_ingest_integration.py -vv -rs
```
