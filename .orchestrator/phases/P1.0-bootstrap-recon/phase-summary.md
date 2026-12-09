# Strata · 子阶段 P1.0 阶段验收总结

- **阶段**：阶段 1（M1 最小闭环）· P1.0 仓库初始化与 AtlasRAG Step 0 源码勘察
- **状态**：Gate 全部通过（G1–G4），待用户审核并确认进入 P1.1
- **GitHub 仓库**：`https://github.com/Melon235/Strata`（分支 `main`）

## 1. 交付物与验证结果

| Gate | 验收内容 | 结果 | 证据来源 |
|---|---|---|---|
| **G1** | 工程骨架 + 离线 wheel 构建 + 仓库外隔离导入 + 冒烟测试 | **通过** | `pyproject.toml`、`src/strata/{,adapters/,ingestion/,pipeline/}__init__.py`、`tests/test_smoke.py`、`README.md`；`setuptools.build_meta` 离线打 wheel 校验 `METADATA` 与 4 个包；`python -I` 仓库外导入均来自 wheel、`atlasrag` 来自锁定 `vendor/AtlasRAG/src`；`pytest` 1/1 passed |
| **G2** | `vendor/AtlasRAG` 默认测试集基线 | **通过** | 在离线隔离回环下完整运行：`4052 passed, 4 skipped, 129 deselected, 0 failed, 0 error`（4 处 skip 为可选依赖 Playwright/deepeval；129 项为 `integration`） |
| **G3** | 只读勘察报告 `docs/atlasrag-recon.md`（1–10 项） | **通过** | 覆盖全部 10 节、5 类适配层操作草案、A/B/C 三推演样例；经独立脚本核对 **271 处源码引用 / 213 处不重复行号 / 105 处 AST 精确声明 / 0 失效** |
| **G4** | 仓库清洁度与 vendor 锁定 | **通过** | Strata `main` 提交干净（废弃稿 `docs/engineering-context-mcp-design.md`、运行态与大文件已忽略）；`vendor/AtlasRAG` 保持 `strata/m1@911380c5d349db2e4c52c8393f0a0e6a05fadb8e` 零改动 |

## 2. 关键架构决策（Advisor + 两轮 Review 收敛成果）

1. **检索接入点**：绕过企业 MCP 默认 `0.5` 充分性门槛，在 `mcp/service.py:391` 对应层级（RerankerService 返回逐子段真实分数后、选择与判空前）接入 Strata `0.35` 阈值，保留全部 PG 授权复核点。
2. **同 blob 状态演进与不连续有效期**：以 `(file_path, blob_sha, kep_status)` 对应独立物理 `document`（各自维护 `current`），规避 AtlasRAG 仅认可 `current_revision_id` 导致旧切面失效；Milvus 存外包区间、PG 按精确区间预选 `(D,R,observation_id)` 并供应观察级元数据，保证每 child 仅一条向量。
3. **最小 vendor 改造路径（路径 A）**：优先复用现有 `atlas_chunks` v2 ACL schema 的 `structured_metadata` JSON 字段 + `scope.py` 有类型 JSON 路径前置过滤 + 独立期望投影（不另起新 collection/schema），外加 `services/indexing/build.py` 的可选 `chunk_builder` 回调，最大程度降低 vendor 回归面。
4. **含 Markdown 表格小节表示**：`kep_parser` 在持久化前将准入 H3/H4 小节（含管道表格与表后 Note）统一建为规范文本元素保留原始 Markdown，生成 `TEXT_PARENT` / `TEXT_CHILD`，Strata 检索限定 `TEXT_CHILD`，规避 `validate_chunk_set` 拒绝 `TEXT_PARENT` 指向 `TABLE` 且不改原生 `TABLE` 管线。
5. **安全与 4A 硬边界**：
   - 仅显式 `mode="history"` 放行草案/失效正文，`mode="auto"` 下路由预测 `history` 不能绕过 4A；
   - Strata PG 侧表维护按逻辑 KEP 的唯一权威 ACL 与 `acl_version`，撤权与发布事务共享同一行锁与重读机制；
   - 响应缓存使用独立类型化 `StrataEvidenceCacheStore`（HMAC 验真 + 共享 `runtime/cache_freshness.py` fence + 命中后 PG 全依赖复核）。

## 3. 审查与反过度设计甄别汇总

- **Advisor R1**：6 条建议（4 P0 + 2 P1）全部采纳并收敛定稿（1 轮收敛）。
- **Reviewer R1**：2 高风险（H-01, H-02）+ 4 中风险（M-01–M-04），全部甄别为真实缺口并采纳（对 H-02 明确轻量 PG 侧表边界、不引入重型并发框架），经 Worker 修复后在 R2 全部验证闭合。
- **Reviewer R2**：首轮 6 项全闭合；新增 1 项中风险 `R2-M-01`（关于阶段 3 LLM 路由开启后 `expand_1hop` 与响应缓存键的组合）。甄别判定为 **P1.0 阶段范围外过度细化**（M1 路由关闭且缓存属 P1.3），**予以忽略不阻塞 P1.0**，转记为 P1.3 缓存设计备忘（届时明确路由前 vs 路由后缓存选型）。

## 4. 下一阶段（P1.1 · 语料快照、KEP 解析与入库）工作草案

如你批准进入 P1.1，计划推进如下：

1. **Orchestrator 离线预备（联网操作由我完成，Codex 保持离线）**：
   - 从 `kubernetes/enhancements@3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994` 冻结抓取 KEP-3329 与 KEP-3939 的 `README.md` 与 `kep.yaml`，校验 KEP-3329 blob SHA（`03043b6dc8b2baa2d1a0464c769c73c013fbb82e`）及第 1388–1393 行原文，基于 git 历史生成精确 `valid_from_ts` / `valid_to_ts` 写入 `data/snapshots/manifest.json`；
   - 构造 1 份带 `synthetic: true` 的草案/失效样例（供后续 T4 验收）；
   - 准备 Strata 独立的本地基础设施 compose（项目名 `strata`，独立端口，Postgres/Milvus/etcd/MinIO/Redis，不含 SearXNG）——**启动前需确认是否由我停掉当前运行中的另外两套 AtlasRAG 容器以释放内存**。
2. **P1.1 核心开发范围（经 Advisor 评审 → Worker 实现 → Reviewer 审查闭环）**：
   - `vendor/AtlasRAG`（`strata/m1` 分支）最小扩展：`build.py` 可选 `chunk_builder` 回调 + 路径 A 的 `structured_metadata` Strata 类型化元数据写入/核验投影与 `scope.py` 有类型 JSON 路径前置过滤，保证原有默认测试全绿；
   - `src/strata/models.py`（`ChunkMetadata` 及快照/节段模型）；
   - `src/strata/ingestion/kep_parser.py`（白名单/黑名单过滤、含表格 H3/H4 完整 `TEXT_PARENT` + 自然段 `TEXT_CHILD`、精确 1-based 行号与 Git blob 溯源）；
   - Strata PG 侧表迁移（逻辑 KEP 权威 ACL、观察与精确区间、段级行号/blob 溯源）；
   - `src/strata/ingestion/ingest_snapshot.py` 与适配层入库路径（按 `(file_path, blob_sha, kep_status)` 去重、幂等重放、状态演进分文档）。
3. **P1.1 Gate**：
   - `tests/test_kep_parser.py` 全绿（样例一行号与 blob 精确匹配、黑名单零入库、含表小节+Note 同父段）；
   - `vendor/AtlasRAG` 默认测试零回归；
   - 真实 Postgres + Milvus 集成测试通过（幂等重放、同 blob 状态变更分文档、时间切面边界、Milvus 核验投影通过）。
