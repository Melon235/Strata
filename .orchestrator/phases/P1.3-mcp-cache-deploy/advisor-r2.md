# Strata P1.3 设计复审 · 第 2 轮

## 总体结论

**修订后再审。** 外层 ASGI 独占发布栈已消除上轮的跨任务迟到注册风险。离线探针复现了 SDK 返回错误码 `0` 和缓存恢复时重新接受旧 fence 两个问题。Docker 隔离验收和直调返回前的令牌复核也需补齐。

## 逐项核对

行号均指 `design-v2.md`。A/ 代表 `vendor/AtlasRAG/src/atlasrag/`，S/ 代表 `.venv/lib/python3.11/site-packages/`。

| 上轮项 | 结论 | 依据 |
|---|---|---|
| P0-01 | **取消与锁归属闭合** | 92–95、119–132、159–172。仅 follower 等待共享 Future 时使用 shield，leader 先退写栈。调用者各用自己的 ctx，外层先缓冲、再持锁验 PG、fence 和 exp，直至末次 send。真实 SDK 配模拟锁，正常、取锁中取消、发送中取消三组结束时持有数均为 0。 |
| P0-02 | **未闭合** | 143–148 的预检位置和保留协议层 `_meta` 正确，第 148 行异常签名与第 6 行冲突。 |
| P0-03 | **部分闭合** | 176–187、198–207 已覆盖密钥必填、服务态不挂 raw、ingest、甲乙独立 `CODEX_HOME` 和宿主真实调用。构建排除规则与容器验收仍有缺口。 |
| P1-01 | **未闭合** | 83–91 已在 TRUSTED 时调用恢复，但只写入、从未比较 `_last_trusted_fence`。 |
| P1-02 | **部分闭合** | 121–132 已区分 CAS 0、1 和写入结果未知，follower 正确继承旁路。88、138 的异常和直调返回边界仍需统一。 |
| P1-03 | **闭合** | 56–80、111–117 已覆盖真实构建指纹、BGE 版本、检索配置、绑定键与原始载荷的 HMAC、先验签后解析及回执依赖。配置来源见 `src/strata/adapters/atlasrag_adapter.py:596–608`、A/`services/local_evidence/profile.py:13–18`。 |
| P1-04 | **闭合** | 20、143、154 明确 2.x 版本范围与单次 lifespan，符合 S/`mcp/server/lowlevel/server.py:847–852` 和 S/`mcp/server/streamable_http_manager.py:147–168`。实测版本为 2.3.0。 |

## 定稿前最小修订

1. **P0-02 · 修正异常并补齐发送分支。** S/`mcp/shared/exceptions.py:19–29` 要求 code、message 两个参数。第 148 行的 `MCPError(ErrorData(...))` 实测使两工具返回 JSON-RPC 错误码 `0` 和内部 TypeError 文本。统一为第 6 行的 `raise MCPError(code=INVALID_PARAMS, message="Invalid tool arguments") from None`，实测均返回 `-32602`，工具执行 0 次，合法调用各执行 1 次。164–172 明确透传预检产生的协议错误，已记录的空 `AUTH_OR_SERVICE_ERROR` 无需 grant，其他业务结果缺 grant 一律拒发。避免将正常拒绝分支送入 `grant.ctx`。

2. **P0-03 · 让隔离门禁可判定。** 按 176–177 复制仓库根文件时，Compose 应使用 `build.context: ..` 和 `dockerfile: deploy/Dockerfile`，排除文件用根 `.dockerignore` 或 `deploy/Dockerfile.dockerignore`，`deploy/.dockerignore` 不会自动作用于该上下文。182、200 仅给宿主出口限制写注释、仅测单内网轻量容器，无法证明接入 `strata-host-edge` 的 MCP 也受限。G2 应落实出口限制，按实际网络接线验证宿主回环和测试端均可达 MCP、MCP 无公网出口、测试端无法直连后端或公网，关闭 Web Search。G3 将宿主 `codex exec` 与 Docker 隔离下的真实调用分列，后者保留冻结 blob 与行号断言。缺 GPU 容器运行时时标记 **Docker T6 待验，M1 未通过**，不得仅记环境备注（`docs/strata_design_v0_3.md:251–253,291–297,333`）。

3. **P1-01 · 恢复前后比较独立可信值。** 当 PG 无待失效标记且恢复到期，`recover_if_due()` 会通过 `ensure` 将 Redis 现值写回 active（A/`runtime/cache_freshness.py:108–127`、A/`providers/cache/redis.py:52–59,256–268`）。实测先建立 F0 再轮换至 F1，把存储恢复到 F0，到期后 `live == active == F0`，第 90 行会放行旧值。建议保存恢复前可信值，仅在本地未降级且 `live == active == 上次可信值` 时直接使用。其余情况本次旁路，在锁内节流执行 `enforce()`，成功后才更新可信值。G1 增加“漂移恰逢恢复到期”和“标记旁路后未重建”两例。

4. **P1-02 · 直调与 HTTP 共用最终校验顺序。** 第 138 行 PG 验 exp 后还要等待 Redis，令牌可能在此期间过期（`src/strata/adapters/atlasrag_adapter.py:1122–1124`）。所有非空 `expected_fence` 都须限时确认，失败返回空错误，成功后返回前再调用 `require_not_expired`（`src/strata/auth.py:100–105`）。第 88 行只对连接和超时故障旁路，其他错误按第 133 行处理，取消继续传播。G1 用延迟读 fence 覆盖 HIT 和已写入的 MISS。

## 简化建议与验证范围

SDK 请求限额、纯回执计算、单进程合并和 AGENTS 五态已落实。95 与 127–131 统一共享二元组 `(receipt, wrote_here)` 即可。HTTP 指标在第 152 行交 SDK 序列化前按本次调用填写，follower 未执行复核时 `verifier_tokens=0`。G3 已补 T3、T5、双用户续签和双连接屏障。

仅新增 `advisor-r2.md`。用 `nl -ba`、`rg -n` 和 `.venv/bin/python -IB -` 核对两稿及本地源码，运行 SDK 和 AtlasRAG barrier 内存探针。假设 M1 单进程、无状态 JSON，PG 锁、Redis 和时钟用替身。未运行真实基础设施门禁。实现后需 Orchestrator 在隔离宿主执行 G2、Docker Codex 真调用与 `.venv/bin/python -m pytest -m integration tests/test_e2e_revocation.py`。
