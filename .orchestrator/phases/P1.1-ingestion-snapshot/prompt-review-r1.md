【Strata · P1.1 · 独立审查 · 第 1 轮】

你是 Strata 项目的独立审查者（Reviewer）。请对照 P1.1 定稿设计、上位设计 v0.3 及真机 G3 实测日志，对 Worker 在两仓的 P1.1 全部实现进行深度代码与安全审查。不要修改任何代码或文件（除写入你的审查报告外）。

请阅读：
1. 执行协议：/home/melon/projects/Strata/.orchestrator/PROTOCOL.md
2. 上位设计：/home/melon/projects/Strata/docs/strata_design_v0_3.md
3. P1.1 定稿设计：/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/design-final.md
4. Worker 实现报告与 G3 修复报告：
   - `/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/worker-impl-r1.md`
   - `/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/worker-g3-fix-1.md`
5. Orchestrator 真机 G3 实跑日志（**7/7 passed**，在真实 Postgres 17.8 + Milvus 2.6.20 + Redis 8.2 + CUDA Qwen3 上执行）：
   - `/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/g3-integration-r2.log`

待审提交范围：
- **Strata 主仓**（`main`：`5db46c9..2c21705`，含 `1e3d086` 与 `2c21705`）：
  - `src/strata/models.py`
  - `src/strata/ingestion/kep_parser.py`
  - `src/strata/ingestion/schema.py`
  - `src/strata/ingestion/ingest_snapshot.py`
  - `src/strata/adapters/atlasrag_adapter.py`
  - `data/snapshots/manifest.json`
  - `tests/test_kep_parser.py`、`tests/test_ingest_dsn.py`、`tests/test_ingest_integration.py`
- **`vendor/AtlasRAG`**（`strata/m1`：`911380c..ddaddf0`）：
  - `git -C vendor/AtlasRAG diff 911380c..ddaddf0` 全部改动（18 个 src 文件 + 3 个测试文件）

重点审查维度：
1. **安全与权限不变量（最高优先）**：
   - `strata_kep_acl` 逻辑锁、默认拒绝（空主体）、固定域/密级守卫、真实 PG 触发器 `20261207_0003` 与 `bump_epochs` 路径是否存在竞态、绕过或静默授权泄漏？
   - `StrataScopeFilter` / `build_strata_scope` / `RetrievalFilterCompiler` / `HybridRetrievalService`：是否严守公共 `QueryFilters` 与企业 MCP schema 零变化、禁止 `published=None` 全局快照、空集短路、防表达式注入与防普通无 `strata` 行误命中？
2. **数据一致性、事务与恢复**：
   - PG 5 张侧表约束（复合外键、`UNIQUE(snapshot_id, doc_id)`、`CHECK` 约束）与 `strata_corpus_state.generation` 递增边界是否严谨？
   - session advisory lock 生命周期、连接泄漏风险、异常退出释放、同 `D` 串行与多 `D`（关闭前任后收紧 `D_prev`）潜在死锁或局部状态残留？
   - 原地 JSON 投影更新（`upsert_structured_metadata_in_place`）、候选/全库核验与 `current_repair`、中断恢复（`PARSED` / `publish` 后 / 扩区中途）是否真实闭合无盲区？
   - Part I 指纹绑定是否排除了可变区间/ACL/快照号，且旧 `R` 已有已发布观察时确实拒绝隐式覆盖？
3. **KEP 解析与溯源保真**：
   - `kep_parser.py` 标题树解析、黑名单任意层级剔除、H5/H6 归属、Markdown 表格与 Note 保真、围栏代码块切分、1-based 闭行号与 `blob_sha` 校验是否存在边界 Bug（如空文件、嵌套围栏、CRLF、越界路径等）？
4. **测试有效性**：
   - G1/G2/G3 测试是否真实测到所宣称的不变量（无假断言、无绕过主路径）；可独立复跑 Strata 离线 `pytest`、`ruff`、`mypy` 及抽查 `vendor/AtlasRAG` 关键单测。

汇报要求：
- 严格按 **高风险必须修正**、**中风险建议修正**、**低风险后续注意** 三类汇报（某类为空写“无”）。
- 每条发现给出：**编号、位置（文件:行号）、触发条件、影响、具体修正建议**。
- 聚焦真实正确性/安全/一致性问题，不要将风格偏好或超出 P1.1 范围的泛化设想标为高/中风险。
- 开头写明总结论（通过 / 需修复高或中风险后复审）。

报告产出：写入 `/home/melon/projects/Strata/.orchestrator/phases/P1.1-ingestion-snapshot/review-r1.md`。
最后一条回复只写报告的绝对路径。
