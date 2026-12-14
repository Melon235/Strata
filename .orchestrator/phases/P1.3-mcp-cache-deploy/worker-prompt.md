# [TASK_ID: P1.3-worker] 实现 Strata P1.3：FastMCP Streamable HTTP、Redis 撤权缓存（T6）、Docker 隔离与 `AGENTS.md`

你正在离线沙箱（`network_access=false`）担任 Strata 项目的实现工程师（Worker）。请严格按照定稿设计文档完成 P1.3 的全部代码、部署配置、`AGENTS.md` 与测试实现。

## 必读文档
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/design-final.md`（权威定稿规格，**逐条落实，特别注意 §4 终审定稿强制修订覆盖前文对应规则！**）
2. `/home/melon/projects/Strata/docs/strata_design_v0_3.md`（§4, §6, §7.1 T6, §8）
3. 现有代码与 SDK/底座接口参考：
   - `/home/melon/projects/Strata/src/strata/{config,auth,models}.py`、`src/strata/adapters/atlasrag_adapter.py`、`src/strata/pipeline/{probe,service}.py`
   - `/home/melon/projects/Strata/tests/test_retrieval_integration.py`（参考 G3 独立 PG schema + 独立 Milvus collection + `urlencode(..., quote_via=quote)` + 本地 socket 探测 skip 约定）
   - `vendor/AtlasRAG/src/atlasrag/mcp/{cache,server,service}.py`、`providers/cache/{redis,keys}.py`、`runtime/cache_freshness.py`
   - 本地 `.venv` 已安装的 **`mcp==2.3.0`**（`mcp.server.mcpserver.MCPServer`、`mcp.server.context.ServerMiddleware`、`mcp.shared.exceptions.MCPError`、`mcp.types.{INVALID_PARAMS,ToolAnnotations}`、`mcp.server.transport_security.TransportSecuritySettings`）

## 核心硬约束
1. **禁止修改 `vendor/AtlasRAG`**：P1.3 零改动 vendor，完成后确认 `git -C vendor/AtlasRAG status --porcelain --untracked-files=all` 为空。
2. **锁定 `mcp>=2.3.0,<3.0.0`**：更新 `pyproject.toml` 并将 `MCPServer` 2.x 接线写实（无 `mcp.server.fastmcp` 导入）。
3. **关键安全边界逐条落地（对照 `design-final.md` §2 & §4）**：
   - **后路由缓存（闭合 `R2-M-01`）**：`query` 在 `route_query` 后查缓存，6 段键 `strata:mcp:evidence:<probe|query>:<5×64位小写hex>` 完整绑定 scope、principal/ACL、epochs+corpus_generation+target、真实 `pipeline_fingerprint(adapter.runtime)` + reranker + `adapter.evidence_profile` + 配置、以及 `rewritten_queries` + `expand_1hop` + `mode` + `display_policy`；读载荷 `split(b".", 2)` 后**先验** `sha256(write_fence)` 与绑定完整键+原始载荷的常量时间 HMAC，再按工具分型解析与校验。
   - **新鲜度 Owner（§4 P1-01 强制规则）**：`current_fence()` 在调 `recover_if_due()` 前先比对独立 `_trusted_fence`；调用 `recover_if_due()` 后**仅当** `TRUSTED` 且 `barrier.active_write_fence == live_reread == _trusted_fence` 三者全等才直接使用，其余一律本次旁路并交由节流 `barrier.enforce()` 建立全新 fence 成功后才更新 `_trusted_fence`（绝不认领 `ensure` 读回的旧值 `F0`）。
   - **防单连接池死锁与 Redis 异常边界（§4 P1-02 强制规则）**：Leader 在局部 `write_gate` 内遇 Redis 连接/超时故障仅置局部标记 `redis_io_failed = True, wrote_here = False`，**退出 `write_gate` 归还 PG 连接后再调用 `await freshness_owner.mark_bypassed()`**；捕获可旁路 `ConnectionError` 前先显式排除 `(redis.exceptions.AuthenticationError, redis.exceptions.AuthorizationError)`，绝不吞 `CancelledError` 与脚本/契约错；仅 CAS 返回 `1` 置 `wrote_here = True`，CAS 返回 `0` 确定失配抛 `McpEpochRevokedError`。
   - **共享最终交付函数 `finalize_delivery(...)`**：直调入口与外层 HTTP ASGI 严格共用顺序——PG `revalidate_before_publication(..., publication=publication)` → 非空 `expected_fence` 限时确认 `get_write_fence()` → 首次实际 `send`/返回前再次 `require_not_expired`！
   - **外层 ASGI 独占发布栈 + `MCPServer` 原始参数预检**：
     - `_StrictToolArgsMiddleware` 在 `tools/call` 前校验原始 `arguments`，失败直接 `raise MCPError(code=INVALID_PARAMS, message="Invalid tool arguments") from None`（返回 `-32602`，工具执行 0 次，不动 `_meta`）；
     - 工具体不接触外层 `AsyncExitStack`，仅通过请求专属 `ContextVar` 容器提交 `(execution, grant)`，并在交 SDK 序列化前填好本次调用 `metrics`（HIT 与 follower 未执行 verifier 记 `verifier_tokens=0`）；
     - 外层 ASGI 单次透传 `lifespan`（不二次进入 `session_manager.run()`），先鉴权（重复/缺失/无效/错域 `Authorization` 返回 HTTP `401`），委托 `max_request_body_size` 给 SDK，有界缓冲 JSON 响应体（超 `mcp_max_response_bytes` 发头前拒绝），再按清晰分支（超限 / 协议错与非 `tools/call` / 已记录全空 `AUTH_OR_SERVICE_ERROR` / 业务结果）在单任务内独占 `AsyncExitStack` 执行 `finalize_delivery` 并持 `FOR SHARE` 锁直至末次 `send` 返回（发头后中断绝不二次发头）。
   - **隔离部署与 `AGENTS.md`**：
     - `deploy/Dockerfile.dockerignore`（对应 `build: { context: .., dockerfile: deploy/Dockerfile }`）、`deploy/Dockerfile`（非 root，绝不复制 `raw/`）、`deploy/docker-compose.yml`（`strata-backend` 与 `strata-mcp-net` 均 `internal: true`，`strata-mcp` 仅挂内网零公网出口，极简无状态 `strata-ingress` 仅发布 `127.0.0.1:${STRATA_MCP_PORT:-8080}:8080` → `strata-mcp:8080`，`eval-sandbox` 与 `ingest` profiles，必填凭据无弱默认，服务态不挂 `raw/`）、`deploy/docker-compose.gpu.yml`；
     - 根目录 `AGENTS.md` 落地 4 行路径编排表、显式 `mode="history"` 限制与全部 5 类状态码（含 `AUTH_OR_SERVICE_ERROR`）。

## 交付清单
1. `pyproject.toml`
2. `src/strata/config.py`
3. `src/strata/models.py`
4. `src/strata/cache.py`
5. `src/strata/adapters/atlasrag_adapter.py`（仅暴露只读属性 `evidence_profile`）
6. `src/strata/pipeline/service.py`
7. `src/strata/mcp_server.py`
8. `deploy/Dockerfile.dockerignore`、`deploy/Dockerfile`、`deploy/docker-compose.yml`、`deploy/docker-compose.gpu.yml`
9. `AGENTS.md`
10. `tests/test_cache_and_mcp.py`（全离线 G1 单测，覆盖 `design-final.md` §3 G1 & §4 全部项，不依赖 DB/GPU/Redis/网络/HF 缓存）
11. `tests/test_e2e_revocation.py`（`@pytest.mark.integration`，完整覆盖 `design-final.md` §3 G3：T6 主流程/篡改/fence 轮换/跨真实 HTTP 双连接撤权持锁屏障/双路径发布失效 + 经真实 Streamable HTTP 端到端回归 T1–T5；使用独立 PG schema、独立 Milvus collection 与独立 Redis DB 索引如 `STRATA_TEST_REDIS_URL` 默认 `redis://127.0.0.1:16379/15` 并在 teardown 清理；沙箱无本地 socket 时优雅 skip）

## 验证与提交
1. 在沙箱内运行全部离线门禁并确保 0 失败 0 告警：
   - `/home/melon/projects/Strata/.venv/bin/python -m pytest`（包含 P1.1 + P1.2 + P1.3 全部离线单测）
   - `/home/melon/projects/Strata/.venv/bin/python -m ruff check src tests`
   - `/home/melon/projects/Strata/.venv/bin/python -m mypy src`
   - `/home/melon/projects/Strata/.venv/bin/python -m pytest --collect-only -m integration tests/test_e2e_revocation.py`
   - 确认 `git -C vendor/AtlasRAG status --porcelain --untracked-files=all` 为空。
2. 在 Strata 主仓 `main` 分支提交干净的 git commit（不要提交 `.orchestrator/` 下任何文件）。
3. 将实现报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.3-mcp-cache-deploy/worker-report.md`，包含 commit SHA、逐文件/安全边界文件:行号、离线测试/ruff/mypy 实测输出，以及供 Orchestrator 在宿主机运行 G2（Docker 配置与网络隔离）和 G3（`tests/test_e2e_revocation.py` + 甲/乙隔离 `codex exec`）的确切命令。
4. 完成后仅简要汇报报告路径、commit SHA 与测试统计。
