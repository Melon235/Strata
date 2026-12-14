# Strata P1.2 审查分诊记录 · 第 1 轮（Triage R1）

- **审查输入**：`.orchestrator/phases/P1.2-retrieval-pipeline/review-r1.md`（对象：`main@4b92cce`）
- **原报告统计**：高风险 2 项（H-01, H-02）、中风险 4 项（M-01, M-02, M-03, M-04）、低风险 1 项（L-01）
- **分诊结论**：**接受修正 5 项**（`H-01`, `H-02`, `M-02`, `M-03`, `M-04`），**明确忽略 1 项**（`M-01`，过度设计/连接池反模式），**非阻塞操作项 1 项**（`L-01`，由 Orchestrator 宿主复跑时归档 JUnit XML）。

---

## 逐项裁决

### 1. H-01（高风险）→ **接受修正**
- **核实**：冻结 `KEP-3939/README.md:328` 确为独立子段并以 `"In 3329, there was a decision..."` 引用其声明的 `see-also: [KEP-3329]`；`data/probe_map.yaml:9` 确采用 `KEP-3329/3939` 并列编号写法，而当前 `_KEP_REFERENCE` 均漏识别。
- **最小修复要求**：
  1. `find_referenced_kep_ids(text, candidate_kep_ids)` 针对 `candidate_kep_ids`（仅当前观察声明的关系编号集合）补充独立数字边界匹配 `(?<![A-Za-z0-9_]){num}(?![A-Za-z0-9_])`，同时继续合并 `extract_all_kep_references(text)` 交集。
  2. `extract_all_kep_references(text)` 补齐共享 `KEP-` 前缀的并列编号（如 `KEP-3329/3939`、`KEP-3329/KEP-3939`、`KEP-3329 / 3939`）。
  3. 补充离线单测：反向 ACL（仅授 3939、无 3329）下使用真实 `L328–333` 子段验证子段在进 BGE 前被剔除且回执仅留授权源 3939；同 KEP 双父段冲突摘要含 `KEP-3329/3939` 时被拒绝并转 `AUTH_OR_SERVICE_ERROR`。

### 2. H-02（高风险）→ **接受修正**
- **核实**：`src/strata/adapters/atlasrag_adapter.py:1000-1122` 中 `_read_gate` 在锁后先查一次 `now < exp`，随后执行两条异步 PG 查询与逐依赖核对，但 `yield conn, authorized` 前未再次复核 `now < exp`。
- **最小修复要求**：
  1. 保留拿锁后的首次检查以尽早拒绝；在 `_read_gate` 完成全部查询与依赖核对后、`yield conn, authorized` 前再检查一次 `if not self._clock() < ctx.principal.expires_at_epoch_seconds: raise McpAuthenticationError(...)`。
  2. 补充可控时钟单测：授权行读取前 `now < exp`、读取完成后恰好 `now >= exp`，分别断言 `hold_verifier_gate`（verifier 零派发）与 `revalidate_before_publication`（返回全空 `AUTH_OR_SERVICE_ERROR`）。

### 3. M-01（中风险）→ **忽略（过度设计 / 池与锁反模式）**
- **核实与忽略理由**：
  1. **信任边界不同**：本地 `BgeRerankerProvider` 运行在服务端自身进程内存内，不向任何外部第三方网络发出正文（不同于需要 `hold_verifier_gate` 保护的外部 HTTP LLM verifier）。BGE 评分结果不直接返回给客户端，随后仍须通过 `before_parent_expansion` 和持锁 `revalidate_before_publication` 两道 PG 安全门，撤权后客户端绝不会收到任何数据。
  2. **与底座生产契约一致**：AtlasRAG 自身企业 MCP 服务（`vendor/AtlasRAG/src/atlasrag/mcp/service.py:388-391`、`mcp/revalidation.py:190-198`）同样在 `before_rerank` 完成后释放事务，再执行本地 `reranker.rerank()`。
  3. **真实副作用风险**：`BgeRerankerProvider` 内部使用单槽 `asyncio.Semaphore(1)` 串行化 GPU 推理。若将 PG 事务与 `domain_security_state FOR SHARE` 锁横跨 GPU 排队与前向推理，在高并发查询下可能耗尽有限的 PG 连接池（`postgres_pool_max_size`）并长期阻塞控制面 ACL 撤权与文档发布。
  - 因此维持 `design-final.md` 原有边界，不修改本地 BGE 锁范围。

### 4. M-02（中风险）→ **接受修正**
- **核实**：`src/strata/models.py:647` 的 `(?<![A-Za-z0-9])([0-9]+)-[a-z0-9][a-z0-9-]*` 确实会把冻结 `KEP-3329/README.md:371` 的退出码区间 `"40-42"` 误识别为 `KEP-40`，导致合法冲突被误判为 `AUTH_OR_SERVICE_ERROR`。
- **最小修复要求**：
  1. 将自由文本目录简写分支收紧为要求连字符后 slug 以字母开头（`(?<![A-Za-z0-9_])([0-9]+)-[a-z][a-z0-9-]*`），保留 `KEP-xxxx`（含并列编号）与 `/keps/<sig>/<num>` 规范路径识别。
  2. 补充带冻结原文 `"40-42"` 退出码区间的合法冲突正例，同时保留未选 KEP 引用拒绝反例。

### 5. M-03（中风险）→ **接受修正**
- **核实**：`tests/test_probe_and_acl.py:720-728` 直接 mock 掉了整个 `adapter.search_children`，导致 `search_children` 内部对 Dense/BM25 `UNAVAILABLE`、`self._reranker is None`、未初始化 `BgeRerankerProvider` 与降级 rerank 候选池的拒绝分支未被离线测试通过 `StrataService` 覆盖。
- **最小修复要求**：
  1. 在 `tests/test_probe_and_acl.py` 新增离线参数化用例，保留真实 `StrataService` 与真实 `AtlasRagAdapter.search_children`，在底层 provider 层分别注入 Dense 不可用、BM25 不可用、`reranker=None`、未初始化 `BgeRerankerProvider`、降级 reranker（触发 `pool.degraded`），统一断言 `AUTH_OR_SERVICE_ERROR`、`stamp is None`、空 `dependencies` 与全空字段；并用正常空召回对照断言 `INSUFFICIENT_EVIDENCE`。

### 6. M-04（中风险）→ **接受修正**
- **核实**：`src/strata/config.py:70-78` 允许仅设置 `STRATA_TARGET_COMMIT`（或 `STRATA_TARGET_REPO`）而继续静默沿用冻结默认提交的 `commit_ts` 与 `version`，会在历史提交评测中造成返回 SHA 与实际时间切面/版本错配。
- **最小修复要求**：
  1. 在 `load_strata_config` 中，当解析出的 `(repo, commit)` 与 `manifest.default_target_code` 不同时，要求 `env` 中同时显式提供 `STRATA_TARGET_COMMIT`、`STRATA_TARGET_COMMIT_TS` 与 `STRATA_TARGET_VERSION`（缺任一项抛 `ValueError`）。
  2. 在 `tests/test_probe_and_acl.py` 补充只覆盖 `STRATA_TARGET_COMMIT`（或只改 repo / 漏 ts 或 version）报错与完整三元组覆盖通过的断言。

### 7. L-01（低风险）→ **非阻塞操作项**
- 无需修改业务代码；Orchestrator 在修复后于宿主机复跑 G3 时附加 `--junitxml=.orchestrator/phases/P1.2-retrieval-pipeline/g3-junit-r2.xml -o junit_family=xunit1`，随阶段日志一并归档 T3 实得 BGE 分数。
