# [TASK_ID: P1.2-review-r1] 审查 Strata P1.2：确定性检索管线与 T1–T5

你正在离线沙箱（`network_access=false`）担任 Strata 项目的代码审查员（Reviewer）。请对 P1.2 实现做严格的阶段审查。**不要修改任何业务源码或提交 git**，只把审查报告写入指定路径。

## 审查对象
- Strata 提交 `main@4b92ccecb37f098aebe00801c07aee4b175a2b3e`（相对 `82765ef` 的差异：`git diff 82765ef 4b92cce`）
- `vendor/AtlasRAG` 应为零改动（`strata/m1@ddaddf0`）

## 必读文档
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/design-final.md`（权威定稿规格）
2. `/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/worker-report.md`（实现报告）
3. `/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/g3-integration-r1.log`（Orchestrator 在宿主机真实 Postgres 17.8 + Milvus 2.6.20 + CUDA Qwen3 + CUDA BGE 上运行的 G3：**14 passed in 636.31s**）
4. `/home/melon/projects/Strata/docs/strata_design_v0_3.md`（§4、§5、§7.1 T1–T5）

## 审查重点
1. **规格符合度**：逐项对照 `design-final.md` §3（各模块）与 §5（终审备忘），标出未落实、落实错误或偏离之处。
2. **安全边界**（优先级最高）：
   - JWT 固定 HS256、`clock_skew=0`、`iat > min_token_iat`、拿锁后取时钟校验 `exp`；工具参数无法伪造身份/切面。
   - 读侧锁序（`domain_security_state` → `strata_corpus_state`）与写侧无死锁；`before_rerank` / `before_parent_expansion` / `hold_verifier_gate` / `revalidate_before_publication` 是否覆盖全部依赖、是否有竞争窗口或连接泄漏。
   - 4A 铁律（仅显式 `history` 放行非现行正文）、Q1 受限引用整段排除（子段+父段、含 history）、Q2 `is_superseded` 退出现行集合、关系展开不泄露未授权 ID（响应、回执、模型输入）。
   - 所有错误路径是否 fail-closed 为全空 `AUTH_OR_SERVICE_ERROR`（`stamp=None`、`dependencies=()`），是否可能把基础设施故障误报为 `INSUFFICIENT_EVIDENCE`。
3. **检索与预算正确性**：多 query RRF、PG 精确字面量符号匹配、`rerank_score is None` 尾部丢弃、`>= 0.35` 阈值、按 `(D,R,parent_id)` 去重、原子预算（首段超限不跳过不截断、上限 3 段）、固定本地 Qwen3 tokenizer。
4. **测试有效性**：离线 G1 与 G3 断言是否真正证明所声称的性质（尤其 T3 一跳归因、T4、T5 预算 1762/1761、并发屏障），是否存在“恒真”断言或被 mock 掏空的测试。
5. **向后兼容**：P1.1 入库/写路径与 `authorized_at` 契约是否保持不变。

## 风险分级与反过度设计要求
- 发现按 **高风险必须修正 / 中风险建议修正 / 低风险后续注意** 三级分类，每条给出：位置（文件:行号）、问题、触发条件/影响、最小修复建议。
- **只报告在 M1 范围内真实可触发的缺陷**。不要提出属于 P1.3（FastMCP、Redis 缓存、T6、Docker）或 Stage 3（远端 LLM 客户端）的需求；不要提出分布式/多进程/高可用等超出 M1 单进程本地部署假设的加固。
- 可以在沙箱内运行离线测试、ruff、mypy 以辅助判断（`/home/melon/projects/Strata/.venv/bin/python`）。

## 输出要求
- 将审查报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/review-r1.md`
- 报告首行给出 `# 总结论：通过` 或 `# 总结论：需修正`，随后按三级列出问题。
- 完成后仅简要汇报报告路径与各级问题数量。
