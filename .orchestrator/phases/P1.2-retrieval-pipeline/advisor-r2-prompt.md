# [TASK_ID: P1.2-advisor-r2] 复审 Strata P1.2 设计稿（v2）

你正在离线沙箱（`network_access=false`）担任 Strata 项目的架构顾问（Advisor）。请复审已根据 `advisor-r1.md` 全面修订的 `design-v2.md`，确认是否收敛可定稿为 `design-final.md`。**不要修改任何业务源码**，仅将复审报告写入指定路径。

## 必读文件
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/design-v2.md`（本次修订稿）
2. `/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/advisor-r1.md`（上轮意见，逐项核对是否全部闭合）

## 复审重点
1. 核对 Q1（方案 B 子段+父段受限引用整段排除）、Q2（`is_superseded` 退出探针/直接/一跳现行集合 + 链追踪终止）、Q3（统一评分/阈值/排序 + `RankedParentEvidence`）、Q4（`corpus_generation` + 路径仅提示）、Q5（显式 `principal_id` + 服务门面）是否完全闭合。
2. 核对 P0 授权事务固定锁序（`domain_security_state FOR SHARE` → `strata_corpus_state FOR SHARE` 与写侧 `_publish`/`set_kep_acl` 无死锁）、`before_verifier` 与 `publication: AsyncExitStack` 持锁边界、以及负结果 `ExecutionReceipt.dependencies` 交接设计是否还有遗漏。
3. 核对 P1 多查询 RRF 合并、精确符号字面量匹配、严格 2 段冲突摘录校验、完整错误边界映射、以及 T3 真实+受控一跳归因测试是否清晰无歧义。
4. 若所有阻塞点均已闭合，直接给出 **“通过，可定稿为 design-final.md”**；如仍有必须修正的残余缺陷，请精简指出。

## 输出要求
- 将复审报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/advisor-r2.md`
- 完成后仅简要汇报输出路径与结论。
