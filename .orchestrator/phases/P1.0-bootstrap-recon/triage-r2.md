# Strata P1.0 · 复审意见甄别记录（Triage R2）

复审输入：`.orchestrator/phases/P1.0-bootstrap-recon/review-r2.md`（首轮 6 项全部确认闭合；新增 0 高风险、1 中风险、0 低风险）。

## 逐项判定

| 编号 | 原分级 | 判定 | 反过度设计 / 范围边界说明 |
|---|---|---|---|
| **R2-M-01** | 中风险 | **忽略（不阻塞 P1.0；转入 P1.3 / 阶段 3 缓存设计备忘）** | 属于典型的 **P1.0 阶段范围外过度细化**：<br>1. `docs/atlasrag-recon.md:107` 是面向 P1.3 才实现的 `StrataEvidenceCacheStore` 草案，且 `expand_1hop` 的非确定性分支仅在阶段 3 开启 LLM 路由后才可能触发；整个阶段 1（M1）固定 `STRATA_ENABLE_LLM_ROUTER=false`，相同请求不会产生不同的 `expand_1hop` / `rewritten_queries`。<br>2. 响应缓存究竟放在“路由前（按原始请求分键，命中可省掉 LLM 路由 Token）”还是“路由后（按实际执行的 `expand_1hop` / `rewritten_queries` 分键）”，是 P1.3 / 阶段 3 的具体设计决策，不应在 Step 0 只读勘察阶段继续加轮次空转。<br>3. 已登记为 **P1.3 设计输入备忘**：在 P1.3 设计缓存键时明确选择“路由前缓存”或“路由后缓存”；若采用路由后缓存，必将 `expand_1hop` 与 `rewritten_queries` 纳入主查询缓存键并补对应单测。 |

## 汇总
- **需阻塞修复的高/中风险**：0 项（首轮 H-01/H-02/M-01/M-02/M-03/M-04 均已由 Reviewer 复核闭合）。
- **结论**：P1.0 审查迭代收敛，**通过 Gate（G1–G4 全部满足）**，进入 GitHub 推送与用户审核闸门。
