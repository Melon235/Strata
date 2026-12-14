# [TASK_ID: P1.3-advisor-r1] 评审 Strata P1.3 设计稿（v1）：FastMCP Streamable HTTP、Redis 撤权缓存（T6）与 Docker 隔离

你正在离线沙箱（`network_access=false`）担任 Strata 项目的架构顾问（Advisor）。请严格审阅 P1.3 设计稿并输出简洁、可落地的架构评审报告。**不要修改任何业务源码**，仅将报告写入指定路径。

## 必读文件
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/design-v1.md`（本次待评审设计稿）
2. `/home/melon/projects/Strata/docs/strata_design_v0_3.md`（§4, §6, §7.1 T6, §8）
3. `/home/melon/projects/Strata/docs/atlasrag-recon.md`（§6, §7, §8, §9, §10）
4. `/home/melon/projects/Strata/.orchestrator/phases/P1.0-bootstrap-recon/triage-r2.md`（`R2-M-01` 缓存设计备忘）
5. 按需核对已落地代码与本地已安装 SDK：
   - `/home/melon/projects/Strata/src/strata/pipeline/service.py`、`src/strata/adapters/atlasrag_adapter.py`、`src/strata/auth.py`、`src/strata/config.py`
   - `/home/melon/projects/Strata/vendor/AtlasRAG/src/atlasrag/mcp/{cache,server,service}.py`、`providers/cache/{redis,keys}.py`、`runtime/cache_freshness.py`
   - 本地 `.venv` 中已安装的 `mcp==2.3.0`（`mcp.server.mcpserver.MCPServer`、`mcp.server.streamable_http_manager.StreamableHTTPSessionManager`）以实证确认 Q2 与 Q4！

## 评审重点
1. 逐一回答 `design-v1.md` §5 的 5 个重点问题（Q1–Q5），给出明确结论与源码实证依据（尤其 Q2 的 `MCPServer` 2.x 跨任务 `AsyncExitStack` 生命周期与 Q4 的 `MCPServer` 额外字段处理）。
2. 检查 Redis 缓存与撤权闭环是否存在竞争窗口、缓存污染、single-flight 共享错位、HMAC/fence 校验盲区或连接/锁泄漏。
3. 检查 `StrataMcpAsgiApp`、`deploy/docker-compose.yml`（安全边界、无弱默认、防泄题）与 `AGENTS.md` 是否完整对齐 `v0.3`。
4. **严格反过度设计**：指出 M1 单进程范围内可简化的部分，不引入 Stage 3 或多节点集群复杂度。

## 输出要求
- 将评审报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/advisor-r1.md`
- 报告包含：总体结论（通过 / 修订后再审）、Q1–Q5 明确建议、必须修正的设计缺口（如有）、可简化的过度设计点（如有）、确认的门禁清单。
- 完成后仅简要汇报输出路径与核心结论。
