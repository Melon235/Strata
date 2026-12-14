# [TASK_ID: P1.3-advisor-r2] 复审 Strata P1.3 设计稿（v2）

你正在离线沙箱（`network_access=false`）担任 Strata 项目的架构顾问（Advisor）。请复审已根据 `advisor-r1.md` 全面修订的 `design-v2.md`，确认全部 3 项 P0、4 项 P1 及简化建议是否闭合可定稿为 `design-final.md`。**不要修改任何业务源码**，仅将复审报告写入指定路径。

## 必读文件
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/design-v2.md`（本次修订稿）
2. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/advisor-r1.md`（上轮意见，逐项核对）

## 复审重点
1. 核对 P0-01：外层 ASGI 单任务独占最终 `AsyncExitStack`（先有界缓冲 JSON 响应，再复核 PG 依赖、重读 fence、首次 send 前验 `exp`，持锁至末次 send 返回）、leader 局部写栈退出后交付、仅 follower `shield` 且不共享 JWT/连接/栈，是否彻底闭合取消与连接泄漏风险。
2. 核对 P0-02：`MCPServer(middleware=[_StrictToolArgsMiddleware()])` 前置校验 `tools/call` 原始 `arguments`，拒绝伪造额外字段且不动 `_meta`。
3. 核对 P0-03：三段网络隔离（`strata-backend` + `strata-mcp-net` 均为 `internal: true` + 宿主回环映射）、`deploy/.dockerignore`、无弱默认、服务态不挂 `raw/`、`ingest` 冷启动 profile、宿主容器隔离实测及甲/乙两套隔离 `CODEX_HOME` 下的真实 `codex exec` 实测（含如实记录缺 `nvidia-ctk` 宿主限制）。
4. 核对 P1-01（TRUSTED 常规 `recover_if_due` + 漂移 `enforce`）、P1-02（诚实 `wrote_here` 与 Redis 异常边界）、P1-03（真实 `pipeline_fingerprint`/reranker/profile/先验签后反序列化）、P1-04（单次 lifespan 与锁定 `mcp>=2.3.0,<3.0.0`）及 G1–G3 门禁。
5. 如全部阻塞项已闭合，请给出 **“通过，可定稿为 design-final.md”**；如仍有必须修正的残余缺口，请精简指出。

## 输出要求
- 将复审报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/advisor-r2.md`
- 完成后仅简要汇报输出路径与结论。
