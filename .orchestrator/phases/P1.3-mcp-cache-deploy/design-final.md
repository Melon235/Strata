# Strata P1.3 实施设计稿（v3）：FastMCP Streamable HTTP、Redis 撤权缓存（T6）、Docker 隔离与 Codex 联调

- **阶段**：Stage 1 / 子阶段 P1.3（M1 最终闭环：Redis 撤权缓存 + `MCPServer` Streamable HTTP + Docker 隔离部署 + `AGENTS.md` + T6 与 Codex CLI 真实调用）
- **修订说明（v2 → v3，完整闭合 `advisor-r2.md` 全部 4 项最小修订与简化建议）**：
  1. **P0-02 闭合（精确 `MCPError` 签名与完整发送分支）**：统一使用 `raise MCPError(code=INVALID_PARAMS, message="Invalid tool arguments") from None`（实证返回 JSON-RPC `-32602` 且工具执行 0 次）；外层 ASGI 明确透传中间件抛出的协议错误（`-32602`）、非 `tools/call` 响应以及已记录的全空 `AUTH_OR_SERVICE_ERROR`（不进 PG 锁），其余任何 `tools/call` 业务结果若缺失 `slot.grant` 一律丢弃缓冲包并发送安全 `AUTH_OR_SERVICE_ERROR`。
  2. **P0-03 闭合（`deploy/Dockerfile.dockerignore`、真无外网 `strata-mcp` 拓扑与诚实门禁状态）**：
     - Compose 使用 `build: { context: .., dockerfile: deploy/Dockerfile }`，排除规则文件置于 **`deploy/Dockerfile.dockerignore`**（BuildKit 自动作用于该 Dockerfile 上下文），排除 `raw/`、密钥、评测材料与 HF 凭据。
     - **`strata-mcp` 仅挂接 `internal: true` 网络**（`strata-backend` + `strata-mcp-net`），自身在内核路由层彻底无公网出口；宿主机回环访问通过极简无状态 TCP 转发代理 `strata-ingress`（仅发布 `127.0.0.1:${STRATA_MCP_PORT:-8080}:8080` → `strata-mcp:8080`，无权访问后端 DB/Milvus/Redis）实现；测试容器 `agent-sandbox` 仅挂 `strata-mcp-net`（`internal: true`），关闭 Web Search。
     - G2 按真实网络拓扑实证：宿主回环与 `agent-sandbox` 均可达 MCP、`strata-mcp` 无公网出口、`agent-sandbox` 无法直连后端或公网。G3 将“宿主机进程 `codex exec` + T6”与“Docker 隔离容器化 T6 + Codex 真调用”明确分列；若宿主机缺少 `nvidia-ctk` GPU 容器运行时，报告中**明确标记“Docker 容器化 GPU T6 待验，M1 容器化验收未闭合”**，绝不以环境备注替代通过。
  3. **P1-01 闭合（先比对独立 `_trusted_fence` 防 `recover_if_due` 误认旧值）**：在锁内维护独立 `_trusted_fence` 与 `_locally_bypassed`。每次 `current_fence()` 在调用 `barrier.recover_if_due()` **之前**先限时读取实时 Redis `live_fence`（仅对连接/超时故障置旁路，绝不吞取消或其他错误）：若 `_locally_bypassed` 或 `live_fence != _trusted_fence`（含 Redis 回滚到已轮换旧值 `F0` 恰逢恢复到期），立即本次旁路并在锁内节流调用 `barrier.enforce()` 建立全新 fence 后才更新 `_trusted_fence` 并退出旁路；仅当 `live_fence == _trusted_fence` 时调用 `recover_if_due()` 感知 PG 失效标记轮换并同步新 fence。
  4. **P1-02 闭合（直调与 HTTP 共用统一最终校验顺序）**：抽取共享 `finalize_delivery(...)`：先在 `publication` 栈内执行 `adapter.revalidate_before_publication(...)`（持 `FOR SHARE` 校验 PG 状态、代次、水位、依赖与 `exp`），再对非空 `expected_fence` 限时确认 `get_write_fence() == expected_fence`（失败或超时拒绝交付转全空 `AUTH_OR_SERVICE_ERROR`），最后在返回（直调）或首次实际 `send`（HTTP）前再次调用 `authenticator.require_not_expired(...)`！
  5. **简化对齐**：`StrataSingleFlight` 统一共享二元组 `(receipt, wrote_here)`；HTTP 指标在交 SDK 序列化前按本次调用填写（命中与 follower 未执行 verifier 均记 `verifier_tokens=0`）。

---

## 1. 交付文件清单

1. `pyproject.toml`（将 `mcp>=1.20` 锁定为 `mcp>=2.3.0,<3.0.0`）
2. `src/strata/config.py`（向后兼容扩展缓存与 MCP HTTP 服务参数）
3. `src/strata/models.py`（内部 `ProbeExecution`/`QueryExecution` 增加 `cache_status: Literal["HIT", "MISS", "BYPASSED"] = "BYPASSED"`；公开工具出参不变）
4. `src/strata/cache.py`（新增：`StrataEvidenceCacheStore` 协议、`RedisStrataEvidenceCache`、`InMemoryStrataEvidenceCache`、`StrataCacheFreshnessOwner`、`StrataSingleFlight`、严格 6 段键构造与校验）
5. `src/strata/adapters/atlasrag_adapter.py`（仅暴露只读属性 `evidence_profile`，不改 P1.1/P1.2 逻辑）
6. `src/strata/pipeline/service.py`（扩展：抽离纯回执计算步骤，可选注入 `cache_store` + `freshness_owner`，提供 `*_for_delivery` 与共用 `finalize_delivery` 的直调入口）
7. `src/strata/mcp_server.py`（新增：`MCPServer` 2.x 双只读工具、`_StrictToolArgsMiddleware` 原始参数预检、纯 ASGI 零信任认证与单任务独占 `AsyncExitStack` 持锁交付中间件、`/healthz`、`python -m strata.mcp_server` 入口）
8. `deploy/Dockerfile.dockerignore`、`deploy/Dockerfile`、`deploy/docker-compose.yml`、`deploy/docker-compose.gpu.yml`
9. `AGENTS.md`（仓库根目录，按 `v0.3` §6.3 + §4.3 落地四行路径编排、显式 `history` 限制与完整 5 态处理约定）
10. `tests/test_cache_and_mcp.py`（离线 G1 单测）
11. `tests/test_e2e_revocation.py`（宿主机真实服务 G3：T6 + 竞争 + 双路径失效 + 跨 HTTP 持锁屏障 + T1–T5 经真实 Streamable HTTP 端到端回归）

---

## 2. 模块详细设计

### 2.1 `src/strata/config.py` 扩展（向后兼容 P1.2）

- `evidence_cache_enabled: bool = True`（`STRATA_EVIDENCE_CACHE_ENABLED`）
- `evidence_cache_ttl_sec: Annotated[int, Field(ge=1, le=86400)] = 300`（`STRATA_EVIDENCE_CACHE_TTL_SEC`）
- `cache_recovery_interval_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 10.0`（`STRATA_CACHE_RECOVERY_INTERVAL_SEC`）
- `cache_redis_timeout_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 2.0`（`STRATA_CACHE_REDIS_TIMEOUT_SEC`）
- `mcp_host: Nonblank = "127.0.0.1"`（`STRATA_MCP_HOST`）
- `mcp_port: Annotated[int, Field(ge=1, le=65535)] = 8080`（`STRATA_MCP_PORT`）
- `mcp_mount_path: Nonblank = "/mcp"`（`STRATA_MCP_MOUNT_PATH`，校验以 `/` 开头且非 `/`、非 `/healthz`）
- `mcp_allowed_hosts: tuple[Nonblank, ...] = ("127.0.0.1:*", "localhost:*")`（`STRATA_MCP_ALLOWED_HOSTS`，逗号分隔）
- `mcp_allowed_origins: tuple[Nonblank, ...] = ("http://127.0.0.1:*", "http://localhost:*")`（`STRATA_MCP_ALLOWED_ORIGINS`，逗号分隔）
- `mcp_max_request_bytes: Annotated[int, Field(ge=1024, le=1_048_576)] = 65_536`
- `mcp_max_response_bytes: Annotated[int, Field(ge=1024, le=33_554_432)] = 1_048_576`
- `mcp_send_timeout_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 5.0`

### 2.2 `src/strata/cache.py` — 独立类型化缓存、新鲜度 Owner 与 Single-Flight

1. **缓存位点（闭合 `R2-M-01`）**：
   - `probe` 无路由，在 `open_read_context` 后查缓存；`query` 采用**后路由缓存**（`authenticate` → `open_read_context` → `route_query` → 查缓存），将实际执行的 `route.rewritten_queries` 与 `route.expand_1hop` 纳入 `request_digest`。
2. **专用命名空间与严格键校验**：
   - 键格式：`strata:mcp:evidence:<tool>:<d1>:<d2>:<d3>:<d4>:<d5>`，限制 `<tool> in {"probe", "query"}`，`<d1>..<d5>` 均须为 64 位小写十六进制 SHA-256 摘要且通过 `is_cache_key_component_safe`：
     - `d1`（auth scope）：`canonical_sha256([scope.effective_domains, scope.classification_ceiling.value])`
     - `d2`（principal ACL）：`canonical_sha256([scope.principal_id, scope.acl_principals])`
     - `d3`（security state & target）：`canonical_sha256({"epochs": list(ctx.epochs), "corpus_generation": ctx.corpus_generation, "target": ctx.target.model_dump(mode="json")})`
     - `d4`（semantics）：
       - `probe`：`canonical_sha256({"probe_map": probe_map.model_dump(mode="json"), "pipeline_fp": pipeline_fingerprint(adapter.runtime)})`
       - `query`：`canonical_sha256({"pipeline_fp": pipeline_fingerprint(adapter.runtime), "reranker_model_id": adapter.runtime.models.reranker_model_id, "reranker_model_revision": adapter.runtime.models.reranker_model_revision, "profile": adapter.evidence_profile.model_dump(mode="json"), "token_budget": config.token_budget, "rerank_min_score": config.rerank_min_score, "include_alternatives": config.include_alternatives, "enable_llm_router": config.enable_llm_router, "enable_llm_verifier": config.enable_llm_verifier, "llm_model": config.llm_model})`
     - `d5`（request）：
       - `probe`：`canonical_sha256({"file_paths": list(request.file_paths)})`
       - `query`：`canonical_sha256({"decision_question": request.decision_question, "symbols": list(request.symbols), "file_paths": list(request.file_paths), "mode": request.mode, "display_policy": display_policy, "rewritten_queries": list(route.rewritten_queries), "expand_1hop": route.expand_1hop})`
3. **严格分型、先验签后解析与原子 Lua CAS**：
   - `CachedProbeEntry` / `CachedQueryEntry` 仅允许非 `AUTH_OR_SERVICE_ERROR` 且 `stamp is not None` 的业务回执。
   - 进程随机 32 字节密钥（支持构造器注入便于篡改测试）；线格式：`<sha256(write_fence)>.<hmac_sha256(hmac_key, key.encode() + b"\x00" + payload_bytes)>.<payload_json>`。
   - `put_probe` / `put_query`：校验键与目标工具匹配、TTL `1..86400`、`validate_write_fence_input(write_fence)`，在 `cache_redis_timeout_sec` 限时内执行原子 Lua CAS 核对 `QUERY_WRITE_FENCE_KEY = "atlasrag:fence:query_write"`；返回 `1 → True`，`0 → False`。
   - `get_probe` / `get_query`：校验键与目标工具匹配 → 限时读取 → `data.split(b".", 2)` → **先验** `generation == sha256(write_fence)` 与常量时间 HMAC（绑定完整键+原始载荷，防跨键换包）→ 再按工具分型 `model_validate_json` → 校验内嵌 `entry.write_fence == write_fence`。任一验签/结构/类型失配丢弃载荷返回 `None`。
   - Redis 错误边界：仅将连接/超时异常（`RedisConnectionError`, `RedisTimeoutError`, `TimeoutError`, `OSError`）映射为 `DependencyUnavailableError`/`DependencyTimeoutError`；**绝不吞 `asyncio.CancelledError`、Lua 脚本错误或 `InvariantViolationError`**。
   - 同时提供语义完全等价的 `InMemoryStrataEvidenceCache` 供离线 G1 单测。
4. **运行时新鲜度 Owner（`StrataCacheFreshnessOwner` — 闭合 P1-01）**：
   - 封装 `CacheFreshnessBarrier(redis=RedisCacheProvider(redis_client), uow_factory=adapter._uow, retry_interval_seconds=config.cache_recovery_interval_sec)`，持有内部 `_owner_lock: asyncio.Lock`、独立 `_trusted_fence: str | None`、`_locally_bypassed: bool`、`_last_enforce_attempt: float`（与可注入 `clock: Callable[[], float] = monotonic`）。
   - `async def initialize() -> CacheFreshnessState`：在 `_owner_lock` 内调 `await barrier.enforce()`，成功且 `barrier.active_write_fence` 非空时设置 `_trusted_fence = barrier.active_write_fence`、`_locally_bypassed = False`，否则 `_locally_bypassed = True`。
   - `async def mark_bypassed() -> None`：在 `_owner_lock` 内置 `_locally_bypassed = True`（不清空节流记录，确保后续重建必须经 `enforce()` 建立全新 fence）。
   - `async def current_fence() -> str | None`（全程在 `_owner_lock` 内顺序裁决）：
     1. **已降级或未初始化路径**（`_locally_bypassed` 或 `_trusted_fence is None`）：若距 `_last_enforce_attempt` 已达 `recovery_interval`，执行 `await barrier.enforce()`（新建 brand-new fence，绝不调 `ensure`）；若成功变为 `TRUSTED` 且拿到非空 `active_write_fence` → 更新 `_trusted_fence`、置 `_locally_bypassed = False` 并返回 `_trusted_fence`；否则返回 `None`。
     2. **正常可信路径**（`not _locally_bypassed` 且 `_trusted_fence is not None`）：
        - **先**限时读取实时 Redis `live_fence = await asyncio.wait_for(store.get_write_fence(), timeout=redis_timeout_sec)`（仅连接/超时异常置 `_locally_bypassed = True` 并返回 `None`；其他错误及取消继续传播！）；
        - **先比对独立可信值**：若 `live_fence is None` 或 `live_fence != _trusted_fence`（含 Redis 缺失、外部漂移或回滚至旧值 `F0` 恰逢恢复到期！）→ 立即置 `_locally_bypassed = True`，在节流窗口允许时执行 `await barrier.enforce()` 建立新 fence（成功后更新 `_trusted_fence`、复位 `_locally_bypassed` 供后续请求使用），**本次请求返回 `None` 走旁路**，绝不认领旧值 `F0`！
        - 仅当 `live_fence == _trusted_fence` 时，再调用 `recovered = await barrier.recover_if_due()` 感知 PG `query_cache_invalidation_required`：
          - 若 `recovered is not None`：
            - 若 `recovered is CacheFreshnessState.TRUSTED` 且 `barrier.active_write_fence` 非空：
              - 若 `barrier.active_write_fence != _trusted_fence`（PG 标记触发的合法轮换）：验证实时 Redis 等于该新值后更新 `_trusted_fence = barrier.active_write_fence` 并返回 `_trusted_fence`；
              - 否则确认 `live_fence == barrier.active_write_fence == _trusted_fence` 返回 `_trusted_fence`。
            - 否则置 `_locally_bypassed = True` 返回 `None`。
          - 若 `recovered is None`（未到周期）：确认 `barrier.state is CacheFreshnessState.TRUSTED` 且 `barrier.active_write_fence == _trusted_fence == live_fence` 返回 `_trusted_fence`；否则置 `_locally_bypassed = True` 返回 `None`。
5. **并发 Miss 合并（`StrataSingleFlight`）**：
   - 键为 `(key, write_fence)`；leader 在当前任务执行 `compute()`，仅 follower 用 `asyncio.shield(pending)` 等待；成功、异常、取消均结算等待者并清理槽位；**统一只共享二元组 `(receipt, wrote_here: bool)`**，绝不共享 JWT、连接或发布栈。

### 2.3 `StrataService` 交付分离与共享最终校验（`src/strata/pipeline/service.py` — 闭合 P1-02）

- 抽离 `_compute_probe_receipt(ctx, request)` 与 `_compute_query_receipt(ctx, request, route)`，避免认证与发布重复执行。
- `DeliveryGrant(FrozenModel)`：`ctx: ReadContext`, `dependencies: tuple[ObservationDependency, ...]`, `expected_fence: str | None`。
- **共享最终校验函数 `finalize_delivery(...)`（直调入口与外层 HTTP ASGI 共用同一顺序！）**：
  ```python
  async def finalize_delivery(
      adapter: AtlasRagAdapter,
      authenticator: StrataAuthenticator,
      cache_store: StrataEvidenceCacheStore | None,
      grant: DeliveryGrant,
      *,
      publication: AsyncExitStack,
      redis_timeout_sec: float,
  ) -> None:
      await adapter.revalidate_before_publication(
          grant.ctx, dependencies=grant.dependencies, publication=publication
      )
      if grant.expected_fence is not None:
          if cache_store is None:
              raise McpEpochRevokedError
          try:
              live_fence = await asyncio.wait_for(
                  cache_store.get_write_fence(), timeout=redis_timeout_sec
              )
          except asyncio.CancelledError:
              raise
          except Exception as exc:
              raise McpEpochRevokedError from exc
          if live_fence != grant.expected_fence:
              raise McpEpochRevokedError
      authenticator.require_not_expired(grant.ctx.principal)
  ```
- `probe_design_constraints_for_delivery` / `query_design_context_for_delivery`：
  1. 认证 → `open_read_context` →（`query` 跑 `route_query`）。
  2. 尝试获取 `fence = await freshness_owner.current_fence()`（仅连接/超时异常旁路；其他非预期异常与取消不吞）；若为 `None` → 直接计算新回执返回 `(receipt(cache_status="BYPASSED"), DeliveryGrant(ctx, deps, expected_fence=None))`。
  3. 构造 6 段键查缓存 `get_*`（连接/超时异常置 `mark_bypassed()` 转旁路直算；验签/结构损坏返回 `None` 转 miss）。
  4. **HIT 核验**：核对 `stamp == ctx.stamp(...)`、`target_commit == ctx.target.commit_sha`、返回文档 `doc_id`/`kep_id` 全在 `dependencies` 覆盖内、以及 `active` 模式下全部证据 `is_current_at_target is True`；不符则丢弃转 miss；符合则按**本次调用**填写 `router_used`/`router_tokens`/`latency_ms` 且置 `verifier_tokens=0`，返回 `(hit_receipt(cache_status="HIT"), DeliveryGrant(ctx, cached.dependencies, expected_fence=fence))`。
  5. **MISS + Single-Flight**（共享二元组 `(receipt, wrote_here)`）：
     - Leader 计算新回执，在**局部 `AsyncExitStack`** 内进入 `adapter.revalidate_before_publication(ctx, dependencies=receipt.dependencies, publication=write_gate)` 持 `FOR SHARE` 锁期间：
       - 限时确认 `get_write_fence() == fence`（失配抛 `McpEpochRevokedError`；连接/超时置 `mark_bypassed()` 以 `wrote_here=False` 退出写栈）；
       - 执行原子 CAS `put_*`（返回 `False` 确定失配抛 `McpEpochRevokedError`；返回 `True` 置 `wrote_here=True`；连接/超时置 `mark_bypassed()` 记 `wrote_here=False` 视为写入结果未知）；
       - **立即退出局部写栈释放 PG 写门连接**，返回 `(receipt, wrote_here)`。
     - Leader 与 Follower 各自按**本次调用**填写 `metrics`（follower 未执行 verifier 记 `verifier_tokens=0`），若 `wrote_here=True` 返回 `cache_status="MISS", expected_fence=fence`；若 `wrote_here=False` 返回 `cache_status="BYPASSED", expected_fence=None`（follower 同步继承旁路）。
  6. 任何异常（含认证/授权/PG/模型/确定 fence 失配）→ 返回全空 `AUTH_OR_SERVICE_ERROR`（`dependencies=(), stamp=None, cache_status="BYPASSED"`）与 `grant=None`。
- **直调入口**（`*_with_receipt(..., publication=None)`）：调 `*_for_delivery` → 若 `grant is None` 直接返回 → 在 `publication`（无则局部 `AsyncExitStack`）内调用 `finalize_delivery(...)`（失败转全空 `AUTH_OR_SERVICE_ERROR`）→ 更新 `latency_ms` 返回！

### 2.4 `src/strata/mcp_server.py` — `MCPServer` 2.x + 原始参数预检 + 单任务独占发布锁 ASGI

1. **原始工具参数校验中间件（闭合 P0-02）**：
   - `MCPServer(name="strata-mcp", lifespan=runtime_lifespan, middleware=[_StrictToolArgsMiddleware()])`。
   - `_StrictToolArgsMiddleware` 拦截 `ctx.method == "tools/call"`（不动协议层 `_meta`）：按 `name` 取原始 `arguments` 用 `ProbeDesignConstraintsRequest` / `QueryDesignContextRequest`（`extra="forbid"`）校验，失败直接执行：
     `raise MCPError(code=INVALID_PARAMS, message="Invalid tool arguments") from None`
     （不回显原值、返回标准 `-32602`、工具体 0 次执行）。
2. **双只读工具**：
   - `probe_design_constraints` 与 `query_design_context` 均设 `ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)`、`structured_output=True`。
   - 工具体调用 `service.*_for_delivery`，在交 SDK 序列化前补写本次 `latency_ms`，将 `(tool_name, execution, grant)` 写入请求专属 `_DeliverySlot`（`ContextVar`），返回 `execution.response`。
3. **外层纯 ASGI 零信任中间件（`StrataMcpAsgiApp` — 闭合 P0-01 & P1-04）**：
   - `lifespan`：**仅原样透传一次**至 `inner_app`（绝不重复进入 `session_manager.run()`）。
   - `GET /healthz`：无需鉴权，返回 `200 {"status": "ok", "service": "strata-mcp"}`（附安全头）。
   - `/mcp` 路径：
     1. 认证头校验：拒绝重复 `Authorization` 头；缺失或 `authenticate` / `resolve_scope` 失败 → HTTP `401`（附 `WWW-Authenticate: Bearer`, `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`），不触达 `MCPServer`。
     2. 请求体上限 64KB 委托给 `MCPServer.streamable_http_app(..., json_response=True, stateless_http=True, max_request_body_size=config.mcp_max_request_bytes, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=list(config.mcp_allowed_hosts), allowed_origins=list(config.mcp_allowed_origins)))`。
     3. **有界缓冲 + 单任务独占最终发布锁交付**：
        - 拦截内层 `send` 缓冲响应头与响应体，累计字节数超 `config.mcp_max_response_bytes` 时标记 `overflow=True` 停止收集（发头前拦截）。
        - 内层 `inner_app` 完成后，在**外层当前唯一任务**内按清晰分支交付：
          - **分支 A（响应体超限）**：发安全 HTTP `500` JSON-RPC 错误（绝不二次发头）。
          - **分支 B（非 `tools/call` 或中间件预检协议错误 `-32602` 或非 200 HTTP 错误，即 `not slot.called`）**：附安全头在 `mcp_send_timeout_sec` 内原样发送缓冲响应。
          - **分支 C（`slot.called` 且已记录全空 `AUTH_OR_SERVICE_ERROR`，`slot.grant is None`）**：无需 PG 锁，附安全头在 `mcp_send_timeout_sec` 内发送该安全错误响应。
          - **分支 D（`slot.called` 且业务结果非错误）**：
            - 若缺失 `slot.grant` → 丢弃缓冲包，构造安全 `AUTH_OR_SERVICE_ERROR` JSON-RPC 工具响应发回；
            - 否则开启**外层独占 `async with AsyncExitStack() as publication:`**，调用共享 `finalize_delivery(adapter, authenticator, cache_store, slot.grant, publication=publication, redis_timeout_sec=config.cache_redis_timeout_sec)`（含 PG `FOR SHARE` 锁、依赖与水位复核、非空 `expected_fence` 限时确认及首次 `send` 前二次 `require_not_expired`）：
              - 复核失败 → 退出 `publication`、丢弃缓冲包，发送安全 `AUTH_OR_SERVICE_ERROR` JSON-RPC 工具响应；
              - 复核通过 → 在 `asyncio.timeout(config.mcp_send_timeout_sec)` 内发送完整缓冲头（附加 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff`）与响应体，**持 `FOR SHARE` 锁直至末次 `send` 返回**；已发头后遇超时/断连直接结束并退栈释放连接，绝不二次发头！

### 2.5 隔离部署（`deploy/`）与 `AGENTS.md`（闭合 P0-03）

- `deploy/Dockerfile.dockerignore`（匹配 `build: { context: .., dockerfile: deploy/Dockerfile }`）：排除 `data/snapshots/raw/`、`data/snapshots/materialized/`、`.env*`、`.orchestrator/`、`.venv/`、`.git/`、`tests/`、密钥、评测材料与 HF 凭据。
- `deploy/Dockerfile`：基于 `python:3.11-slim`，仅复制运行必需文件（`pyproject.toml`、`src/`、`vendor/AtlasRAG/`、`data/snapshots/manifest.json`、`data/probe_map.yaml`），非 root 用户 `strata` 运行 `python -m strata.mcp_server`，`HF_HUB_OFFLINE=1`。
- `deploy/docker-compose.yml`（三段真隔离，**`strata-mcp` 本身零公网出口**）：
  - `strata-backend`（`internal: true`）：`postgres`、`redis`、`etcd`、`minio`、`milvus`、`strata-mcp`；
  - `strata-mcp-net`（`internal: true`）：`strata-mcp`、`strata-ingress`、可选 `agent-sandbox`（`profiles: ["eval-sandbox"]`，关闭 Web Search，仅可达 `http://strata-mcp:8080/mcp`，无法直连后端 DB/Milvus/Redis 或公网）；
  - `strata-host-edge`：仅挂极简无状态 TCP 转发代理 `strata-ingress`（如 `alpine/socat`，发布 `127.0.0.1:${STRATA_MCP_PORT:-8080}:8080` 仅转发至 `strata-mcp:8080`，无权接触后端数据库、无语料、无密钥）；
  - 必填凭据（无弱默认）：`STRATA_JWT_SECRET:?`、`POSTGRES_PASSWORD:?`、`MINIO_ROOT_USER:?`、`MINIO_ROOT_PASSWORD:?`；
  - `strata-mcp` 绑定 `STRATA_MCP_HOST=0.0.0.0`、`STRATA_MCP_PORT=8080`、`STRATA_MCP_ALLOWED_HOSTS=127.0.0.1:*,localhost:*,strata-mcp:*`、`STRATA_MCP_ALLOWED_ORIGINS=http://127.0.0.1:*,http://localhost:*,http://strata-mcp:*`，后端使用服务名 `postgres:5432`、`milvus:19530`、`redis:6379`；仅 `:ro` 挂载 `manifest.json`、`probe_map.yaml` 及所需 Qwen3/BGE 快照与 blobs（绝不挂 `raw/`）；
  - 冷启动 `ingest` profile（`strata-ingest`，`profiles: ["ingest"]`，仅该一次性任务挂冻结子集 `:ro`）：顺序完成 Alembic 迁移、冻结子集入库与 ACL 初始化；
  - 配套 `deploy/docker-compose.gpu.yml`（声明 NVIDIA GPU 设备透传供含 `nvidia-ctk` 宿主叠加使用）。
- `AGENTS.md`：仓库根目录按 `v0.3` §6.3 + §4.3 落地 4 行路径编排表、显式 `mode="history"` 限制与全部 5 类状态码（含 `AUTH_OR_SERVICE_ERROR`）。

---

## 3. 验收门禁与测试矩阵

1. **G1 离线单元测试（`tests/test_cache_and_mcp.py` + 既有 101 项）**：
   - 键与载荷：6 段格式（`<probe|query>` + 5×64-hex）、跨工具拒绝、跨键换包拒绝、双用户/跨切面/跨 epoch/跨 generation/跨 `mode`/跨 `expand_1hop` 与 `rewritten_queries`（`R2-M-01`）/跨 reranker 与 profile 均不串键；负结果依赖完整入封装；`AUTH_OR_SERVICE_ERROR` 绝不入缓存；
   - 新鲜度与竞态：HMAC 篡改与损坏载荷重算；CAS 返回 0 拒绝交付；`TRUSTED` 态运行中置 PG 失效标记经 `recover_if_due` 轮换；**“Redis 回滚至旧值 `F0` 恰逢恢复到期”绝不认领 `F0`**；**“标记 `mark_bypassed` 后未重建”绝不复用旧值**；CAS 后 fence 轮换拒绝交付；延迟读 fence 期间 JWT 过期（覆盖 HIT 与已写 MISS）均拒绝交付；写入连接/超时异常允许本次新算 `BYPASSED` 且 follower 继承 `BYPASSED` 并各自独立验权；同键并发不同 `exp` 各自独立裁决；
   - 真实 `MCPServer` 2.x + ASGI：两工具 `readOnlyHint: true`；原始参数预检对两工具伪造字段返回 JSON-RPC **`-32602`** 且工具执行 **0 次**（合法调用各执行 1 次返回 `text` + `structuredContent`）；`Authorization` 缺失/无效/重复/错域返回 HTTP `401`；超 64KB 返回 `413`；分块响应超限发头前拒绝、发头后异常中断不二次发头；**取锁中取消、发送中取消**实测断言结束时锁持有数 0、无迟到注册、无悬挂 single-flight 槽位、无重复响应头；`GET /healthz` 返回 `200`；单次 lifespan 启停干净。
   - `ruff check src tests`、`mypy src` 0 告警；`git -C vendor/AtlasRAG status` clean。
2. **G2 Docker 隔离校验与 `AGENTS.md` 核验**：
   - 占位凭据运行 `docker compose -f deploy/docker-compose.yml config -q` 与叠加 `deploy/docker-compose.gpu.yml` 校验；缺凭据报错；
   - 核验 `deploy/Dockerfile.dockerignore` 覆盖 `build.context: ..`；
   - 宿主机按实际三段网络接线实测：宿主回环与 `agent-sandbox` 均可达 MCP 端口、**`strata-mcp` 所在内网无公网出口**、`agent-sandbox` 无法直连后端 DB/Milvus/Redis 或公网；
   - 核对 `AGENTS.md` 四行编排、显式 `history` 限制及完整 5 类状态码。
3. **G3 宿主机真机端到端（`tests/test_e2e_revocation.py`）+ Codex CLI 真实调用**：
   - 真实 Postgres 17.8 + Milvus 2.6.20 + Redis 8.2.10 + CUDA Qwen3 + CUDA BGE + 真实 `uvicorn` Streamable HTTP（`127.0.0.1`）：
   - **T6 主流程**：甲查询 3329+3939 写 Redis（`MISS`）→ 重复同题命中（`HIT`，断言 0 次 embedding/Milvus/BGE，公开响应无缓存字段）→ `set_kep_acl("KEP-3939", ...)` 撤权（触发实际触发器 `20261207_0003` 推进 `domain_epoch` 与 `min_token_iat`）→ ① 甲、乙旧 JWT 均拒返回 `AUTH_OR_SERVICE_ERROR`；② 甲续签新 JWT 重查不再返回 3939，`text` 与 `structuredContent` 均零 `"3939"`；③ 乙续签新 JWT 仅见 3329 零泄漏；
   - **T6 竞争与双路径失效**：① Redis 载荷篡改丢弃重算；② `CacheFreshnessBarrier` 轮换 fence 即时失效；③ **跨真实 HTTP 双连接持锁屏障**（撤权先提交不交付旧结果；HTTP 发送先持锁则并发撤权阻塞至末次 `send` 返回，发送异常后连接池归还恢复）；④ 同物理版本新观察推进 `corpus_generation` + 真实新物理版本置 `query_cache_invalidation_required` 轮换 fence；
   - **经真实 Streamable HTTP 回归 T1–T5**：T1 甲乙探针、T2 KEP-3329 冻结 `blob_sha` & `L1354–1535`、T3 甲一跳命中 3939 且乙零关联泄漏、T4 9901 `active` 拦截 vs `history` 表格+Note、T5 预算 1762 完整 vs 1761 空结果 + 真实无关题、非法 Bearer 返回 HTTP `401`、伪造额外参数返回 `-32602`；
   - **Codex CLI 实测分列**：
     - **宿主进程 + 隔离甲/乙 `CODEX_HOME`**：`codex mcp list` / `codex mcp get strata` + 真实 **`codex exec`**（禁用 Web Search），留存脱敏日志并断言命中 `KEP-3329` 冻结 `blob_sha` 与 `L1354–1535` 及双用户权限差异；
     - **Docker 容器化 GPU T6 + 容器隔离 Codex**：明确要求在具备 `nvidia-ctk` 的宿主上运行；若本宿主机缺少 `nvidia-ctk`，验收结论中**如实标记“Docker 容器化 GPU T6 待验，完整容器化 M1 尚未闭合”**，不冒充已通过。

---

## 4. 终审定稿强制修订（源自 `advisor-r3.md`，实现时覆盖前文对应小节）

1. **P1-01 最终规则（覆盖 §2.2 第 4 条第 2 步 `recover_if_due` 分支）**：
   - 调用 `recovered = await barrier.recover_if_due()` 之后，**仅当** `barrier.state is CacheFreshnessState.TRUSTED` 且 `barrier.active_write_fence == live_reread == _trusted_fence`（三者严格相等）时直接返回 `_trusted_fence`；
   - **其他任何情形**（包括 `barrier.active_write_fence != _trusted_fence`、缺失或非 `TRUSTED`）一律对**本次请求返回 `None` 走旁路**，并将 `_locally_bypassed = True`，交由节流的显式 `await barrier.enforce()` 建立全新 fence 成功后才更新 `_trusted_fence` 并退出旁路（绝不认领 `ensure` 在恢复期间读回的旧值 `F0`）。
   - G1 新增用例：在首次读取 `F1` 与 `recover_if_due()` 内部 `ensure` 之间将 Redis 回滚至 `F0`，断言 `current_fence()` 绝不返回 `F0`。

2. **P1-02 最终规则（覆盖 §2.2 第 3 条异常分类与 §2.3 第 5 步写栈清理顺序）**：
   - **严禁持 PG 连接等 `_owner_lock`（防单连接池死锁）**：Leader 在局部 `write_gate`（持 PG `FOR SHARE` 锁）内若遇 Redis 网络/超时故障，仅置局部标记 `redis_io_failed = True, wrote_here = False`，**退出 `write_gate` 归还 PG 连接之后**再调用 `await freshness_owner.mark_bypassed()`，随后结算共享二元组 `(receipt, wrote_here)`。G1 新增单连接池并发测试实证无死锁。
   - **排除 Redis 认证/授权异常**：在 `src/strata/cache.py` 捕获可旁路的 `redis.exceptions.ConnectionError` / `TimeoutError` 前，先显式排除 `(redis.exceptions.AuthenticationError, redis.exceptions.AuthorizationError)`（两者均继承自 `ConnectionError`），确保错误 Redis 凭据不静默旁路。

3. **容器组 G3 断言补齐**：容器化测试组（具备 `nvidia-ctk` 运行时后）同样核对 `KEP-3329` 冻结 `blob_sha` 与 `L1354–1535`。
