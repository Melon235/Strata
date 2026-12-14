# Strata P1.3 实施设计稿（v2）：FastMCP Streamable HTTP、Redis 撤权缓存（T6）、Docker 隔离与 Codex 联调

- **阶段**：Stage 1 / 子阶段 P1.3（M1 最终闭环：Redis 撤权缓存 + `MCPServer` Streamable HTTP + Docker 隔离部署 + `AGENTS.md` + T6 与 Codex CLI 真实调用）
- **修订说明（v1 → v2，完整闭合 `advisor-r1.md` 3 项 P0、4 项 P1 与全部简化建议）**：
  1. **P0-01（外层 ASGI 独占最终发布锁，彻底消除跨任务取消竞态）**：不再将 `AsyncExitStack` 传入 `MCPServer` 子任务；leader 仅在局部栈内持锁执行 PG 复核与 Redis CAS 并立即退出写栈（避免排队等待双连接）；工具协程只将本次 `DeliveryGrant`（`ctx`, `dependencies`, `expected_fence`, `cache_status`）写入请求专属 `ContextVar` 容器；外层 ASGI 在同一任务内有界缓冲 JSON 响应头与完整响应体，然后**独占** `AsyncExitStack` 复核 PG 依赖、适用时重读 `write_fence`、首个实际 `send` 前再验 `exp`，并持 `FOR SHARE` 锁到末次 `send` 返回（失败则丢弃缓冲包发安全错误，超时/断连/取消均在同一任务安全退栈还连接）。
  2. **P0-02（`MCPServer` 中间件前置校验原始工具参数）**：利用 `MCPServer(middleware=[...])`（`mcp.server.context.ServerMiddleware`）在 `tools/call` 的 `call_next` 之前，按工具名对原始 `ctx.params["arguments"]` 严格执行 `ProbeDesignConstraintsRequest` / `QueryDesignContextRequest`（`extra="forbid"`）校验，失败抛 `MCPError(code=INVALID_PARAMS, message="Invalid tool arguments")`（不回显伪造原值、不动 `_meta`，工具体 0 次执行）。
  3. **P0-03（Docker 真隔离与 Codex 真调用硬门禁）**：
     - 明确双隔离网拓扑：`strata-backend`（`internal: true`，仅后端与 `strata-mcp`）+ `strata-mcp-net`（`internal: true`，隔离测试容器 `agent-sandbox` 仅能访问 `http://strata-mcp:8080/mcp`，实测公网出口与直连 PG/Milvus/Redis 均被拒）；`strata-mcp` 容器内监听 `0.0.0.0:8080`、通过环境变量配精确 `allowed_hosts`（默认 `127.0.0.1:*,localhost:*`，Compose 内附加 `strata-mcp:*`）、强制覆写后端服务名、必须提供 `STRATA_JWT_SECRET`/`POSTGRES_PASSWORD`/`MINIO_ROOT_USER`/`MINIO_ROOT_PASSWORD`（无弱默认）、新增 `deploy/.dockerignore` 排除 `raw/`/密钥/评测材料/HF 凭据、服务态不挂 `raw/`（仅只读挂载 `manifest.json`/`probe_map.yaml` 与指定模型快照+blobs）、并提供 `ingest` profile 覆盖空卷迁移+冻结子集入库+ACL 初始化。
     - Codex 真调用门禁：宿主机真机服务上使用甲、乙两套隔离 `CODEX_HOME` 与独立 JWT，执行 `codex mcp list/get` **及真实 `codex exec` 工具调用**，留存脱敏日志并断言命中 `KEP-3329` 冻结 `blob_sha` 与 `L1354–1535` 及双用户隔离；同时如实标记“具备 `nvidia-ctk` 的容器 GPU 运行时内跑通容器化 T6”为宿主环境限制项（本机仅 `runc`）。
  4. **P1-01（TRUSTED 态周期恢复与漂移强轮换）**：`StrataCacheFreshnessOwner` 常规请求入口调用自带锁与节流的 `barrier.recover_if_due()`，再检查 `barrier.state` 与实时 Redis `write_fence`；缺失或漂移时立即旁路并按节流执行 `barrier.enforce()` 建立新 fence（绝不认领漂移旧值）。
  5. **P1-02（诚实 `wrote_here` 与 Redis 异常边界）**：仅 CAS 返回 `1` 时置 `wrote_here=True`；CAS 返回 `0` 或 fence 变化一律 fail-closed 抛 `McpEpochRevokedError`；Redis 连接/超时类异常仅允许本次新算且通过独立 PG 复核的结果 `BYPASSED`（跟随者继承 `BYPASSED` 且各自独立复核），不吞取消与脚本/契约错误。
  6. **P1-03（真实键分量与严格先验签后反序列化）**：使用真实 `pipeline_fingerprint(adapter.runtime)`、`canonical_sha256(probe_map.model_dump(mode="json"))`，将 reranker 模型/revision 与实际 `LocalEvidenceProfile` 纳入 `query` `semantics_digest`；严格校验 `strata:mcp:evidence:<probe|query>:<5×64位小写hex>`；读载荷 `split(b".", 2)` 后先核对 `sha256(write_fence)` 与绑定完整键+原始载荷的常量时间 HMAC，再按工具分型反序列化，核验内外 `write_fence`、`stamp`、`target`、返回文档依赖覆盖及 `active` 4A 规则。
  7. **P1-04（单次 lifespan 与锁定 `mcp>=2.3.0,<3.0.0`）**：`MCPServer` 2.x 的 `streamable_http_app` 内部已绑定 `session_manager.run()`，外层 ASGI 仅原样透传一次 `lifespan`（外部资源由 `MCPServer(lifespan=...)` 统一开关）；`pyproject.toml` 锁定 `mcp>=2.3.0,<3.0.0`。
  8. **简化**：请求体 64KB 上限直接委托 SDK `max_request_body_size`；`service.py` 抽离纯回执计算避免重复鉴权与发布；`AGENTS.md` 补齐第五态 `AUTH_OR_SERVICE_ERROR`。

---

## 1. 交付文件清单

1. `pyproject.toml`（将 `mcp>=1.20` 锁定为 `mcp>=2.3.0,<3.0.0`）
2. `src/strata/config.py`（向后兼容扩展缓存与 MCP HTTP 服务参数）
3. `src/strata/models.py`（内部 `ProbeExecution`/`QueryExecution` 增加 `cache_status: Literal["HIT", "MISS", "BYPASSED"] = "BYPASSED"`；公开工具出参不变）
4. `src/strata/cache.py`（新增：`StrataEvidenceCacheStore` 协议、`RedisStrataEvidenceCache`、`InMemoryStrataEvidenceCache`、`StrataCacheFreshnessOwner`、`StrataSingleFlight`、严格 6 段键构造与校验）
5. `src/strata/pipeline/service.py`（扩展：抽离纯回执计算步骤，可选注入 `cache_store` + `freshness_owner`，提供直调入口与面向外层 ASGI 的 `*_for_delivery` 入口，返回 `(execution, DeliveryGrant | None)`）
6. `src/strata/mcp_server.py`（新增：`MCPServer` 2.x 双只读工具、`tools/call` 原始参数校验中间件、纯 ASGI 零信任认证与独占 `AsyncExitStack` 持锁交付中间件、`/healthz`、`python -m strata.mcp_server` 入口）
7. `deploy/.dockerignore`、`deploy/Dockerfile`、`deploy/docker-compose.yml`、`deploy/docker-compose.gpu.yml`（隔离部署、只读挂载、`ingest` 与 `eval-sandbox` profiles、GPU override）
8. `AGENTS.md`（仓库根目录，按 `v0.3` §6.3 + §4.3 落地 Tier 1 路径编排表与完整 5 态处理约定）
9. `tests/test_cache_and_mcp.py`（离线 G1 单测）
10. `tests/test_e2e_revocation.py`（宿主机真实服务 G3：T6 + 在途竞争 + 跨 HTTP 持锁屏障 + T1–T5 经真实 Streamable HTTP 端到端回归）

---

## 2. 模块详细设计

### 2.1 `src/strata/config.py` 扩展（向后兼容 P1.2）

在 `StrataConfig` 中新增（均带安全默认值，不破坏 P1.2 现有构造与测试）：
- `evidence_cache_enabled: bool = True`（`STRATA_EVIDENCE_CACHE_ENABLED`）
- `evidence_cache_ttl_sec: Annotated[int, Field(ge=1, le=86400)] = 300`（`STRATA_EVIDENCE_CACHE_TTL_SEC`）
- `cache_recovery_interval_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 10.0`（`STRATA_CACHE_RECOVERY_INTERVAL_SEC`）
- `cache_redis_timeout_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 2.0`（`STRATA_CACHE_REDIS_TIMEOUT_SEC`）
- `mcp_host: Nonblank = "127.0.0.1"`（`STRATA_MCP_HOST`）
- `mcp_port: Annotated[int, Field(ge=1, le=65535)] = 8080`（`STRATA_MCP_PORT`）
- `mcp_mount_path: Nonblank = "/mcp"`（`STRATA_MCP_MOUNT_PATH`，校验以 `/` 开头且非 `/`、非 `/healthz`）
- `mcp_allowed_hosts: tuple[Nonblank, ...] = ("127.0.0.1:*", "localhost:*")`（`STRATA_MCP_ALLOWED_HOSTS`，逗号分隔，供 Docker 内 `strata-mcp:*` 扩展）
- `mcp_allowed_origins: tuple[Nonblank, ...] = ("http://127.0.0.1:*", "http://localhost:*")`（`STRATA_MCP_ALLOWED_ORIGINS`，逗号分隔）
- `mcp_max_request_bytes: Annotated[int, Field(ge=1024, le=1_048_576)] = 65_536`
- `mcp_max_response_bytes: Annotated[int, Field(ge=1024, le=33_554_432)] = 1_048_576`
- `mcp_send_timeout_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 5.0`

### 2.2 `src/strata/cache.py` — 独立类型化缓存、新鲜度 Owner 与 Single-Flight

1. **缓存位点（闭合 `R2-M-01`）**：
   - `probe` 无路由，在 `open_read_context` 后查缓存。
   - `query` 采用**后路由缓存**（`authenticate` → `open_read_context` → `route_query` → 查缓存），将实际执行的 `route.rewritten_queries` 与 `route.expand_1hop` 纳入 `request_digest`。
2. **专用命名空间与严格键校验**：
   - 键格式：`strata:mcp:evidence:<tool>:<d1>:<d2>:<d3>:<d4>:<d5>`，其中 `<tool> in {"probe", "query"}`，`<d1>.. <d5>` 均为 64 位小写十六进制 SHA-256 摘要（且全部通过 `is_cache_key_component_safe` 检验）：
     - `d1`（auth scope）：`canonical_sha256([scope.effective_domains, scope.classification_ceiling.value])`
     - `d2`（principal ACL）：`canonical_sha256([scope.principal_id, scope.acl_principals])`
     - `d3`（security state & target）：`canonical_sha256({"epochs": list(ctx.epochs), "corpus_generation": ctx.corpus_generation, "target": ctx.target.model_dump(mode="json")})`
     - `d4`（semantics）：
       - `probe`：`canonical_sha256({"probe_map": probe_map.model_dump(mode="json"), "pipeline_fp": pipeline_fingerprint(adapter.runtime)})`
       - `query`：`canonical_sha256({"pipeline_fp": pipeline_fingerprint(adapter.runtime), "reranker_model_id": adapter.runtime.models.reranker_model_id, "reranker_model_revision": adapter.runtime.models.reranker_model_revision, "profile": adapter.evidence_profile.model_dump(mode="json"), "token_budget": config.token_budget, "rerank_min_score": config.rerank_min_score, "include_alternatives": config.include_alternatives, "enable_llm_router": config.enable_llm_router, "enable_llm_verifier": config.enable_llm_verifier, "llm_model": config.llm_model})`
       - 注：在 `AtlasRagAdapter` 暴露只读属性 `evidence_profile -> LocalEvidenceProfile`（返回 `self._evidence_profile`），零改写现有行为。
     - `d5`（request）：
       - `probe`：`canonical_sha256({"file_paths": list(request.file_paths)})`
       - `query`：`canonical_sha256({"decision_question": request.decision_question, "symbols": list(request.symbols), "file_paths": list(request.file_paths), "mode": request.mode, "display_policy": display_policy, "rewritten_queries": list(route.rewritten_queries), "expand_1hop": route.expand_1hop})`
3. **严格分型封装、先验签后反序列化与原子 Lua CAS**：
   - `CachedProbeEntry(FrozenModel)`：`write_fence: str`, `execution: ProbeExecution`（要求 `response.status == "OK"`, `stamp is not None`）。
   - `CachedQueryEntry(FrozenModel)`：`write_fence: str`, `execution: QueryExecution`（要求 `response.status != AUTH_OR_SERVICE_ERROR`, `stamp is not None`）。
   - 进程随机 32 字节密钥（`_DEFAULT_HMAC_KEY = secrets.token_bytes(32)`，实例支持构造器注入便于测试篡改）。
   - 线格式：`<sha256(write_fence)>.<hmac_sha256(hmac_key, key.encode() + b"\x00" + payload_bytes)>.<payload_json>`。
   - `put_probe` / `put_query`：
     - 校验键与对应工具一致（防跨工具写入）、TTL `1..86400`、`validate_write_fence_input(write_fence)` 与非错误业务状态。
     - 通过原子 Lua CAS 脚本（复用 `QUERY_WRITE_FENCE_KEY = "atlasrag:fence:query_write"`）在 `asyncio.wait_for(..., timeout=redis_timeout_sec)` 内执行；返回 `1` → `True`，返回 `0` → `False`。
     - 错误边界：仅将 `RedisTimeoutError`/`TimeoutError`/`RedisConnectionError`/`OSError` 映射为 `DependencyTimeoutError`/`DependencyUnavailableError`（可旁路）；**绝不吞 `asyncio.CancelledError`、Lua 脚本错误或 `InvariantViolationError`**。
   - `get_probe` / `get_query`：
     - 校验键匹配目标工具；读 Redis（带 `redis_timeout_sec`）；空值返回 `None`。
     - 按 `data.split(b".", 2)` 拆分 → **先核对** `generation == sha256(write_fence)` 及常量时间 `hmac.compare_digest(tag, expected_tag)`（绑定完整 `key` 字节 + `\x00` + 原始 `payload` 字节，防跨键换包！）→ 再按对应工具模型 `model_validate_json(payload)` → 校验内嵌 `entry.write_fence == write_fence`。
     - 任一完整性/验签/结构/版本检查失败 → 丢弃并返回 `None`（按 miss 回 PG 重算）。
   - 同时提供 `InMemoryStrataEvidenceCache`（相同校验、TTL、fence CAS 与 HMAC 语义，用于离线 G1 单测）。
4. **运行时新鲜度 Owner（`StrataCacheFreshnessOwner` — 闭合 P1-01）**：
   - 封装 AtlasRAG `CacheFreshnessBarrier(redis=RedisCacheProvider(redis_client), uow_factory=adapter._uow, retry_interval_seconds=config.cache_recovery_interval_sec)`，记录 `_last_trusted_fence: str | None` 与内部 `_drift_lock` / `_last_drift_enforce: float`。
   - `async def initialize() -> CacheFreshnessState`：启动时调用 `await barrier.enforce()`，成功时更新 `_last_trusted_fence = barrier.active_write_fence`。
   - `async def current_fence() -> str | None`：
     1. 常规入口先调用 `await barrier.recover_if_due()`（自带锁与节流，在 `TRUSTED` 态也能及时感知运行中 PG `query_cache_invalidation_required=True` 并轮换 fence！）。
     2. 若 `barrier.state is not CacheFreshnessState.TRUSTED` 或 `barrier.active_write_fence is None` → 返回 `None`（旁路）。
     3. 读实时 Redis `live_fence = await store.get_write_fence()`（异常则 `mark_bypassed()` 并返回 `None`）。
     4. 若 `live_fence is None` 或 `live_fence != barrier.active_write_fence`（缺失或漂移！）→ 立即返回 `None`（本次旁路），并在节流窗口允许时执行 `await barrier.enforce()`（新建 brand-new fence，绝不用 `ensure` 认领漂移值！）。
     5. 一致时更新 `_last_trusted_fence = live_fence` 并返回 `live_fence`。
   - `async def mark_bypassed() -> None`：在 Redis 连接/超时故障时将本地信任标记降级，等待后续节流 `enforce()` 恢复。
5. **并发 Miss 合并（`StrataSingleFlight` — 闭合 P0-01）**：
   - 按 `(key, write_fence)` 合并并发 miss。
   - **leader 在自身当前任务执行 `compute()`**（不套额外 task）；**仅 follower 对共享 Future 使用 `asyncio.shield(pending)`**。
   - 成功、异常、取消均结算全部 follower 并立即清理槽位；共享对象仅含 `(execution, wrote_here: bool, expected_fence: str | None)`，**绝不共享 JWT、PG 连接或 `AsyncExitStack`**。

### 2.3 `StrataService` 缓存协作与交付分离（`src/strata/pipeline/service.py`）

抽离内部纯计算函数 `_compute_probe_receipt(ctx, request)` 与 `_compute_query_receipt(ctx, request, route)`（不重复鉴权、不持有外层发布锁），提供两套清晰入口：

1. **内部交付入口（供 `mcp_server.py` 外层 ASGI 独占发布锁使用）**：
   - `DeliveryGrant(FrozenModel)`（或 dataclass）：`ctx: ReadContext`, `dependencies: tuple[ObservationDependency, ...]`, `expected_fence: str | None`（仅当结果依赖某可信 fence——即 `HIT` 或 `wrote_here=True` 或 follower 依赖同一 fence 时非空；纯 `BYPASSED` 新算结果为 `None`！）。
   - `async def probe_design_constraints_for_delivery(authorization_header, request) -> tuple[ProbeExecution, DeliveryGrant | None]`
   - `async def query_design_context_for_delivery(authorization_header, request) -> tuple[QueryExecution, DeliveryGrant | None]`
   - **执行流程**（以 `query` 为例，`probe` 同理无路由）：
     1. 计时开始；验模型、验 JWT、`open_read_context`、`route_query`。
     2. 计算 `cache_enabled = config.evidence_cache_enabled and cache_store is not None and freshness_owner is not None`。
     3. 若未开启缓存或 `fence := await freshness_owner.current_fence()` 为 `None`：
        - 直接调用 `_compute_query_receipt` → 返回 `(receipt(cache_status="BYPASSED"), DeliveryGrant(ctx, deps, expected_fence=None))`。
     4. 构造 6 段键 `key`。先查缓存 `cached = await cache_store.get_query(key, fence)`（Redis 连接/超时异常 → `mark_bypassed()` 走步骤 3 旁路；损坏/验签失败 → 返回 `None` 走 miss）。
     5. **HIT 校验**：若 `cached is not None`，逐项核对：
        - `cached.stamp == ctx.stamp(request_mode=request.mode, display_policy=display_policy)`；
        - `cached.response.target_commit == ctx.target.commit_sha`；
        - 返回证据中每条 `doc_id` 均被 `cached.dependencies` 覆盖（`probe` 同理核对每条 `constraint.kep_id`）；
        - 若 `display_policy == "active"`，所有返回证据满足 `is_current_at_target is True`。
        - 任一不满足 → 丢弃载荷转 miss！
        - 满足 → 以**本次请求的 `route` 指标（`router_used`/`router_tokens`）、本次 `latency_ms`（交付时更新）及 `verifier_tokens=0`（命中未调用 verifier）**刷新 `metrics`，返回 `(hit_receipt(cache_status="HIT"), DeliveryGrant(ctx, cached.dependencies, expected_fence=fence))`。
     6. **MISS + Single-Flight**：
        - Leader `compute()`：
          1. 计算新回执 `receipt = await _compute_query_receipt(ctx, request, route)`。
          2. 在**局部 `AsyncExitStack()`** 内进入 `adapter.revalidate_before_publication(ctx, dependencies=receipt.dependencies, publication=write_gate)`（持 `FOR SHARE` 锁期间）：
             - 先核 `await cache_store.get_write_fence() == fence`（不匹配 → 抛 `McpEpochRevokedError`；Redis 连接/超时异常 → `mark_bypassed()` 并以 `wrote_here=False, cache_status="BYPASSED"` 退出写栈）；
             - 执行原子 CAS `stored = await cache_store.put_query(key, receipt, fence, ttl_seconds=config.evidence_cache_ttl_sec)`；
             - 若 `stored is False`（确定失配：fence 已轮换）→ 抛 `McpEpochRevokedError`；
             - 若 `stored is True` → `wrote_here = True`，记录 `cache_status="MISS"`；
             - 若 Redis 连接/超时异常（写入结果未知）→ `mark_bypassed()`，`wrote_here = False`，`cache_status="BYPASSED"`。
          3. **退出局部写栈释放 PG 写门连接**（避免后续最终交付锁排队占用双连接！），返回共享成果 `(receipt, wrote_here)`。
        - Leader 与 Follower 各自拿到 `(shared_receipt, wrote_here)` 后：
          - 以**各自本次的 `route` 指标**刷新 `metrics`；
          - 若 `wrote_here is True`：`expected_fence = fence`、`cache_status = "MISS"`；
          - 若 `wrote_here is False`（写入旁路/超时未知）：`expected_fence = None`、`cache_status = "BYPASSED"`（follower 继承 `BYPASSED`）；
          - 返回 `(caller_receipt, DeliveryGrant(ctx, shared_receipt.dependencies, expected_fence=expected_fence))`。
     7. 任何认证/授权/PG/模型/确定 fence 失配异常 → 返回全空 `AUTH_OR_SERVICE_ERROR`（`dependencies=(), stamp=None, cache_status="BYPASSED"`）与 `grant=None`。
2. **直调入口（向后兼容全部 P1.2 测试与非 HTTP 调用方）**：
   - `probe_design_constraints_with_receipt(..., publication=None)` 与 `query_design_context_with_receipt(..., publication=None)`：
     - 调用 `*_for_delivery(...)` 得 `(execution, grant)`；
     - 若 `grant is None`（已是 `AUTH_OR_SERVICE_ERROR`）直接返回；
     - 在调用方 `publication`（若为 `None` 则用局部 `AsyncExitStack`）内执行 `adapter.revalidate_before_publication(grant.ctx, dependencies=grant.dependencies, publication=delivery)`，若 `grant.expected_fence is not None` 在持锁内重读 `await cache_store.get_write_fence() == grant.expected_fence`（失配或 HIT 下 Redis 无法确认 fence → 拒绝交付转全空 `AUTH_OR_SERVICE_ERROR`！），最后更新 `latency_ms` 返回！

### 2.4 `src/strata/mcp_server.py` — `MCPServer` 2.x + 原始参数预检 + 独占持锁交付 ASGI

1. **原始工具参数校验中间件（闭合 P0-02）**：
   - 构造 `MCPServer(name="strata-mcp", lifespan=runtime_lifespan, middleware=[_StrictToolArgsMiddleware()])`。
   - `_StrictToolArgsMiddleware`（`mcp.server.context.ServerMiddleware`）拦截 `ctx.method == "tools/call"`（不动协议层 `_meta`）：
     - 从 `ctx.params` 读取 `name` 与原始 `arguments`；
     - 若 `name == "probe_design_constraints"` → 验证 `isinstance(arguments, Mapping)` 且 `ProbeDesignConstraintsRequest.model_validate(arguments)`；
     - 若 `name == "query_design_context"` → 验证 `isinstance(arguments, Mapping)` 且 `QueryDesignContextRequest.model_validate(arguments)`；
     - 校验失败（包括任何额外伪造字段如 `user_id`、`target_commit`、`scope`）→ 立即抛 `MCPError(ErrorData(code=INVALID_PARAMS, message="Invalid tool arguments"))`（绝不回显原值），工具体执行 0 次！
2. **双只读工具注册**：
   - `probe_design_constraints(file_paths: list[str]) -> ProbeDesignConstraintsResponse`（`annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)`, `structured_output=True`）
   - `query_design_context(decision_question: str, symbols: list[str] = [], file_paths: list[str] = [], mode: QueryMode = "auto") -> QueryDesignContextResponse`（同上注解与 `structured_output=True`）
   - 工具体从请求专属 `ContextVar` 读取 `(authorization_header, delivery_slot)`，调用 `service.*_for_delivery(...)`，将 `(execution, grant)` 写入 `delivery_slot`，返回 `execution.response`（让 `MCPServer` 按标准 JSON-RPC 2.0 序列化 `structuredContent` + `content`）。
3. **外层纯 ASGI 零信任中间件（`StrataMcpAsgiApp` — 闭合 P0-01 & P1-04）**：
   - `scope["type"] == "lifespan"`：**只原样透传一次**至 `inner_app`（由 `MCPServer.streamable_http_app` 内部唯一运行 `session_manager.run()` 与 `runtime_lifespan`，绝不二次进入）。
   - `GET /healthz`：无需鉴权，返回 `200 {"status": "ok", "service": "strata-mcp"}`（附 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff`）。
   - 路径匹配 `config.mcp_mount_path`（`/mcp`）：
     1. **请求头认证（fail-closed）**：提取全部 `Authorization` 头，重复头直接拒；缺失或 `authenticator.authenticate(...)` / `resolve_scope(...)` 失败 → 立即返回 HTTP `401`（`WWW-Authenticate: Bearer`, `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`），不触达 `MCPServer`。
     2. **委托请求体上限**：将 `max_request_body_size=config.mcp_max_request_bytes`（64KB）直接传给 `MCPServer.streamable_http_app(..., json_response=True, stateless_http=True, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=list(config.mcp_allowed_hosts), allowed_origins=list(config.mcp_allowed_origins)))`。
     3. **有界缓冲 + 单任务独占最终发布锁交付**：
        - 创建请求专属 `_DeliverySlot` 并经 `ContextVar` 绑定 `(authorization_header, slot)`（`finally` 复位）。
        - 拦截内层 `send` 到有界内存缓冲区（累加字节超过 `config.mcp_max_response_bytes` 时标记超限并中止收集，**此时尚未向客户端发任何响应头**）。
        - 内层 `inner_app` 返回后，在**外层当前唯一任务**内执行交付：
          - 若响应体超限 → 发送安全 HTTP `500` JSON-RPC 错误（不二次发头）；
          - 若为 `tools/call` 且返回了业务非错误结果（或 `slot.recorded`）：
            - 若业务成功却缺失 `slot.grant` → 丢弃缓冲包，构造安全 `AUTH_OR_SERVICE_ERROR` JSON-RPC 响应（不持锁发送）；
            - 否则开启**外层独占 `async with AsyncExitStack() as publication:`**：
              1. `await adapter.revalidate_before_publication(grant.ctx, dependencies=grant.dependencies, publication=publication)`（持 `FOR SHARE` 锁校验 PG 状态、代次、水位、依赖与 `exp`）；
              2. 若 `grant.expected_fence is not None`：在持锁内以 `cache_redis_timeout_sec` 重读 `await cache_store.get_write_fence() == grant.expected_fence`（失配或超时/异常无法确认 → 拒发）；
              3. 首个实际 `send` 前再次调用 `authenticator.require_not_expired(grant.ctx.principal)`；
              4. 若 1–3 任一步失败 → 退出 `publication` 栈、丢弃缓冲响应体，发送安全 `AUTH_OR_SERVICE_ERROR` JSON-RPC 工具响应；
              5. 若全部通过 → 在 `asyncio.timeout(config.mcp_send_timeout_sec)` 内附加 `Cache-Control: no-store` / `X-Content-Type-Options: nosniff` 并发送完整响应头与响应体，**保持 `publication` 持锁直至末次 `send` 返回**！（已发头后若发生超时/断连中断，直接结束并退出 `publication` 释放连接，绝不二次发头！）
          - 非 `tools/call`（如 `initialize`、`tools/list`、`notifications/*`）→ 直接在 `mcp_send_timeout_sec` 内透传缓冲响应（附安全头）。

### 2.5 隔离部署（`deploy/`）与 `AGENTS.md`（闭合 P0-03）

- `deploy/.dockerignore`：排除 `data/snapshots/raw/`、`data/snapshots/materialized/`、`.env*`、`.orchestrator/`、`.venv/`、`.git/`、`tests/`、密钥与 HF 凭据。
- `deploy/Dockerfile`：基于 `python:3.11-slim`，仅复制 `pyproject.toml`、`src/`、`vendor/AtlasRAG/`、`data/snapshots/manifest.json`、`data/probe_map.yaml`（**绝不打包 `raw/`**），非 root `strata` 用户运行 `python -m strata.mcp_server`，设置 `HF_HUB_OFFLINE=1`。
- `deploy/docker-compose.yml`：
  - **三段网络隔离**：
    - `strata-backend`（`internal: true`）：`postgres`、`redis`、`etcd`、`minio`、`milvus`、`strata-mcp`（彻底阻断后端公网出口）；
    - `strata-mcp-net`（`internal: true`）：仅 `strata-mcp` 与可选 `eval-sandbox` 测试容器共享，测试容器内仅能访问 `http://strata-mcp:8080/mcp`，实测公网出口与直连 `postgres:5432` / `milvus:19530` / `redis:6379` 均被拒绝；
    - `strata-host-edge`（仅 `strata-mcp` 发布 `127.0.0.1:${STRATA_MCP_PORT:-8080}:8080` 供宿主机 Codex CLI 访问；并在文档/注释标明评测期宿主防火墙/容器禁止 `strata-mcp` 出网）。
  - **凭据强制无弱默认**：`STRATA_JWT_SECRET:?`、`POSTGRES_PASSWORD:?`、`MINIO_ROOT_USER:?`、`MINIO_ROOT_PASSWORD:?` 缺一拒绝启动，绝不明文日志打印密钥或 token。
  - **容器服务配置**：`strata-mcp` 绑定 `STRATA_MCP_HOST=0.0.0.0`、`STRATA_MCP_PORT=8080`、`STRATA_MCP_ALLOWED_HOSTS=127.0.0.1:*,localhost:*,strata-mcp:*`、`STRATA_MCP_ALLOWED_ORIGINS=http://127.0.0.1:*,http://localhost:*,http://strata-mcp:*`；后端指向 `postgres:5432`、`milvus:19530`、`redis:6379`；仅只读挂载 `manifest.json`、`probe_map.yaml` 与指定 Qwen3/BGE 快照+blobs 目录（**服务态绝不挂 `raw/`**）。
  - **冷启动 `ingest` profile**：提供一次性 `strata-ingest` 服务（`profiles: ["ingest"]`，仅该 profile 挂载冻结子集 `:ro`），顺序执行 AtlasRAG Alembic 迁移、冻结子集入库与 ACL 初始化脚本/步骤，空卷可复现冷启动。
  - **可选 `deploy/docker-compose.gpu.yml`**：为具备 `nvidia-ctk` 的宿主机声明 GPU 设备透传。
- `AGENTS.md`：仓库根目录按 `v0.3` §6.3 写入四行路径编排表、Query Discipline（含显式 `mode="history"` 限制），并按 `v0.3` §4.3 补齐全部 5 类状态码（含 `AUTH_OR_SERVICE_ERROR`：提示恢复认证或重试，明确本次查询未完成，无人值守评测标记为基础设施失败且不计入模型能力分母）。

---

## 3. 验收门禁与测试矩阵

1. **G1 离线单元测试（`tests/test_cache_and_mcp.py` + 既有 101 项）**：
   - 缓存键与隔离：6 段格式（`<probe|query>` + 5×64-hex）拒绝注入、跨工具读写拒绝、跨键换包（HMAC 绑定完整 key）拒绝、双用户/跨切面/跨 epoch/跨 generation/跨 `mode`/跨 `expand_1hop` 与 `rewritten_queries`（`R2-M-01`）/跨 reranker 与 profile 均不串键；
   - 缓存安全与恢复：HMAC 篡改与损坏载荷丢弃重算、旧 fence CAS 返回 0 拒绝交付、`TRUSTED` 态运行中置 PG 失效标记经 `recover_if_due` 轮换 fence、fence 缺失/漂移触发旁路与 `enforce()` 重建、`AUTH_OR_SERVICE_ERROR` 绝不入缓存、负结果依赖完整入封装、CAS 后 fence 轮换拒绝交付、写入连接/超时异常允许本次新算 `BYPASSED` 且 follower 继承 `BYPASSED` 并各自独立验权、同键并发不同 `exp` 分别独立裁决；
   - `MCPServer` 2.x + ASGI：两工具 `readOnlyHint: true`；原始参数预检拒绝两工具的伪造字段（`user_id`/`target_commit`）返回 `-32602` 且工具执行 **0 次**；`Authorization` 缺失/无效/重复/错域返回 HTTP `401`；超过 64KB 请求体返回 `413`；响应体分块超限在发头前拒绝、发头后异常中断不二次发头；真实 SDK 下测试**取锁中取消、发送中取消**，断言无迟到注册、无悬挂 single-flight 槽位、无重复响应头；`GET /healthz` 返回 `200`；单次 lifespan 启停干净。
   - `ruff check src tests`、`mypy src` 0 告警；`git -C vendor/AtlasRAG status` clean。
2. **G2 Docker 隔离校验与 `AGENTS.md` 核验**：
   - 占位凭据运行 `docker compose -f deploy/docker-compose.yml config -q` 与叠加 `deploy/docker-compose.gpu.yml` 校验；缺凭据报错；
   - 宿主机实测容器网络隔离：在 `internal: true` 网络内启动轻量容器验证公网出口及直连后端均被拒（无 GPU 容器运行时仍可实证网络隔离！）；
   - 核对 `AGENTS.md` 含 4 行路径编排、显式 `history` 限制及完整 5 类状态码。
3. **G3 宿主机真机端到端（`tests/test_e2e_revocation.py`）+ Codex CLI 实测**：
   - 真实 Postgres 17.8 + Milvus 2.6.20 + Redis 8.2.10 + CUDA Qwen3 + CUDA BGE + 真实 `uvicorn` Streamable HTTP（`127.0.0.1`）：
   - **T6 主流程**：甲查询 3329+3939 写 Redis（`MISS`）→ 重复同题命中 Redis（`HIT`，内部计数断言 0 次 embedding/Milvus/BGE，公开响应无缓存字段）→ `set_kep_acl("KEP-3939", ...)` 撤权（触发实际触发器 `20261207_0003` 推进 `domain_epoch` 与 `min_token_iat`）→ ① 甲、乙旧 JWT（`iat <= min_token_iat`）均被拒返回 `AUTH_OR_SERVICE_ERROR`；② 甲续签新 JWT（`iat > min_token_iat`）重查不再返回 3939，`text` 与 `structuredContent` 均零 `"3939"`；③ 乙续签新 JWT 仅见 3329 零泄漏。
   - **T6 竞争与失效**：① Redis 载荷篡改丢弃重算；② `CacheFreshnessBarrier` 轮换 fence 即时失效；③ **双连接跨 HTTP 持锁屏障**：撤权先提交则不交付旧结果；HTTP 发送先持锁则并发撤权阻塞至末次 `send` 返回，发送异常后连接池归还恢复；④ **双路径发布失效**：同物理版本新观察推进 `corpus_generation` + 真实新物理版本触发 `query_cache_invalidation_required` 轮换 fence。
   - **经真实 Streamable HTTP 端到端回归 T1–T5**：T1 甲乙探针、T2 KEP-3329 冻结 `blob_sha` & `L1354–1535`、T3 甲一跳命中 3939 且乙零关联泄漏、T4 9901 `active` 拦截 vs `history` 表格+Note、T5 预算 1762 完整 vs 1761 空结果 + 真实无关题 `INSUFFICIENT_EVIDENCE`、非法 Bearer 返回 HTTP `401`、伪造额外参数返回 `-32602`。
   - **宿主机真机 Codex CLI 联调**：在隔离甲/乙两套 `CODEX_HOME` 下配置指向实机 `http://127.0.0.1:8080/mcp` 与各自 JWT，执行 `codex mcp list`、`codex mcp get strata` 并执行真实 **`codex exec`** 工具调用（留存脱敏日志），实证命中 `KEP-3329` 冻结 `blob_sha` 与 `L1354–1535` 及双用户权限差异；在阶段总结如实记录“容器化 CUDA T6 需含 `nvidia-ctk` 的宿主环境”的边界状态。
