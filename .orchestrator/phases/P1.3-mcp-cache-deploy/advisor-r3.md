# Strata P1.3 设计终审 · 第 3 轮

## 总体结论

**两项 P0 已闭合。修正下述两项 P1 后可定稿为 `design-final.md`。** v3 已挡住预读前发生的旧 fence 回退，恢复期间的回退仍可被误认。Redis 写入故障时还存在反向等待 PG 连接和缓存锁的路径。

## 上轮修订核对

以下行号指 `design-v3.md`，A/ 代表 `vendor/AtlasRAG/src/atlasrag/`。

| 项目 | 结论与依据 |
|---|---|
| P0-02 | **闭合**（140–146、154–163、186）。本地 MCP 2.3.0 两工具预检均返回 `-32602`，伪造参数时执行 0 次，合法时各执行 1 次，协议层 `_meta` 保留。协议错误、已记录的全空服务错误、缺 grant 的业务结果分别处理。 |
| P0-03 | **设计闭合**（167–176、188–200）。构建上下文与忽略文件匹配，MCP 仅接双内网，宿主回环经固定 TCP 代理转发。G2 实测拓扑，G3 分列宿主与容器真调用。容器组也应核对 KEP-3329 的冻结 `blob_sha` 和 L1354–1535。缺 GPU 容器运行时时 Docker T6 待验，完整 M1 尚未通过。 |
| P1-01 | **部分闭合**（73–86、185）。预读前已回退或已标记旁路时，须成功 `enforce()` 才恢复信任。第 83 行仍缺恢复后独立比较，见下。 |
| P1-02 与简化 | **交付顺序和简化已闭合，异常路径需调整**（88、94–135、146、161–163）。直调与 HTTP 共用 PG → 限时确认非空 fence → 再验 exp。取消传播，超时、失配及等待期间过期均拒发。共享二元组和序列化前的本次指标已统一，HIT 与未执行复核的 follower 不重复计费。 |

## 定稿前最小修订

1. **P1-01 · 第 83 行不能将 active 改变直接判为 PG 合法轮换。** 离线复现中，预读为 F1，在 `recover_if_due()` 读取 PG 标记期间将 Redis 恢复至 F0。标记为假时 `ensure` 返回现值，于是恢复后的 active 与 Redis 复读均为 F0。两者相等仍不能证明 F0 可信（A/`runtime/cache_freshness.py:63–69,108–127`、A/`providers/cache/redis.py:52–59,256–268`）。建议将 82–84 改为“恢复后仅当 TRUSTED 且 active、实时复读、恢复前独立可信值三者相等才直接使用。否则本次旁路，复用第 79 行的节流重建流程，只有显式 `enforce()` 成功才记录新值”。代价是合法轮换时可能多建一次 fence。G1 在首次读取与 `ensure` 之间注入回退，断言不返回 F0。

2. **P1-02 · 将 130–131 的 `await mark_bypassed()` 移至第 132 行退栈之后。** 74–80 的恢复路径持有 `_owner_lock` 等 PG 连接，写入失败的 leader 持 PG 连接等同一把锁。两者共用连接池（`src/strata/adapters/atlasrag_adapter.py:305–311,613–614,1102`、A/`runtime/cache_freshness.py:50–53`、A/`repositories/postgres/uow.py:82–87`）。模拟单连接池复现相互等待，先退写栈则完成。栈内仅记录网络故障与 `wrote_here=False`，归还连接后标记旁路，再结算共享结果。第 69 行捕获连接异常前应排除 Redis 认证与授权错误，两者继承 `ConnectionError`（`.venv/lib/python3.11/site-packages/redis/exceptions.py:23–44`）。

## 验证边界

仅新增本报告。已用 `nl -ba`、`rg -n` 核对两稿及源码，用 `.venv/bin/python -IB -` 运行 SDK、真实 barrier 与 v3 交付函数的内存探针。按 M1 单进程假设，存储、连接池和时钟使用替身。实现后需 Orchestrator 执行 G2、两组 Codex 真调用及 `.venv/bin/python -m pytest -m integration tests/test_e2e_revocation.py`。
