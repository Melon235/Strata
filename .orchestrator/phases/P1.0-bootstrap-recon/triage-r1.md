# Strata P1.0 · 审查意见甄别记录（Triage R1）

审查输入：`.orchestrator/phases/P1.0-bootstrap-recon/review-r1.md`（2 高风险 + 4 中风险 + 0 低风险）。

## 逐项判定

| 编号 | 原分级 | 判定 | 反过度设计 / 范围边界说明 |
|---|---|---|---|
| **H-01** | 高风险 | **采纳（必须修）** | 真实 4A 漏洞：v0.3 §1.1 明确要求“含 LLM 路由场景下不得将过期/草案条款自动注入修复上下文”。修订时采用最简确定性规则：仅显式 `mode="history"` 放行草案/失效正文；`mode="auto"` 下路由预测 `history` 不能绕过 4A，仅命中授权草案时仍返回 `EXPIRED_OR_DRAFT_ONLY`（`evidences=[]`），并在样例 B 增补该分支。 |
| **H-02** | 高风险 | **采纳（收敛边界）** | 真实一致性缺口：若仅更新现有物理行而不维护逻辑 KEP 权威 ACL，后续导入/在途发布可能回写旧名单。**防过度设计约束**：只需在 Strata PG 侧表指定单一权威逻辑 KEP ACL 记录（含版本），撤权事务同步更新该记录 + 已有物理行 + 域 epoch，发布事务内读取该权威记录并核对版本（未发布物理行默认空 ACL），并补 C 变体推演；**不设计重型分布式锁或复杂并发框架**（M1 导入为受控离线快照）。 |
| **M-01** | 中风险 | **采纳（必须修）** | 直接自相矛盾：正文既说单向量+PG 多段不连续区间，又在 Milvus 写单段 AND 标量过滤，会导致第二段有效区间被索引误杀，且观察级元数据归属不明。采用最简规则：Milvus 标量存该 `(D,R)` 的外包覆盖区间 `[min_from, max_to)`，双路搜索与 PG 精确区间预选的 `(D,R)` 求交；PG 返回命中的 `observation_id` 供应观察级出处/关系，不可变行号/blob 取自 `(D,R,chunk_id)`。 |
| **M-02** | 中风险 | **采纳（必须修）** | 真实兼容边界：`RedisMcpEvidenceCacheStore` 强校验企业 6 段键前缀与企业响应模型，且冷 Redis 无 fence 会报错。在 §6/§9 明确 Strata 采用独立类型化 `StrataEvidenceCacheStore`（不强塞不兼容键给企业接口），保留键+载荷 HMAC 验真、CAS 写入、PG 全依赖复核，并写明 fence 初始化/轮换入口（对接 `runtime/cache_freshness.py:69` 及旁路/fail-closed 语义）。 |
| **M-03** | 中风险 | **采纳（反过度侵入）** | 该意见本身正是**防 vendor 过度改造**：先对比“复用现有 v2 `structured_metadata` JSON 嵌套路径前置过滤 + 独立期望投影（不另建 schema/collection）”与“独立 collection + 显式注入 `MilvusIndexProvider(collection_name=...)`”两条路径，按实际源码限制给出最小改造选型与完整装配点，避免漏掉 `runtime/composition.py` 硬编码 `atlas_chunks` 导致初始化失败。 |
| **M-04** | 中风险 | **采纳（必须修）** | KEP-3329/3939 的 `Design Details` 含大量 Markdown 管道表格，vendor `validate_chunk_set` 拒绝 `TEXT_PARENT` 指向 `TABLE` 元素，P1.1 必踩坑。采用最简规则：Strata `kep_parser` 将准入 H3/H4 小节（含内嵌 Markdown 表格及表后 Note）统一生成为规范文本元素保留原始 Markdown 表格文本，父段为 `TEXT_PARENT`、子段为 `TEXT_CHILD`，Strata 检索限定 `TEXT_CHILD`，不改 vendor 原生 `TABLE` 管线。 |

## 汇总
- **采纳修复**：6 项（H-01, H-02[收敛], M-01, M-02, M-03, M-04），全部仅修订 `docs/atlasrag-recon.md`，不改动业务代码，不改动 `vendor/AtlasRAG`。
- **忽略**：0 项。
