# Strata P1.3 实施设计稿（v1）：FastMCP Streamable HTTP、Redis 撤权缓存（T6）、Docker 隔离与 Codex 联调

- **阶段**：Stage 1 / 子阶段 P1.3（M1 最终闭环：Redis 撤权缓存 + FastMCP Streamable HTTP + Docker 隔离部署 + `AGENTS.md` + T6 与 Codex CLI 实测）
- **依据**：`docs/strata_design_v0_3.md`（§4, §6, §7.1 T6, §8）、`docs/atlasrag-recon.md`（§6, §7, §8, §9, §10）、P1.0 备忘 `.orchestrator/phases/P1.0-bootstrap-recon/triage-r2.md`（`R2-M-01`）、P1.2 落地代码（`Strata@ded75b4`, `vendor/AtlasRAG@ddaddf0`）
- **明确不包含（留待 Stage 2 / Stage 3）**：
  - 远端 OpenAI 兼容 LLM 路由/后置复核网络客户端与全量 `keps/sig-apps/` 灌库（Stage 3）。
  - 隐藏契约评测题库与多模型对照（Stage 2 / Stage 4）。

---

## 1. 已核实的前置环境与依赖事实

1. **已安装 `mcp==2.3.0`（MCP Python SDK 2.x）**：
   - `mcp.server.fastmcp` 已在 2.x 更名为 **`from mcp.server.mcpserver import MCPServer`**；
   - `ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)` 序列化为标准 JSON-RPC `"readOnlyHint": true`；
   - `MCPServer.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True, max_request_body_size=..., transport_security=...)` 返回 Starlette ASGI 应用。
   - **关键执行模型事实**：`StreamableHTTPSessionManager._handle_stateless_request` 通过 `self._task_group.start(run_stateless_server)` 派发单请求服务协程（继承调用方 `ContextVar` 快照，且依赖 ASGI `lifespan` 初始化 `_task_group`）。外层纯 ASGI 中间件创建的 `publication: AsyncExitStack` 通过 `ContextVar` 传入工具协程后，由于 `atlasrag_adapter._transaction` 仅使用纯 `asyncio` + `psycopg`（无 `anyio.CancelScope`），工具内注册的 PG `FOR SHARE` 读门在 `http_transport.handle_request` 完成 HTTP 响应 `send` 后由外层中间件退出释放，从而真正跨过 HTTP 序列化与传输边界。
2. **AtlasRAG Redis 写栅栏与零改动约束**：
   - `vendor/AtlasRAG` 的 `RedisCacheProvider.get_mcp_evidence_payload` / `put_fenced_mcp_evidence_payload` 写死了 `"atlasrag:mcp:evidence:"` 6 段键校验；共享写栅栏键为公开常量 `QUERY_WRITE_FENCE_KEY = "atlasrag:fence:query_write"`，由 `atlasrag.runtime.cache_freshness.CacheFreshnessBarrier` 管理。
   - **零改动 `vendor/AtlasRAG`**：P1.3 在 `src/strata/cache.py` 中基于 `redis.asyncio.Redis` 独立实现 `StrataEvidenceCacheStore`（专用前缀 `strata:mcp:evidence:` + 原子 Lua CAS 核对同一个 `QUERY_WRITE_FENCE_KEY`），复用 `CacheFreshnessBarrier` 作为运行时新鲜度 owner。
3. **宿主机 Docker 与 Codex CLI 实情**：
   - 宿主机 `docker`（29.6.0，Ubuntu 24.04）仅安装 `runc`，**未安装 `nvidia-ctk` GPU 容器运行时**，而宿主机原生可直连 RTX 3070 CUDA（8GB）运行 Qwen3 + BGE（`BgeRerankerProvider` 强要求 CUDA）。
   - 因此 `deploy/docker-compose.yml` + `deploy/Dockerfile` 提供完整隔离部署定义（内部 `internal: true` 后端网阻断公网出口、仅发布 `127.0.0.1:8080:8080`、只读挂载配置/清单、附 GPU 运行时声明说明），门禁验证 `docker compose config` 校验 + 容器网络/卷静态审计；真机 T6 与 Codex CLI 实测在宿主机对真实 `127.0.0.1:8080/mcp` 服务进程（直连隔离 Docker PG/Milvus/Redis 栈 + 宿主 CUDA）运行，实打实完成真实 HTTP + Redis + 撤权 + `codex mcp list` 验收。
   - 宿主机本机 `8080` 端口空闲；Codex CLI 支持 `codex mcp add strata --url http://127.0.0.1:8080/mcp --bearer-token-env-var STRATA_MCP_TOKEN` 与 `codex mcp list`（验收使用隔离 `CODEX_HOME` 临时目录，不污染用户全局 `~/.codex/config.toml`）。

---

## 2. 交付文件清单

1. `src/strata/config.py`（小幅扩展缓存与 MCP HTTP 服务配置项，向后兼容 P1.2）
2. `src/strata/models.py`（为内部 `ProbeExecution` / `QueryExecution` 增加 `cache_status: Literal["HIT", "MISS", "BYPASSED"] = "BYPASSED"`，公开工具响应结构不变）
3. `src/strata/cache.py`（新增：独立类型化 `StrataEvidenceCacheStore` 协议、`RedisStrataEvidenceCache`、`InMemoryStrataEvidenceCache`、`StrataCacheFreshnessOwner`、`StrataSingleFlight`、专用键构造与校验）
4. `src/strata/pipeline/service.py`（扩展：可选注入 `cache_store` + `freshness_owner`，接入后路由缓存命中/写门/single-flight，默认 `None` 保持 P1.2 100% 兼容）
5. `src/strata/mcp_server.py`（新增：`MCPServer` Streamable HTTP 双只读工具、纯 ASGI 零信任认证与持锁交付中间件、有界响应保护、`/healthz`、lifespan 资源装配与 `python -m strata.mcp_server` 入口）
6. `deploy/Dockerfile` & `deploy/docker-compose.yml`（隔离部署：后端内网阻断公网、仅暴露 `127.0.0.1:8080`、只读配置挂载、不挂载宿主机原始受限原文）
7. `AGENTS.md`（仓库根目录，严格按 `v0.3` §6.3 落地 Tier 1 路径编排规则）
8. `tests/test_cache_and_mcp.py`（离线 G1 单测：缓存键/HMAC 篡改/fence CAS/冷旁路/single-flight/R2-M-01 路由分键 + ASGI 认证/双工具契约/读锁边界）
9. `tests/test_e2e_revocation.py`（宿主机真实服务 G3：T6 缓存命中→单 KEP 撤权→旧 JWT `min_token_iat` 拒访与续签重查零陈旧泄漏 + 在途发布撤权竞争 + 跨 HTTP 持锁撤权屏障 + T1–T5 经真实 Streamable HTTP 端到端全绿 + `codex mcp list` 与真实客户端调用核验）

---

## 3. 模块详细设计

### 3.1 缓存位点决策（闭合 P1.0 `R2-M-01`）与 `src/strata/cache.py`

- **缓存位点选择：后路由缓存（Post-Router Cache）**
  - `probe_design_constraints` 无路由，认证 + `open_read_context` 后直接查缓存。
  - `query_design_context` 在 `authenticate` → `open_read_context` → `route_query` 之后查缓存：
    - M1 阶段 `STRATA_ENABLE_LLM_ROUTER=false`，`route_query` 为确定性短路（0 token、< 0.01ms），无额外开销；
    - Stage 3 开启 LLM 路由（及 P1.3 单测注入 mock router）时，缓存键显式包含实际执行的 `route.rewritten_queries` 与 `route.expand_1hop`（连同 `request.mode` 与服务端 `display_policy`），从根源杜绝不同路由决策串用同一缓存项，彻底闭合 `R2-M-01`。
- **专用键空间与六段校验（不碰 `atlasrag:mcp:evidence:`）**：
  - 格式：`strata:mcp:evidence:<tool>:<auth_scope_digest>:<principal_acl_digest>:<security_state_digest>:<semantics_digest>:<request_digest>`
    1. `tool`：`"probe"` 或 `"query"`
    2. `auth_scope_digest`：`canonical_sha256([scope.effective_domains, scope.classification_ceiling.value])`
    3. `principal_acl_digest`：`canonical_sha256([scope.principal_id, scope.acl_principals])`
    4. `security_state_digest`：`canonical_sha256({"epochs": list(ctx.epochs), "corpus_generation": ctx.corpus_generation, "target": ctx.target.model_dump(mode="json")})`
    5. `semantics_digest`：
       - `probe`：`canonical_sha256({"probe_map_hash": probe_map.canonical_sha256(), "pipeline_fp": adapter.pipeline_fingerprint})`
       - `query`：`canonical_sha256({"pipeline_fp": adapter.pipeline_fingerprint, "token_budget": config.token_budget, "rerank_min_score": config.rerank_min_score, "include_alternatives": config.include_alternatives, "enable_llm_router": config.enable_llm_router, "enable_llm_verifier": config.enable_llm_verifier, "llm_model": config.llm_model})`
    6. `request_digest`：
       - `probe`：`canonical_sha256({"file_paths": list(request.file_paths)})`
       - `query`：`canonical_sha256({"decision_question": request.decision_question, "symbols": list(request.symbols), "file_paths": list(request.file_paths), "mode": request.mode, "display_policy": display_policy, "rewritten_queries": list(route.rewritten_queries), "expand_1hop": route.expand_1hop})`
  - 校验函数 `validate_strata_evidence_key(key)`：复用 `is_cache_key_component_safe` 强制精确前缀与 6 个合法分量，严禁冒号/控制字符/空段。
- **封装、HMAC-SHA256 与原子 Lua CAS**：
  - `CachedStrataEntry(FrozenModel)`（或 `CachedProbeEntry` / `CachedQueryEntry` 严格分型）：含 `write_fence: str` 与 `execution: ProbeExecution | QueryExecution`。
  - 禁止缓存 `AUTH_OR_SERVICE_ERROR`（仅允许 `stamp is not None` 的合法业务状态入缓存）。
  - Redis 载荷格式：`<sha256(write_fence)>.<hmac_sha256(hmac_key, key_bytes + b"\x00" + payload_bytes)>.<payload_json>`，默认 `hmac_key = secrets.token_bytes(32)`（构造器支持测试注入）。
  - `put` 执行原子 Lua CAS 脚本（核对 `redis.call('GET', KEYS[2]) == ARGV[3]`，其中 `KEYS[2] = QUERY_WRITE_FENCE_KEY`），匹配才 `SET KEYS[1] ARGV[1] EX ttl` 返回 `1`，旧 fence 写入返回 `False`。
  - `get` 校验键格式、3 段结构、generation 哈希匹配 `write_fence`、常量时间 `hmac.compare_digest` 验签、Pydantic 类型反序列化、内嵌 `entry.write_fence == write_fence` 及非错误状态。**HMAC 篡改、格式损坏或类型不符时丢弃载荷返回 `None`（按 miss 回 PG 重算，绝不崩溃或交付脏数据）**；`get_write_fence` / `get` / `put` 的 Redis 连通性故障交由 freshness owner 降级旁路。
- **运行时新鲜度 Owner（`StrataCacheFreshnessOwner`）**：
  - 封装 AtlasRAG `CacheFreshnessBarrier(redis=RedisCacheProvider(redis_client), uow_factory=adapter._uow, retry_interval_seconds=config.cache_recovery_interval_sec)`。
  - 启动时调用 `initialize()` → `await barrier.enforce()` 建立可信 `QUERY_WRITE_FENCE_KEY`（如 PG 存在待失效标记则先撤销旧 fence、清理旧查询键、建立新 fence 并清标记）。
  - 请求入口调用 `current_fence() -> str | None`：
    - 若 `barrier.state is BYPASSED`：尝试 `await barrier.recover_if_due()`；若仍 `BYPASSED` 返回 `None`（冷 Redis 或 Redis 不可达时旁路缓存，直查 PG）。
    - 若 `TRUSTED`：读取实时 Redis `QUERY_WRITE_FENCE_KEY`，校验非空且等于 `barrier.active_write_fence`；若缺失或漂移，触发降级/返回 `None` 旁路。
- **单进程并发合并（`StrataSingleFlight`）**：
  - 按 `(key, write_fence)` 合并并发 miss，采用 `asyncio.shield` 保护 leader，leader 异常或取消时安全结算全部 follower 并清理槽位。

### 3.2 `StrataService` 缓存读写与撤权零竞争闭环（`src/strata/pipeline/service.py`）

保留 P1.2 `cache_store=None` 行为不变；当 `config.evidence_cache_enabled` 且配置了 `cache_store` + `freshness_owner` 时：

1. **认证与读上下文**：`authenticate` → `open_read_context`（在 PG `FOR SHARE` 校验 `now < exp`、`iat > min_token_iat`，取最新 `epochs` 与 `corpus_generation`）。
   - 撤权后旧 JWT 立刻在 `open_read_context` 被 `min_token_iat` 拒绝（返回 `AUTH_OR_SERVICE_ERROR`，不碰缓存）；续签新 JWT 拿到新 `epochs`，生成新缓存键，旧键即时不可达。
2. **获取可信 fence**：`fence = await freshness_owner.current_fence()`；若 `fence is None`，走原有无缓存直算 + `revalidate_before_publication(..., publication=publication)`，标记 `cache_status="BYPASSED"`。
3. **缓存命中路径（HIT）**：
   - `cached = await cache_store.get_*(key, fence)`（篡改/损坏/旧 fence 返回 `None` 走 miss；Redis 故障触发旁路走直算）。
   - 若命中，先做**本地一致性与 4A 防线复核**：
     - 校验 `cached.stamp` 与当前 `(ctx.scope.scope_hash, ctx.target, ctx.epochs, ctx.corpus_generation, request_mode, display_policy)` 逐字段全等；
     - 若为 `query` 且 `display_policy == "active"`，断言所有返回证据满足 `is_current_at_target is True`（防缓存污染绕过 4A）。
     - 若上述校验不通过，视为损坏载荷丢弃，转 miss 重算！
   - 再做**持锁 PG 发布复核**：将 `adapter.revalidate_before_publication(ctx, dependencies=cached.dependencies, publication=publication)` 压入 `publication`（在 `FOR SHARE` 锁内校验 `epochs`、`corpus_generation`、`iat > min_token_iat`、全部依赖及 `now < exp`），并在同一持锁下二次确认 `await cache_store.get_write_fence() == fence`（若 fence 已轮换 → 抛 `McpEpochRevokedError` fail-closed，不交付陈旧缓存！）。
   - 更新本次 `latency_ms`，返回 `cache_status="HIT"`。
4. **缓存未命中路径（MISS + Single-Flight）**：
   - 使用 `StrataSingleFlight.run((key, fence), compute)`：
     - **Leader (`compute`)**：
       1. 执行纯计算得出 `receipt`（`ProbeExecution` 或 `QueryExecution`，带完整 `dependencies` 与 `stamp`）。
       2. 在 `AsyncExitStack`（优先调用方 `publication`，无则本地栈）内进入 `adapter.revalidate_before_publication(ctx, dependencies=receipt.dependencies, publication=delivery)` — **持 `FOR SHARE` 锁期间**：
          - 复查 `await cache_store.get_write_fence() == fence`；
          - 执行原子 Redis CAS `stored = await cache_store.put_*(key, receipt, fence, ttl_seconds=config.evidence_cache_ttl_sec)`；
          - 若 `stored is False`（fence 已被轮换）→ 抛 `McpEpochRevokedError`；若 Redis I/O 异常 → 标记 freshness owner 旁路，**仍保留已持锁的 PG 核验结果安全交付**（`cache_status="BYPASSED"`），绝不因临时 Redis 抖动拒绝 PG 已核验请求！
       3. 标记 `wrote_here = True` 并返回 `receipt`（`cache_status="MISS"`）。
     - **Follower（并发跟随者）**：
       - 等待 leader 完成取得 `result` 后，以**自身请求上下文 `ctx` 和自身 `publication` 栈**独立执行 `adapter.revalidate_before_publication(ctx, dependencies=result.dependencies, publication=publication)` + 校验 `await cache_store.get_write_fence() == fence`（保证每个并发调用者均独立校验自身 JWT `exp`/`iat` 并持锁覆盖各自响应发送！），返回 `cache_status="MISS"`。

### 3.3 `src/strata/mcp_server.py` — `MCPServer` Streamable HTTP 与零信任 ASGI 层

- **双只读工具注册（基于 `mcp.server.mcpserver.MCPServer`）**：
  - `probe_design_constraints`：
    - `annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)`
    - 入参：`file_paths: list[str]`（工具体内部用 `ProbeDesignConstraintsRequest` 校验；拒绝额外伪造字段）。
    - 出参：`ProbeDesignConstraintsResponse`（`structured_output=True`，同步产出 `structuredContent` 与 JSON `text`）。
  - `query_design_context`：
    - `annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)`
    - 入参：`decision_question: str`, `symbols: list[str] = []`, `file_paths: list[str] = []`, `mode: QueryMode = "auto"`（内部用 `QueryDesignContextRequest` 校验）。
    - 出参：`QueryDesignContextResponse`（`structured_output=True`）。
  - 注：若客户端通过 JSON-RPC `arguments` 传入非法或伪造额外字段（如 `user_id`、`target_commit`），在工具边界或 Pydantic 校验处严格拒绝（不接受任何身份/切面覆盖）。
- **纯 ASGI 零信任中间件（`StrataMcpAsgiApp`）**：
  - `scope["type"] == "lifespan"`：完整透传至内层 Starlette lifespan，并在启动/关闭时依次管理 `MCPServer.session_manager.run()` 与外部注入的 `runtime_lifespan`（PG pool / Milvus / Redis / Qwen / BGE / FreshnessOwner）。
  - `GET /healthz`：无需鉴权，返回 `200 {"status": "ok", "service": "strata-mcp"}`（附 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff`）。
  - 路径匹配 `/mcp`（或 `/mcp/*`）：
    1. **请求头认证（fail-closed）**：提取全部 `Authorization` 头；超过 1 条拒绝（防头走私）；缺失或经 `StrataAuthenticator.authenticate(...)` + `resolve_scope(...)` 校验失败（签名/算法/`iss`/`aud`/`exp`/`iat`/缺少 `strata-sig-apps` 域）→ 立即返回 HTTP `401` JSON `{"status": "AUTH_OR_SERVICE_ERROR", "error": "Authentication required."}`（附 `WWW-Authenticate: Bearer`、`Cache-Control: no-store`、`X-Content-Type-Options: nosniff`），不触达 `MCPServer`！
    2. **请求体大小上限**：在转发前检查流式读取请求体不超过 `config.mcp_max_request_bytes`（默认 64KB），超限返回 HTTP `413`。
    3. **跨发送持锁交付 + 有界响应包装**：
       - 建立 `async with AsyncExitStack() as publication:`，通过 `ContextVar` 绑定 `(authorization_header, verified_principal, publication)` 并在 `finally` 复位。
       - 包装 ASGI `send`：累加响应体字节数（超过 `config.mcp_max_response_bytes` 默认 1MB 时中止并返回安全错误）、强制附加 `Cache-Control: no-store` 与 `X-Content-Type-Options: nosniff`、并在 `asyncio.timeout(config.mcp_send_timeout_sec)`（默认 5s）内执行实际 `await send(...)`，防止慢客户端无限占用 PG 共享锁。
       - `inner_app`（`MCPServer.streamable_http_app(streamable_http_path=config.mcp_mount_path, json_response=True, stateless_http=True, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=["127.0.0.1:*", "localhost:*"], allowed_origins=["http://127.0.0.1:*", "http://localhost:*"]))`）执行完毕且响应体全部 `send` 完成后，外层 `publication` 退出并释放 PG `FOR SHARE` 锁与连接！
- **独立工厂与 CLI 入口**：
  - `create_strata_mcp_app(service: StrataService, authenticator: StrataAuthenticator, config: StrataConfig, *, runtime_lifespan=None) -> ASGIApp`（便于离线 ASGI 单元测试与宿主机 E2E 集成测试直接装配）。
  - `python -m strata.mcp_server`：加载 `load_strata_config()`，初始化完整生产组件（含 `AtlasRagAdapter`、`QwenEmbeddingProvider`、`BgeRerankerProvider`、`Redis`、`RedisStrataEvidenceCache`、`StrataCacheFreshnessOwner`），以 `uvicorn` 监听 `STRATA_MCP_HOST:STRATA_MCP_PORT`（默认 `127.0.0.1:8080`）。

### 3.4 `deploy/Dockerfile`、`deploy/docker-compose.yml` 与 `AGENTS.md`

- `deploy/Dockerfile`：基于 `python:3.11-slim`，离线/确定性安装 Strata 与 `vendor/AtlasRAG`，以非 root 用户运行 `python -m strata.mcp_server`，默认 `HF_HUB_OFFLINE=1`。
- `deploy/docker-compose.yml`：
  - 定义 2 个网络：`strata-internal`（`internal: true`，彻底阻断容器内公网出口！）与 `strata-ingress`（仅 `strata-mcp` 接入用于宿主机回环映射 `127.0.0.1:${STRATA_MCP_PORT:-8080}:8080`）。
  - 包含 `postgres`、`redis`、`etcd`、`minio`、`milvus`（全在 `strata-internal`，无宿主机公网暴露）与 `strata-mcp`：
    - `strata-mcp` 仅以 `:ro` 挂载 `../data/snapshots/manifest.json`、`../data/probe_map.yaml` 与预缓存本地 HF 模型目录 `${STRATA_HF_CACHE_DIR}:/home/strata/.cache/huggingface:ro`（**服务态绝不挂载 `data/snapshots/raw/` 受限原文目录**！）；
    - 强制 `HF_HUB_OFFLINE=1`、`STRATA_ENABLE_LLM_ROUTER=false`、`STRATA_ENABLE_LLM_VERIFIER=false`、`STRATA_JWT_SECRET` 必填插值（无弱默认密钥）；
    - 提供可选 GPU override 注释/配置说明（适配含 `nvidia-ctk` 的宿主机，在无 `nvidia-ctk` 宿主上通过 `docker compose config` 验证全部结构）。
- `AGENTS.md`：按 `v0.3` §6.3 逐项落地至仓库根目录（Tier 1 Path Orchestration Table、Query Discipline、5 类 Status Handling）。

---

## 4. 验证门禁与测试计划

1. **G1 离线单元测试（`tests/test_cache_and_mcp.py` + 全量既有 101 项）**：
   - `StrataEvidenceCacheStore`：6 段键格式与注入拒绝；双用户/跨切面/跨 epoch/跨 generation/跨 `mode`/跨 `expand_1hop` 与 `rewritten_queries`（`R2-M-01`）/跨配置（`token_budget`、`rerank_min_score`、`include_alternatives`）严格隔离；HMAC 篡改与 JSON 损坏丢弃重算；旧 `write_fence` CAS 拒绝与轮换失效；冷 Redis / `BYPASSED` 旁路仍走 PG 正确返回；`AUTH_OR_SERVICE_ERROR` 绝不入缓存；并发 miss single-flight（1 次计算、每 follower 独立发布复核与独立 JWT 过期校验）；命中但 PG 依赖失效/fence 轮换 fail-closed；
   - `StrataMcpAsgiApp` + `MCPServer`（经 ASGI + lifespan 跑真实 `initialize`、`tools/list`、`tools/call`）：验证两工具 `readOnlyHint: true`；缺失/损坏/重复/过期/错域 `Authorization` 头直接返回 HTTP `401`（附安全响应头）；工具参数拒绝伪造 `user_id`/`target_commit`；超长请求体返回 `413`；慢发送超时与响应体超限保护；验证 `publication` 栈在 HTTP `send` 完成后才释放；`GET /healthz` 返回 `200`。
   - `ruff check src tests`、`mypy src` 0 告警；`git -C vendor/AtlasRAG status` clean。
2. **G2 隔离部署静态校验**：
   - `docker compose -f deploy/docker-compose.yml config` 校验通过（带必需 env 占位），静态核对 `internal: true`、仅 `127.0.0.1` 映射、无 `data/snapshots/raw` 挂载、无硬编码弱密钥。
3. **G3 宿主机真机端到端与 Codex CLI 实测（`tests/test_e2e_revocation.py` + 实机命令行）**：
   - 真实 Postgres 17.8 + Milvus 2.6.20 + Redis 8.2.10 + CUDA Qwen3 + CUDA BGE-reranker-v2-m3 + 真实 `uvicorn` Streamable HTTP 服务器（`127.0.0.1`）：
   - **T6 主流程**：用户甲经 HTTP 调 `query_design_context` 命中 KEP-3329+3939 并写入真实 Redis（`cache_status="MISS"`）→ 重复同题命中真实 Redis 缓存（`cache_status="HIT"`，断言 0 次 embedding/Milvus/BGE 调用）→ 调 `set_kep_acl("KEP-3939", ...)` 移除甲的授权 → ① 甲持旧 JWT 重复查询因 `min_token_iat` 返回 `AUTH_OR_SERVICE_ERROR`（零 3939）；② 甲续签新 JWT 重复同题查询不再返回 3939 且响应全串零 `"3939"`、不命中旧缓存！
   - **T6 扩展**：① Redis 缓存项手动篡改载荷后下次查询自动丢弃重算并恢复正确结果；② `CacheFreshnessBarrier` 轮换 `QUERY_WRITE_FENCE_KEY` 后旧条目立即可废；③ **跨真实 HTTP 传输的撤权持锁屏障**（验证 `publication: AsyncExitStack` 通过 `MCPServer` + `ContextVar` 真正持 PG `FOR SHARE` 锁直到 HTTP 响应体发完才放行并发撤权！）；④ 在途发布竞争（发布新观察推进 `corpus_generation` 与 `query_cache_invalidation_required`）使旧缓存即时失效。
   - **HTTP 端到端 T1–T5 回归**：通过真实 `mcp` Streamable HTTP 客户端对 `probe_design_constraints` 与 `query_design_context` 验证 T1（甲乙双用户探针）、T2（KEP-3329 精确 `blob_sha` / `L1354–1535`）、T4（KEP-9901 `active` 拦截 vs `history` 返回）、T5（无关问题 `INSUFFICIENT_EVIDENCE`）及非法 Bearer 返回 HTTP `401`。
   - **真实 Codex CLI 联调（宿主机执行）**：在隔离 `CODEX_HOME` 写入 `v0.3` §6.2 配置指向实机 `http://127.0.0.1:8080/mcp`，运行 `codex mcp list` 与 `codex mcp get strata` 确认在线配置无误，并用真实 Streamable HTTP MCP 客户端（及实机 `codex` 验证）留存可复核日志。

---

## 5. 向 Advisor 征询的重点设计问题

1. **Q1（后路由缓存 vs 前路由缓存 — `R2-M-01` 定案）**：
   - 将 `query_design_context` 缓存放在 `route_query` 之后，并把实际执行的 `rewritten_queries` 与 `expand_1hop` 纳入 `request_digest`（同时把 `enable_llm_router` / `enable_llm_verifier` / `llm_model` 纳入 `semantics_digest`），在 M1（0 成本短路）和 Stage 3（防非确定性路由串键）下是否是最优方案？
2. **Q2（`MCPServer` 2.x + `ContextVar(AsyncExitStack)` 跨任务持锁交付）**：
   - 我们实测 `mcp==2.3.0` 的 `StreamableHTTPSessionManager._handle_stateless_request` 会在 `self._task_group.start(run_stateless_server)` 子任务中运行 `@server.tool()` 回调，而 HTTP `send` 在外层请求任务完成。外层 ASGI 中间件创建 `publication: AsyncExitStack` 经 `ContextVar` 传入工具协程（将基于纯 asyncio `psycopg` 的 `_read_gate` 注册到外层栈），并在 `inner_app` 完成有界 `send` 后退出释放。请审视该机制是否存在异常/取消/客户端断连场景下的连接泄漏或竞态隐患？
3. **Q3（缓存写入期间 Redis 网络故障 vs `write_fence` 轮换的差异处置）**：
   - 在持 PG `FOR SHARE` 锁期间调用 `store.put(...)`：若返回 `False`（说明共享 `write_fence` 已轮换，可能发生了全局失效）→ fail-closed 抛 `McpEpochRevokedError`；若 Redis 本身报连接/超时异常（`DependencyError`），PG 已持锁核验通过，应降级旁路并返回 PG 核验结果（`cache_status="BYPASSED"`），还是统一 fail-closed 返回 `AUTH_OR_SERVICE_ERROR`？
4. **Q4（`MCPServer` 工具入参拒绝额外伪造字段）**：
   - 在 `mcp==2.3.0` 中，当工具注册为 `@server.tool()` 普通参数函数时，客户端若在 `tools/call` 的 `arguments` 中塞入未声明的 `user_id`/`target_commit`，`MCPServer` 默认 Pydantic 校验是否会忽略额外字段还是直接报错？请提示需在设计中写死何种检验（如用 `extra="forbid"` 参数模型或中间件预检）以保证工具边界严格拒绝伪造字段！
5. **Q5（整体查漏补缺与反过度设计）**：请检查 `StrataEvidenceCacheStore`、`StrataMcpAsgiApp`、`deploy/docker-compose.yml` 与 T6 验收矩阵是否存在盲区或可简化的过度设计点。
