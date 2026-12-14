# Strata P1.3 设计评审 · 第 1 轮

## 总体结论

**修订后再审。** 保留后路由分键、Strata 独立缓存和 PG 最终授权复核。定稿前须解决三项 P0，包括请求取消后可能迟到的持锁注册、SDK 静默忽略伪造参数、Docker 隔离与 Codex 实测缺少硬门禁。

下文 v1 指本阶段 `design-v1.md`，规格指 `docs/strata_design_v0_3.md`。S/ 代表 `.venv/lib/python3.11/site-packages/mcp/server/`，A/ 代表 `vendor/AtlasRAG/src/atlasrag/`，其余业务路径相对 `src/strata/`。

## Q1–Q5 明确建议

| 问题 | 结论与依据 |
|---|---|
| Q1 | **采用后路由缓存，R2-M-01 的设计选择已闭合。** 按实际执行顺序保留改写查询、`expand_1hop`、显式 mode 和展示策略。M1 路由短路，未来 HIT 仍承担本次路由成本。按 v1:148 分别只改变改写或一跳开关，均须 MISS。见 P1.0 `triage-r2.md:9`、`pipeline/service.py:131–164`。 |
| Q2 | **正常路径成立，取消时有竞态。** 本地 2.3.0 的 2025-11-25 请求中工具与 HTTP 分属不同任务，正常调用在响应体发完后释放模拟锁。用事件暂停取锁，取消 HTTP 后放行受 shield 保护的计算，实测 `stack_exit → request_cancelled → gate_enter → registered_after_exit=True`。这证明清理回调可错过退栈，尚未测量真实 PG 泄漏。 |
| Q3 | **确定失配拒绝交付，单纯连接故障允许新算结果旁路。** CAS 返回 0、已知 fence 改变或 PG 复核失败均返回空 `AUTH_OR_SERVICE_ERROR`。HIT 最终无法确认 fence 也拒绝交付。只有本次新算且通过独立 PG 复核的结果可 `BYPASSED`。见 v1:92–104、A/`mcp/service.py:324–362`。 |
| Q4 | **普通函数默认忽略额外参数。** 实测合法 `file_paths` 混入 `user_id` 和 `target_commit` 仍执行工具，HTTP 200、`isError=false`。改用 SDK 请求中间件预检后返回 JSON-RPC `-32602`，工具执行 0 次，合法调用仍返回 text 与 structuredContent。 |
| Q5 | **保留单进程、独立前缀、进程随机 HMAC 密钥和共享 fence。** 补可信状态恢复、每调用者交付、真实隔离与验收证据。宿主 CUDA 联调可先行，Docker T6 应独立记为待验。 |

## 必须修正的设计缺口

### P0-01　明确谁持有发布锁，覆盖取消与实际发送

v1:17,77,98–104,125–127 把请求栈交给可能继续运行的任务。S/`streamable_http_manager.py:192–202,219–259` 的握手协议路径在 finally 终止传输，未等待受保护的计算退出。新版协议 JSON 路径直接等待 `serve_one`（S/`_streamable_http_modern.py:465–473`）。`adapters/atlasrag_adapter.py:305–311,1098–1144` 在取锁成功后才注册清理，传入 `publication=None` 则在方法返回前释放锁。

建议 §3.2–3.3 采用以下交付顺序。

1. leader 在当前任务计算，仅 follower 对共享 Future 用 `shield`。成功、异常、取消均结算等待者并清槽。只共享回执和写入结果，不共享 JWT、连接或发布栈。参照 A/`mcp/cache.py:211–244`。
2. leader 用局部栈持锁复核及 CAS，退出后再交付。HTTP 请求用 `ContextVar` 传请求专属容器，工具只填入本次 ctx、回执和 fence 信息。外层 ASGI 独占最终栈，先有界暂存 JSON 响应头与完整响应体，再为 HIT、leader、follower、旁路各自复核 PG 依赖与授权，适用时重读 fence，首个实际 send 前再验 exp，持锁到末次 send 返回。业务成功缺交付信息或复核失败时丢弃整包并返回安全错误。直接调用服务也用本地栈覆盖最终检查。
3. 取锁前已释放写栈，避免撤权写者排队时同一请求再等第二条连接。Redis I/O 与整次发送各设总时限。超限在发头前拒绝，已发头后中断不得二次发头。断连、超时、取消均确保退栈和归还连接。

### P0-02　校验原始工具参数

v1:111–117 的工具体校验太晚。S/`mcpserver/utilities/func_metadata.py:96–112,139–147,358–362` 生成的模型只转交声明字段。改为 `MCPServer(middleware=[...])`，在 `tools/call` 的 `call_next` 之前按工具名对原始 `ctx.params["arguments"]` 调用对应请求模型的 `model_validate`。失败抛 `MCPError(code=INVALID_PARAMS, message="Invalid tool arguments")`，不回显原值，不动协议层 `_meta`。见 S/`context.py:146–163`、`models.py:40–43,387–391,413–421`。

### P0-03　恢复 Docker 与 Codex 硬验收

v1:22–24,130–140,151–158 只保证后端内网。MCP 另接普通 ingress 仍可出网，客户端隔离也未定义。规格:251–253,297,333 要求 Docker 隔离下 Codex 真调用。

- 容器内绑定 `0.0.0.0:8080`，宿主仅映射 `127.0.0.1:8080`，后端用 Compose 服务名，覆盖 `config.py:55–57` 的回环默认值。限制 MCP 出网。测试容器禁用 Web Search，网络仅放行模型网关与 MCP，实测公网和后端直连均被拒。容器间明确可达地址和精确 Host 白名单，不能将客户端回环当成服务容器。
- 仅复制运行必需文件，排除 raw、密钥、评测材料及 HF 凭据。模型只读挂载所需快照及对应 blobs。JWT、PG、MinIO 凭据缺失即拒绝启动，禁止弱默认与明文日志。空卷须给出可信迁移、冻结子集导入及 ACL 初始化步骤，或声明使用已验预置卷。服务态不挂 raw。
- `codex mcp list/get` 仅证明配置。甲乙分离配置与 JWT，留存脱敏的 Codex 实际工具调用及 KEP-3329 冻结 `blob_sha`、L1354–1535 断言。宿主进程加 Python 客户端通过后，缺容器 GPU 运行时仍须标记 Docker T6 待验。

### P1　缓存与 SDK 接线修订

| 编号 | 证据与可并入修改 |
|---|---|
| 01 恢复 | v1:70–75 只在 BYPASSED 调恢复。实测 TRUSTED 后置模拟 PG 失效标记，按 v1 仍取旧 fence，显式恢复才轮换。入口保存上次可信 fence，常规调用自带锁与节流的 `recover_if_due()`，再读 `barrier.state`。实时值缺失或漂移立即旁路，节流执行 `enforce()` 建新 fence 后才恢复，避免 `ensure` 直接认领漂移值。见 A/`runtime/cache_freshness.py:40–57,97–127`、A/`runtime/coordinator.py:190–201`。 |
| 02 写入结果 | v1:101–104 旁路后仍无条件标记写入成功。仅 CAS=1 置 `wrote_here=True`，交付前再验 fence。写入超时按结果未知处理，跟随者继承 BYPASSED 并各自验权。直接 Redis 客户端只将连接、超时类异常归为可旁路，限制重试，不吞取消或脚本错误。见 A/`providers/cache/redis.py:62–71,160–163`。 |
| 03 分键与载荷 | v1:58–69,89 的两个成员不存在，改用 `pipeline_fingerprint(adapter.runtime)` 与 `canonical_sha256(probe_map.model_dump(mode="json"))`。可变的 BGE 版本及实际检索参数也入语义摘要。按工具比较 `ctx.stamp(...)`，限制工具名与五个 SHA-256 十六进制摘要。载荷按 `split(b".", 2)` 拆分，先验绑定完整键与原始载荷的 HMAC，再按工具分型，核对内外 fence、目标、返回文档依赖覆盖及 active 规则。见 `adapters/atlasrag_adapter.py:599–613`、`pipeline/probe.py:41–62`、`auth.py:37–52`、A/`config/fingerprint.py:7–55`、A/`providers/cache/keys.py:11–25`。 |
| 04 生命周期 | v1:119,127 明确只透传一次 lifespan。S/`lowlevel/server.py:847–852` 已绑定 `session_manager.run()`，S/`streamable_http_manager.py:147–168` 限定只进入一次，本地重复进入报 `RuntimeError`。外部资源随该生命周期开关。用离线约束锁定本次验证的 `mcp==2.3.0`，`pyproject.toml:13` 仍允许 1.x。 |

## 可简化的过度设计点

- 将请求体限额直接传给 SDK 的 `max_request_body_size`，已含分块计数、413 与回放（S/`transport_security.py:126–183`）。保留外层认证、响应上限和交付职责。
- 从现有 query 与 probe 提取生成回执的步骤，避免整套认证和发布执行两次（`pipeline/service.py:131–177`、`pipeline/probe.py:75–110`）。命中和跟随者用本次延迟与路由指标，未执行 verifier 则记 0。单 worker 用进程密钥、fence 和 TTL 即可，无需分布式锁或扫描删键。

## 确认的门禁清单

- **G1**　保留 v1:147–150。补跨键换包、跨工具、负结果依赖、运行中失效与恢复、CAS 后轮换、同键不同 exp。两工具伪造参数均拒绝且零执行。真实 SDK 下测试取锁中取消、发送中取消及分块超限，断言无迟到注册、悬挂槽位或重复响应头。
- **G2**　用占位凭据运行 `docker compose -f deploy/docker-compose.yml config -q`。另验隔离与可达性、冷启动和 Codex 真调用。`AGENTS.md` 保留规格:273–286 的四行编排与显式 history 限制，按规格:215 补第五态 `AUTH_OR_SERVICE_ERROR`，提示恢复认证或重试，标记查询未完成且不计入能力分母。
- **G3**　保留 v1:155 的 MISS → HIT → 撤权 → 旧 JWT 拒绝 → 续签重查。内部计数证明 HIT 零 embedding/Milvus/BGE，公开响应不加缓存字段。域水位影响同域旧 JWT，甲乙续签均须 `iat > min_token_iat`，核对 text 与 structuredContent 均零泄漏。以实际触发器为准（`vendor/AtlasRAG/migrations/versions/20261207_0003_stage13_document_epoch.py:35–39,52–61`，修正 `docs/atlasrag-recon.md:109` 的旧假设）。
- **G3 竞争与回归**　双连接屏障测撤权先提交则不交付旧结果、发送先持锁则撤权等末次 send，异常后连接池恢复。分测同物理版本新观察推进 generation 与真实新版本置失效标记（`adapters/atlasrag_adapter.py:879–886,1732–1742`、A/`services/indexing/publication.py:72–78`）。v1:157 补 T3 甲一跳与乙零关联泄漏、T5 1762 完整与 1761 空结果，保留无关题（`tests/test_retrieval_integration.py:329–367,456–487`）。

## 验证范围与需要 Orchestrator 协助的事项

只新增本报告。已用 `nl -ba`、`rg -n` 核对设计、规格、勘察、P1.0 备忘及源码，用 `.venv/bin/python -IB -` 执行内存 ASGI 与恢复探针，结果见 Q2、Q4 和 P1。假设 M1 单进程、无状态 JSON 响应。SDK 与 barrier 为本地真实实现，锁和存储用替身，未运行真实基础设施门禁。实现后请 Orchestrator 在具备 GPU 容器运行时的隔离环境执行 G2、Codex 真调用及 `.venv/bin/python -m pytest -m integration tests/test_e2e_revocation.py`，保存脱敏证据。
