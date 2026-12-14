# [TASK_ID: P1.3-review-r1] 审查 Strata P1.3：FastMCP Streamable HTTP、Redis 撤权缓存（T6）、Docker 隔离与 `AGENTS.md`

你正在离线沙箱（`network_access=false`）担任 Strata 项目的代码审查员（Reviewer）。请对 P1.3 实现及宿主机实测日志做严格的阶段审查。**不要修改任何业务源码或提交 git**，仅将审查报告写入指定路径。

## 审查对象
- Strata 提交 `ded75b4..530e8ec`（包含 `8378495` 主实现与 `530e8ec` G3 断言修正）
- `vendor/AtlasRAG` 应为零改动（`strata/m1@ddaddf0`）

## 必读文档与宿主实测日志
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/design-final.md`（权威定稿规格，重点含 §4 终审定稿强制修订）
2. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/worker-report.md` 与 `worker-fix-g3.md`
3. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/g2-docker-isolation.log`（宿主机真实 Docker 三段网络隔离实测日志）
4. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/g3-e2e-r1.log`（10 passed + 1 failure on line 507）与 `g3-e2e-r2-t6marker.log`（`530e8ec` 修复后定向复跑 1 passed）
5. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/g3-codex-live.log`（宿主机真机 `strata.mcp_server` + 甲/乙隔离 `codex mcp list/get` 与真实 `codex exec` 工具调用实测日志）
6. `/home/melon/projects/Strata/docs/strata_design_v0_3.md`（§4, §6, §7.1 T6, §8）

## 审查重点
1. **缓存与撤权闭环（`src/strata/cache.py`, `src/strata/pipeline/service.py`）**：
   - 后路由缓存分键（闭合 `R2-M-01`）：6 段严格格式、绑定全部权限/切面/代次/指纹/reranker/profile/路由决策维度；
   - 载荷先验签（`sha256(write_fence)` + 常量时间 HMAC 绑定完整键与原始载荷）后按工具分型反序列化；损坏/跨键换包丢弃重算；`AUTH_OR_SERVICE_ERROR` 绝不入缓存；
   - 新鲜度 Owner（`design-final.md` §4 P1-01）：先比对独立 `_trusted_fence`，`recover_if_due()` 后严格要求三方相等，防止旧 fence 回滚被 `ensure` 误认领；
   - 防单连接池死锁与 Redis 异常分类（`design-final.md` §4 P1-02）：leader 退写栈释放 PG 连接后再 `mark_bypassed()`；显式排除 Redis `AuthenticationError`/`AuthorizationError`；绝不吞 `CancelledError` 或脚本/契约错；仅 CAS=1 置 `wrote_here=True`，CAS=0 确定失配 fail-closed；
   - `finalize_delivery` 统一顺序（PG `FOR SHARE` 复核 → 非空 `expected_fence` 限时确认 → 首次 `send`/返回前再验 `exp`）与 single-flight 仅共享二元组 `(receipt, wrote_here)`、各调用者独立验权与独立计指标。
2. **`MCPServer` 2.x 与零信任 ASGI（`src/strata/mcp_server.py`）**：
   - `_StrictToolArgsMiddleware` 在 `tools/call` 前严格校验原始 `arguments` 并抛 `MCPError(code=INVALID_PARAMS, message="Invalid tool arguments")`（返回 `-32602`，工具执行 0 次，不动 `_meta`）；
   - 双只读工具注解 `readOnlyHint: true` 与结构化输出；
   - 外层 ASGI 单次透传 `lifespan`；先严格鉴权（缺失/无效/重复/错域 `Authorization` 返 `401`）；请求体限额委托 SDK；响应体有界缓冲、发头前拦截超限、发头后异常中断不二次发头；单任务独占 `AsyncExitStack` 持锁直到末次 `send` 返回；协议错与全空 `AUTH_OR_SERVICE_ERROR` 分流准确、缺 grant 业务结果拒发。
3. **隔离部署与 `AGENTS.md`（`deploy/`, `AGENTS.md`, `pyproject.toml`）**：
   - `deploy/Dockerfile.dockerignore`、`Dockerfile`（无 `raw/`、非 root）、`docker-compose.yml`（三段真隔离、`strata-mcp` 仅挂内网、必填凭据无弱默认、`ingest` 与 `eval-sandbox` profiles）、`docker-compose.gpu.yml`；
   - `AGENTS.md` 四行编排、显式 `history` 限制与完整 5 类状态码；
   - `pyproject.toml` 锁定 `mcp>=2.3.0,<3.0.0`。
4. **测试有效性与诚实边界**：
   - 核查离线 `tests/test_cache_and_mcp.py` 与宿主 `tests/test_e2e_revocation.py` 断言是否扎实、是否存在恒真或绕过核心逻辑的测试；
   - 确认宿主机缺少 `nvidia-ctk` 导致“Docker 容器化 GPU T6 仍待验”已如实反映而非掩盖（该环境限制不作为代码缺陷阻断本阶段代码审查，但需确认在文档/报告中口径诚实）。

## 风险分级与反过度设计要求
- 发现按 **高风险必须修正 / 中风险建议修正 / 低风险后续注意** 三级分类，每条给出：位置（文件:行号）、问题、触发条件/影响、最小修复建议。
- **只报告在 M1 单进程本地部署范围内真实可触发的缺陷**，不要提出 Stage 3（远端 LLM 客户端/全量 KEP）或多节点分布式需求。
- 可在沙箱内独立运行离线 `pytest` / `ruff` / `mypy` 与 `docker compose config` 辅助判断（`/home/melon/projects/Strata/.venv/bin/python`）。

## 输出要求
- 将审查报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/review-r1.md`
- 报告首行给出 `# 总结论：通过` 或 `# 总结论：需修正`。
- 完成后仅简要汇报报告路径与各级问题数量。
