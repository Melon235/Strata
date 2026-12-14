# [TASK_ID: P1.2-advisor-r3] 终审 Strata P1.2 设计稿（v3）

你正在离线沙箱（`network_access=false`）担任 Strata 项目的架构顾问（Advisor）。这是 P1.2 设计讨论的第 3 轮（终轮），请快速核对 `design-v3.md` 是否已闭合 `advisor-r2.md` 中的 P0 与 5 项 P1 修订，并给出最终结论。**不要修改任何业务源码**，仅将复审报告写入指定路径。

## 必读文件
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/design-v3.md`
2. `/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/advisor-r2.md`

## 核对清单
1. P0：`hold_verifier_gate` 异步上下文锁覆盖 verifier 正文派发与限时等待，取消/超时释放锁，并含双连接屏障测试。
2. P1：所有提前返回业务路径共享 `publication`；Q1 引用放行依赖（已授权目标观察）入回执，被剔除未授权目标 ID 不入回执；仅可缓存状态带 `stamp`，`AUTH_OR_SERVICE_ERROR` 的 `stamp=None`。
3. P1：`enable_llm_verifier=True` 缺失 client 返回全空 `AUTH_OR_SERVICE_ERROR`；模型只收已选父段 ID 与必要正文；冲突摘要由服务端用校验摘录与仅指向两份已选父段的冲突点构造。
4. P1：`EvidenceItem.is_current_at_target` 在 `history` 中显式标注旧件适用状态（不泄露替代 ID/原因）；`is_active_kep` 显式处理解析为 `None` 的情况。
5. P1：M1 固定 `jwt_clock_skew_sec = 0`。
6. P1：T3 真实默认组与受控开关组断言对齐。

## 输出要求
- 将终审报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/advisor-r3.md`
- 完成后仅简要汇报输出路径与结论（通过可定稿 / 残余注意事项）。
