# [TASK_ID: P1.3-advisor-r3] 终审 Strata P1.3 设计稿（v3）

你正在离线沙箱（`network_access=false`）担任 Strata 项目的架构顾问（Advisor）。这是 P1.3 设计评审第 3 轮（终轮），请快速核对 `design-v3.md` 是否已完整闭合 `advisor-r2.md` 中的 4 项最小修订（P0-02、P0-03、P1-01、P1-02）及简化建议，并给出最终结论。**不要修改任何业务源码**，仅将终审报告写入指定路径。

## 必读文件
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/design-v3.md`
2. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/advisor-r2.md`

## 核对清单
1. **P0-02**：`raise MCPError(code=INVALID_PARAMS, message="Invalid tool arguments") from None`；外层 ASGI 清晰分流协议错误、已记录的全空 `AUTH_OR_SERVICE_ERROR`（不进 PG 锁）与缺 grant 拒发分支。
2. **P0-03**：`deploy/Dockerfile.dockerignore` 配 `build: { context: .., dockerfile: deploy/Dockerfile }`；`strata-mcp` 仅挂 `internal: true` 网络（`strata-backend` + `strata-mcp-net`）无公网出口，宿主经无状态 TCP 代理 `strata-ingress` 仅映射 `127.0.0.1:8080`；G2 实测网络隔离，G3 分列宿主真机 `codex exec` 与容器化 GPU T6（缺 `nvidia-ctk` 时明确标待验、不冒充完整容器化 M1 已通过）。
3. **P1-01**：`current_fence()` 在调用 `recover_if_due()` 前先比对独立 `_trusted_fence`，回滚旧值 `F0` 恰逢恢复到期时绝不认领 `F0`，先旁路并节流执行 `barrier.enforce()` 建立新 fence 后才恢复；`mark_bypassed()` 后未重建不复用旧值。
4. **P1-02**：直调与 HTTP 共用 `finalize_delivery(...)`（PG 锁+校验 → 非空 `expected_fence` 限时确认 → 首次 `send`/返回前二次 `require_not_expired`）；只对连接/超时故障旁路，不吞取消及其他错误；共享二元组 `(receipt, wrote_here)` 与本次指标口径一致。

## 输出要求
- 将终审报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/advisor-r3.md`
- 完成后仅简要汇报输出路径与结论（通过可定稿 / 残余注意事项）。
