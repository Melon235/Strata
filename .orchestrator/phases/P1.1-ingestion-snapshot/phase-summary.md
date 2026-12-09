# Strata · 子阶段 P1.1 阶段验收总结

- **阶段**：阶段 1（M1 最小闭环）· P1.1 语料快照、KEP 解析与单库入库
- **状态**：Gate 全部通过（G1–G4），Reviewer 复审结论 **`# 总结论：通过`**，已推送至 GitHub，等待用户审核并放行进入 P1.2
- **仓库状态**：
  - **Strata**：`main` 已推送至 `https://github.com/Melon235/Strata`
  - **`vendor/AtlasRAG`**（本地独立仓，未推送至 `Melon235/AtlasRAG`）：`strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`（工作区干净）

## 1. 核心交付物

1. **冻结语料清单与验证样本**：
   - `data/snapshots/manifest.json`（冻结提交 `kubernetes/enhancements@3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994`）：`KEP-3329`（`blob_sha=03043b6dc8b2baa2d1a0464c769c73c013fbb82e`）、`KEP-3939`（`blob_sha=bd697b3312bd0afc5506a1e563815c571b6a7d21`）以及带 `synthetic: true` 的草案/含表样例 `KEP-9901`。
   - 原始冻结文件存放在已被 `.gitignore` 排除的 `data/snapshots/raw/`，未推入 GitHub。
2. **`vendor/AtlasRAG` 路径 A 最小扩展（`strata/m1@ddaddf0`）**：
   - 可选 `chunk_builder` 回调、`DocumentBuildRunner` 初始安全元数据（空主体）、`DocumentRecoveryService` 复用自定义切分与投影、Part I 指纹绑定 Strata 固定行为版本（排除可变区间/ACL/快照号）；
   - `IndexStructuredMetadataV1` 可选 `strata: StrataMetadataProjection | None = None`（`None` 时省略 `"strata"` 键，普通文本与原生 `TABLE` 零变化），接入写入、候选/全库核验与 `current_repair`，`MilvusIndexProvider.upsert_structured_metadata_in_place` 支持按 child 主键原地更新 JSON 投影并保留向量；
   - 内部专用 `StrataScopeFilter`（必填 `target_commit_ts`、固定 `TEXT_CHILD`）与 `build_strata_scope(...)` 接入双路检索，公共 `QueryFilters` 与企业 MCP schema 零变化。
3. **Strata 主仓实现**：
   - `src/strata/models.py`：`ChunkMetadata`、冻结清单/解析/观察模型、双 blob 与 `kep-number` 校验、关系 ID 归一化（`/keps/.../3939-...` → `KEP-3939`）；
   - `src/strata/ingestion/kep_parser.py`：H2 白名单、任意层级黑名单子树剔除（按原文件禁入行区间校验）、H2–H4 父段边界（H5/H6 归 H4）、管道表格+Note 原样保真、仅认 `\r\n`/`\r`/`\n` 的精确 Git 1-based 行锚、满足 AtlasRAG 校验器与存储往返；
   - `src/strata/ingestion/schema.py`：5 张幂等 PG 侧表（`strata_corpus_state`、`strata_kep_acl`、`strata_content_versions`、`strata_observations`、`strata_chunk_provenance`）及防跨 KEP 错绑/blob 漂移的复合外键；
   - `src/strata/adapters/atlasrag_adapter.py` 与 `src/strata/ingestion/ingest_snapshot.py`：逻辑 KEP 级 session advisory lock（`strata_kep_write:{doc_id}`）、幂等重放、同 blob 状态演进分物理文档、明确后继同事务关闭前任并收紧前任外包、原地扩区与跨库中断恢复、固定域/密级守卫的 `set_kep_acl`（对齐 PG 触发器 `20261207_0003` 的 `min_token_iat` 续签语义）、全库 `verify()` 缺失检测与 CLI 入口。

## 2. Gate 验收结果

| Gate | 验证内容 | 实测结果 | 证据 |
|---|---|---|---|
| **G1** | Strata 离线单测（KEP-3329/3939/9901 精确行锚、黑名单行区间求交、真实校验器与存储往返、双 blob/篡改/CRLF/U+2028/DSN 编码） | **通过（21 passed, 0 failed）** | `worker-fix-r2.md`、`review-r3.md` |
| **G2** | `vendor/AtlasRAG` 路径 A 新增单测 + 完整默认测试基线 | **通过（4062 passed, 4 skipped, 129 deselected, 0 failed）** | 较 P1.0 基线 +10 全绿用例，0 回归（`worker-impl-r1.md`） |
| **G3** | 真实 Postgres 17.8 + Milvus 2.6.20 + Redis 8.2 + CUDA Qwen3 集成测试（覆盖空库域初始化、原生 `TABLE` 共存、全库核验修复、零嵌入幂等重放、状态演进/前任关闭、不连续有效期向量保真与并发扩区、跨库中断恢复、真实触发器撤权、双路 dense/BM25 `OK`/`EMPTY` 与 `section_role` 校验、H-01 并发与中断组合、M-02 删文档核验、M-04 未发布带主体拒绝） | **通过（11/11 全绿）** | `g3-integration-r3.log`（9/10）、`g3-integration-r4-m04.log`（1/1）、`g3-integration-r5-h01.log`（3/3 含新增 H-01 中断组合） |
| **G4** | Ruff + Mypy（两仓）+ Git 清洁度 | **通过** | Strata `ruff` 0 错、`mypy` 9 文件 0 错；AtlasRAG 变更模块 `ruff`/`mypy` 0 错；忽略目录与运行态未入库 |

## 3. 设计评审与审查甄别闭环记录

- **Advisor（2 轮收敛）**：R1 吸收 6 P0 + 3 P1；R2 吸收 5 P0 + 3 P1（关键成果：对齐真实 PG 触发器 `20261207_0003`、固定 M1 域/密级简化写入契约、补复合外键与 advisory lock 串行边界）。
- **Reviewer（3 轮收敛至 `# 总结论：通过`）**：
  - R1（1 高 + 6 中 + 2 低）：采纳 6 项（`H-01`、`M-02`–`M-06`），**忽略 1 项过度设计**（`M-01` 本机离线脚本的持锁断连分布式脑裂状态机），`L-01`/`L-02` 记为低风险备忘；
  - R2（5 项闭合，H-01 留 1 处顺序中断边界，新增 `M-07`）：采纳 `H-01` 剩余边界（10 行收口），**忽略 1 项过度设计**（`M-07` 未发布前因评审修 Bug 将初始解析版本从 `v1` 跳升至 `v2`）；
  - R3：确认 H-01 完全闭合、无新增高/中风险，出具 **`# 总结论：通过`**。

## 4. 下一阶段（P1.2 · 确定性检索管线与 T1–T5）工作草案

如你批准进入 P1.2，计划范围如下（仍先经 Advisor 设计评审 → Worker 实现 → 真机测试 → Reviewer 审查闭环）：

1. **核心模块（严格按 v0.3 §2.2、§4、§5.2，M1 保持 LLM 路由与后置复核默认关闭、留清晰接口）**：
   - `src/strata/config.py`：环境变量加载（`STRATA_TOKEN_BUDGET=1800`、`STRATA_RERANK_MIN_SCORE=0.35`、`STRATA_INCLUDE_ALTERNATIVES=true`、`STRATA_ENABLE_LLM_ROUTER=false`、`STRATA_JWT_SECRET`、目标代码快照配置等）；
   - `src/strata/auth.py`：包装 AtlasRAG `JwtPrincipalResolver`（HS256 + `STRATA_JWT_SECRET`）与可信宿主目标快照绑定（`target_commit`、`target_commit_ts`、`target_version`），拒绝工具入参伪造身份/切面；
   - `src/strata/models.py` 扩展：MCP 双工具入参/出参模型、5 类确定性状态码（`OK` / `INSUFFICIENT_EVIDENCE` / `CONFLICT_DETECTED` / `EXPIRED_OR_DRAFT_ONLY` / `AUTH_OR_SERVICE_ERROR`）、`metrics`；
   - `data/probe_map.yaml` 与 `src/strata/pipeline/probe.py`：确定性路径前缀映射 + PG 授权/切面元数据投影（零向量、零 LLM，静默剔除无权 KEP）；
   - `src/strata/adapters/atlasrag_adapter.py` 读侧扩展：`probe_metadata`、`search_children`（在 `mcp/service.py:391` 对应层级接入逐子段 BGE Rerank 真实分数 + `symbols` 精确词项匹配 + 保留 `before_rerank`/`before_parent_expansion` 授权复核）、`fetch_parents`（含 PG 锚点联结）、`fetch_related`（`see_also` 1-hop 与 `superseded_by` 追查，双侧授权且无权目标 ID 彻底剥离）；
   - `src/strata/pipeline/router.py`（确定性短路 + 留阶段 3 OpenAI 兼容接口）、`src/strata/pipeline/budget.py`（按 `parent_id` 去重、完整父段原子预算组装 1–3 段、使用本地缓存 Qwen3 tokenizer 计数、首段超限返回 `INSUFFICIENT_EVIDENCE` 绝不截断、后续超限整段跳过）、`src/strata/pipeline/verifier.py`（确定性 4A 硬闸门——仅显式 `mode="history"` 放行草案/失效正文，留阶段 3 后置 LLM 复核接口）。
2. **P1.2 Gate（服务函数层 T1–T5 全部自动化通过）**：
   - `tests/test_probe_and_acl.py`、`tests/test_router_and_verifier.py` 及真机 PG + Milvus + BGE Reranker 集成测试覆盖 **T1–T5**（T1 甲乙探针隔离零 3939 泄露、T2 样例一精确命中 KEP-3329 `L1354–1535` 与 `blob_sha`、T3 样例二 1-hop 命中 KEP-3939 且乙零侧信道泄露、T4 4A 硬拦截 `EXPIRED_OR_DRAFT_ONLY` vs `mode="history"` 返回原文与状态、T5 调小预算不截断返回 `INSUFFICIENT_EVIDENCE` 与无关问题被 Rerank 阈值拦截）。
   - 本阶段不做 FastMCP HTTP 服务、Redis 撤权缓存（T6）与 Docker 打包（均留至 P1.3）。
