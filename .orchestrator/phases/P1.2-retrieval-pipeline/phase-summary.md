# Strata · 子阶段 P1.2 阶段验收总结

- **阶段**：阶段 1（M1 最小闭环）· P1.2 确定性检索管线与 T1–T5
- **状态**：Gate 全部通过（G1–G4），Reviewer 复审结论 **`# 总结论：通过`**（高/中/低风险均清零），已推送至 GitHub，等待用户审核并放行进入 P1.3
- **仓库状态**：
  - **Strata**：`main`（实现提交 `4b92cce` + R1 修复 `545ef1a` + 本次结项提交）已推送至 `https://github.com/Melon235/Strata`
  - **`vendor/AtlasRAG`**：P1.2 **零改动**，保持 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`（工作区干净，已与 `origin/strata/m1` 同步）

---

## 1. 核心交付物（13 文件，+4635 / -31 行）

1. **宿主配置与可信身份（`src/strata/config.py`, `src/strata/auth.py`）**：
   - `StrataConfig` 与 `TargetSnapshotContext` 从冻结清单及可信宿主环境绑定目标代码快照（`repo`/`commit_sha`/`commit_ts`/`version`），固定 M1 `jwt_clock_skew_sec=0` 严格拒绝未来 `iat`；宿主覆盖 `STRATA_TARGET_COMMIT` 或 `STRATA_TARGET_REPO` 偏离默认值时强制要求显式提供完整 `(COMMIT, COMMIT_TS, VERSION)`。
   - `StrataAuthenticator` 包装 AtlasRAG `JwtPrincipalResolver`（固定 HS256、强密钥校验、域/密级/角色解析），工具入参严禁覆盖身份或切面（`extra="forbid"`）。
2. **双只读工具契约与内部回执（`src/strata/models.py`）**：
   - 完整实现 `ProbeDesignConstraintsRequest/Response`、`QueryDesignContextRequest/Response`、`EvidenceItem`（含 `v0.3` §4.2 全部 14 字段 + 派生 `is_current_at_target` 标注历史旧件状态）、`QueryMetrics` 与 5 类确定性状态码校验矩阵。
   - 内部 `ObservationDependency`、`ReadContextStamp`、`ProbeExecution`、`QueryExecution` 完整记录返回项、负结果（`EXPIRED_OR_DRAFT_ONLY`/首段超限/复核否决）、关系遍历中间节点及引用放行依赖，供 P1.3 `StrataEvidenceCacheStore` 无缝复用（`AUTH_OR_SERVICE_ERROR` 强制 `stamp=None`、`dependencies=()`）。
   - 语义里程碑比较 `parse_milestone_version` / `is_active_kep`（含空值保护与原始 `superseded_by` 非空退出现行集合）及受限/放行引用识别（`find_referenced_kep_ids` / `extract_all_kep_references`，准确识别 `KEP-xxxx`、`KEP-3329/3939`、`/keps/<sig>/<num>`、`<num>-<slug>` 及声明关系独立编号 `"In 3329"`，同时不误伤退出码区间 `"40-42"`）。
3. **适配层读路径与统一安全闸门（`src/strata/adapters/atlasrag_adapter.py`）**：
   - 向后兼容保留 P1.1 全部写路径与 `authorized_at` 签名，提取共享连接安全查询 `_read_security_and_authorized`，统一固定锁序（先 `domain_security_state FOR SHARE` → 后 `strata_corpus_state id=1 FOR SHARE`，与写侧 `_publish`/`set_kep_acl` 无死锁）。
   - `_read_gate` 在拿锁后及全部授权查询与逐依赖校验完成后、`yield` 前两次校验 `now < exp`、严格 `iat > min_token_iat`、`epochs`、`corpus_generation` 及逻辑/物理双授权；提供 `hold_verifier_gate` 持锁覆盖外部 `llm_verifier` 限时调用，以及 `revalidate_before_publication(..., publication=AsyncExitStack)` 跨传输交付持锁。
   - `search_children` 组合多 query 去重 Dense RRF + 词法单次 BM25 + PG 授权域内区分大小写标识符边界字面量匹配（不伪造 `bm25_score`），先判降级/不可用再判空池，送 BGE 前执行 Q1 受限子段剔除，重排后丢弃 `rerank_score is None` 未评分尾部；`fetch_parents` 复核后经 `ParentContextService.expand` 回取完整父段并做 Q1 整段排除与锚点核验；`fetch_related` 按观察去重展开 `see_also` 1-hop 与深度上限 5 的 `superseded_by` 取代链（防环、断链不回退原件）。
4. **编排管线与纯 PG 探针（`data/probe_map.yaml`, `src/strata/pipeline/{probe,router,budget,verifier,service}.py`）**：
   - `data/probe_map.yaml` 与 `probe.py`：路径边界前缀匹配 + 纯 PG 授权/现行状态投影（零向量、零模型、零 LLM，无权/草案/已取代 KEP 静默剔除）。
   - `router.py`：M1 默认确定性短路（`expand_1hop=True`），保留 Stage 3 可注入 `LlmRouterClient` 协议与限时/坏 JSON 安全回退。
   - `budget.py`：固定本地缓存 `Qwen/Qwen3-Embedding-0.6B`（revision `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3` + 显式 `allow_patterns`）仅对父段正文计数；按 `(D,R,parent_id)` 去重、阈值 `>= 0.35`、不可拆分原子预算上限 3 段（首段超限直接 `INSUFFICIENT_EVIDENCE` 绝不截断，后续超限整段跳过）。
   - `verifier.py` & `service.py`：4A 硬闸门（仅显式 `mode="history"` 放行非现行正文，`mode="auto"` 即使路由预测 `history` 仍拦截）；可选后置 `LlmVerifierClient` 严格限制输入字段、校验 2 段冲突（支持同 KEP 双父段、240 字符有界逐字摘录、禁止未选 KEP 引用）并由服务端构造摘要；所有异常与基础设施故障统一 fail-closed 为全空 `AUTH_OR_SERVICE_ERROR`。

---

## 2. Gate 验收结果

| Gate | 验证内容 | 实测结果 | 证据 |
|---|---|---|---|
| **G1** | Strata 离线单元测试（P1.1 21 项 + P1.2 80 项，覆盖探针、JWT/水位/零容差/后置过期、Q1 正反 ACL 与冻结文本、多 query/符号/未评分尾部、降级透传、4A 铁律、原子预算、取代链与环、冲突与摘录校验、内部回执） | **通过（101 passed, 25 deselected, 0 failed）** | `worker-fix-r1.md`、`review-r2.md` |
| **G2** | `vendor/AtlasRAG` 零改动核验 | **通过（clean）** | `git -C vendor/AtlasRAG status --porcelain` 空输出（`strata/m1@ddaddf0`） |
| **G3** | 宿主机真实 Postgres 17.8 + Milvus 2.6.20 + CUDA Qwen3 + CUDA BGE-reranker-v2-m3 集成测试（`545ef1a` 全量复跑，覆盖 T1–T5、受控一跳开关对照、取代链/环/隐藏中间节点、`STRATA_INCLUDE_ALTERNATIVES`、发布门与 verifier 门双连接撤权/等锁过期/取消释放锁并发屏障） | **通过（14/14 全绿，630.05s，临时 schema 残留 0）** | `g3-integration-r2.log`、`g3-junit-r2.xml`（归档 T3 `KEP-3939` 一跳 10 父段实得 BGE 分数 `0.529385–0.994979`） |
| **G4** | Ruff + Mypy + Diff 格式与仓库清洁度 | **通过** | `ruff check src tests` 0 错、`mypy src` 16 文件 0 错、`git diff --check` 0 错 |

---

## 3. 设计评审与审查分诊闭环记录

- **Advisor（3 轮收敛至 `通过，可定稿为 design-final.md`）**：
  - R1→R2：明确 Q1 方案 B（整段排除含未授权关联引用的子段/父段）、Q2 原始 `superseded_by` 非空退出现行集合、Q3 三路统一 BGE 评分与排序、Q4 保留全局 `corpus_generation` 与路径仅作提示、固定锁序与内部依赖回执交接。
  - R2→R3：补齐 `hold_verifier_gate` 持锁覆盖外部 verifier 派发、全早退路径共享 `publication`、引用放行目标观察入回执、`is_current_at_target`、固定 `jwt_clock_skew_sec=0`、以及同 KEP 双父段冲突与摘录上限。
- **Reviewer（2 轮收敛至 `# 总结论：通过`）**：
  - R1（2 高 + 4 中 + 1 低）：分诊记录 `triage-r1.md` 接受 5 项（`H-01` 冻结 `"In 3329"` 与 `KEP-3329/3939` 引用识别、`H-02` `_read_gate` `yield` 前二次过期检查、`M-02` 避免 `"40-42"` 误判为 `KEP-40`、`M-03` 穿透真实 `search_children` 的降级离线单测、`M-04` 宿主切换 commit/repo 时强制完整目标三元组），**明确忽略 1 项过度设计**（`M-01` 将 PG 共享锁横跨本地单槽 CUDA 信号量），`L-01` 通过宿主机 G3 复跑归档 `g3-junit-r2.xml` 闭合；
  - R2：确认 5 项全部闭合、无新增高/中/低风险，并独立扫描冻结语料全部 52 父段 / 316 子段核对引用提取器 100% 一致，出具 **`# 总结论：通过`**。

---

## 4. 下一阶段（P1.3 · FastMCP HTTP 服务、Redis 撤权缓存 T6、Docker 隔离与 Codex 联调）工作草案

如你批准进入 P1.3（阶段 1 的最后一个子阶段，完成后即达成 M1 完整垂直闭环），计划范围如下：

1. **核心交付模块**：
   - `src/strata/cache.py`（或接入适配层的独立 `StrataEvidenceCacheStore`）：
     - 独立 Strata Redis 命名空间键与类型化响应封装，对 `key + payload` 签 HMAC-SHA256，复用 AtlasRAG runtime freshness owner 管理的共享 Redis `write_fence` 做原子 CAS 写入与 single-flight 合并；
     - 完整复用 P1.2 的 `ProbeExecution`/`QueryExecution`（`dependencies` + `stamp`）与 `revalidate_before_publication`：命中后先验签/验 fence，再用 PG 重查 `epochs`、`corpus_generation`、`min_token_iat` 与全部依赖，并在 `publication: AsyncExitStack` 持锁下交付；
     - **承接 P1.0 `R2-M-01` 备忘**：在设计稿中明确前路由 vs 后路由缓存位点（若后路由则把实际执行的 `expand_1hop` 与 `rewritten_queries` 纳入缓存键，确保未来开启 Stage 3 LLM 路由时零键冲突）。
   - `src/strata/mcp_server.py`：
     - 基于 `mcp` SDK（FastMCP）暴露 Streamable HTTP `/mcp` 端点与两个只读工具（`probe_design_constraints`、`query_design_context`，均标记 `readOnlyHint=True`）；
     - 挂载零信任纯 ASGI Bearer 认证中间件（对齐 AtlasRAG `mcp/auth.py` 拒绝重复 Authorization 头、每请求独立绑定/重置上下文、有界响应交付并由传输层持有 `publication: AsyncExitStack` 直到发送完成）。
   - `deploy/docker-compose.yml`（及必要的 `Dockerfile`）：
     - 按 `v0.3` §6.1 实现独立隔离部署（仅暴露本机 `127.0.0.1:8080/mcp`，只读挂载冻结语料/快照配置，与宿主机开发工作区隔离，明确防外网泄题网络约束）。
   - `AGENTS.md`：按 `v0.3` §6.3 落地项目根目录 Tier 1 路径编排规则。
2. **P1.3 验收门禁（含 M1 最终闭环 T6）**：
   - 离线单测覆盖 `StrataEvidenceCacheStore`（冷 Redis 旁路、HMAC 篡改重算、旧 fence CAS 拒绝、双用户/跨切面/跨模式隔离）与 FastMCP Streamable HTTP 认证/工具契约；
   - `tests/test_e2e_revocation.py`（宿主机真实 PG + Milvus + Redis + CUDA Qwen3/BGE + 真实 HTTP 端点）：完整通过 **T6**（用户甲命中写入 Redis 缓存 → 再次命中缓存 → 撤销用户甲对 KEP-3939 的权限 → 旧 JWT 触发 `min_token_iat` 拒访、续签新 JWT 重查不再返回 3939 且零陈旧缓存泄漏；同步回归在途发布与撤权竞争及 T1–T5 经 HTTP 端到端全绿）；
   - 真实本机 Codex CLI 联调：`codex mcp list` 确认 `strata` 在线并完成一次真实工具调用核验。
