# Strata · 子阶段 P1.3（兼阶段 1 / M1 收口）阶段验收总结

- **阶段**：阶段 1（M1 最小闭环）· P1.3 FastMCP Streamable HTTP、Redis 撤权缓存（T6）、Docker 三网隔离、`AGENTS.md` 与 Codex CLI 联调
- **状态**：代码实现、离线门禁（G1）、Docker 静态/BuildKit/可复现三网与挂载隔离（G2）、宿主机真栈 E2E T1–T6 与宿主 Codex CLI 双用户真调用（G3 Host）全部通过；Reviewer 终审结论 **`# 总结论：通过`**（高/中风险全部清零，0H/0M，仅留 1 项低风险非阻塞注意 `L-01`）。已推送至 GitHub，等待用户审核阶段 1 成果并决策下一步。
- **诚实验收边界声明（务必关注）**：
  - **已验通**：宿主机真实 Postgres 17.8 + Redis 8.2.10 + Milvus 2.6.20 + CUDA Qwen3/BGE 下完整 HTTP T1–T6（11/11 全绿）、宿主机真实 `strata.mcp_server` + Codex CLI 双用户（`alice`/`bob`）`codex exec` 真调用全通、以及 Docker 生产三网隔离 + 真实 5 后端（含 `milvus:19530` 正反同 IP 对照）+ UID `10001` 精确只读模型挂载全读通 + BuildKit 上下文排除实证。
  - **仍待具备 `nvidia-ctk` 宿主补验**：当前宿主机仅装有 `runc`（未安装 `nvidia-ctk` / NVIDIA Container Toolkit），Docker 容器内无法直通 RTX 3070 CUDA，而 `vendor/AtlasRAG` 的 `bge-reranker-v2-m3` 要求 CUDA。因此 **Docker 容器化 GPU `strata-mcp` 进程的 T6 与隔离容器内 Codex 真调用仍处于 PENDING 状态，完整容器化 M1 尚未闭合**（已按 `design-final.md` 与 `review-r3.md` 严格单列，未以轻量 HTTP 桩替代容器 GPU 验收）。
- **仓库状态**：
  - **Strata**：`main`（实现 `8378495` + G3 断言修正 `530e8ec` + R1 审查修复 `a090e1a` + 本次结项归档提交）已推送至 `https://github.com/Melon235/Strata`
  - **`vendor/AtlasRAG`**：P1.3 **零改动**，保持 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`（工作区干净，与 `origin/strata/m1` 同步）

---

## 1. 核心交付物（16 文件，+3634 / -112 行）

1. **Redis 类型化撤权证据缓存（`src/strata/cache.py`, `src/strata/config.py`, `src/strata/models.py`, `src/strata/adapters/atlasrag_adapter.py`）**：
   - 独立命名空间 `StrataEvidenceCacheStore`（键格式 `strata:mcp:evidence:<probe|query>:<5x64-hex>`），采用**后路由缓存位点**（将实际生效的 `expand_1hop`、`rewritten_queries`、切面配置与证据画像纳入键哈希，彻底闭合 P1.0 `R2-M-01` 跨路由策略键冲突隐患）。
   - 对 `key + canonical payload` 执行 HMAC-SHA256 验签后再反序列化；复用共享 `atlasrag:fence:query_write` 执行原子 Lua CAS 写入，单键 `StrataSingleFlight` 仅共享 `(receipt, wrote_here)`，绝不共享 `AsyncExitStack` 或授权结果。
   - `StrataCacheFreshnessOwner` 独立维护 `_trusted_fence`，在 `recover_if_due()` 前后对比并遇漂移/回退强制调用 `enforce()` 重建 fence；排除 Redis `AuthenticationError`/`AuthorizationError` 免旁路（fail-closed 为全空 `AUTH_OR_SERVICE_ERROR`）；采用当前任务内 `async with asyncio.timeout(...)` 消除 Python 3.11 `wait_for` 取消丢失竞态（闭合 `M-01`）。
2. **管线收口与无死锁交付门（`src/strata/pipeline/probe.py`, `src/strata/pipeline/service.py`）**：
   - 剥离纯回执计算与发布交付；本地 `write_gate` 在调用 `mark_bypassed()` 之前释放，彻底规避单连接池锁序死锁。
   - 统一 `finalize_delivery`：在持锁 `revalidate_before_publication` 之后执行限时 `get_write_fence()` 与 `require_not_expired`，确保撤权/过期/切面变更时零陈旧证据泄漏。
3. **MCP Python SDK 2.x Streamable HTTP 服务（`src/strata/mcp_server.py`, `pyproject.toml`）**：
   - 锁定 `mcp>=2.3.0,<3.0.0`，基于 `mcp.server.mcpserver.MCPServer` 暴露 `probe_design_constraints` 与 `query_design_context` 双只读工具（`ToolAnnotations(read_only_hint=True)`）。
   - `_StrictToolArgsMiddleware` 在工具执行前严格拒绝额外伪造入参，返回标准 JSON-RPC `-32602`（`INVALID_PARAMS`）且零工具调用。
   - 纯 ASGI 入口 `StrataMcpAsgiApp`：单次透传 `lifespan`、零信任 Bearer 认证（缺头/无效/重复头/跨域均返回 `401`）、有界响应缓冲、由外层单任务独占 `AsyncExitStack` 持有 PG `FOR SHARE` 共享锁直至最后一段 HTTP `send` 完成；另提供 `GET /healthz` 与 `python -m strata.mcp_server` CLI。
4. **Docker 三网隔离、非 root 精确挂载与防泄题配置（`deploy/Dockerfile`, `deploy/Dockerfile.dockerignore`, `deploy/docker-compose.yml`, `deploy/docker-compose.gpu.yml`）**：
   - 三网拓扑：`strata-backend`（`internal: true`）、`strata-mcp-net`（`internal: true`）、`strata-host-edge`（仅无状态 `strata-ingress` 接入并绑定 `127.0.0.1:${STRATA_MCP_PORT:-8080}`）；`agent-sandbox` 仅连 `strata-mcp-net`，默认关闭 Web Search 且指向 `http://strata-mcp:8080/mcp`。
   - UID `10001:10001` 非 root 运行；按双层相对软链精确只读挂载全部 5 个 HF 共享 blob（`strata-ingest` 挂 Qwen 2 项 + 冻结 `raw/`，`strata-mcp` 挂 Qwen 2 项 + BGE 3 项且**零 `raw/`**，绝不挂载整目录 HF 缓存，闭合 `H-01`）；必填凭据无弱默认值；`Dockerfile.dockerignore` 剔除宽泛父目录放行规则，确保评测/采集文件与 `raw/` 绝不进入构建上下文（闭合 `M-02`）。
5. **项目根目录 `AGENTS.md`（Tier 1 路径编排规则）**：
   - 落地 `v0.3` §6.3 的 4 行路径编排表、显式 `mode="history"` 纪律及全部 5 类状态码处置（含 `AUTH_OR_SERVICE_ERROR`）。
6. **测试体系（`tests/test_cache_and_mcp.py`, `tests/test_e2e_revocation.py`）**：
   - 新增 44 项离线单测（覆盖缓存 HMAC/CAS/freshness/single-flight/取消竞态、ASGI 认证/有界交付/工具严格参数、Compose 挂载与 `.dockerignore` 规则）与 11 项宿主机真栈 E2E 测试（完整 T1–T6、同物理新观察复用、跨模式/跨用户隔离、在途撤权屏障）。

---

## 2. Gate 验收结果（基于最终代码提交 `main@a090e1a`）

| Gate | 验证内容 | 实测结果 | 证据文件 |
|---|---|---|---|
| **G1（离线）** | 全量离线单测（P1.1 + P1.2 + P1.3）+ 静态检查 + vendor 清洁度 | **通过**：`145 passed, 36 deselected`（0 fail/warn）；`ruff check src tests` 0 错；`mypy src`（18 文件）0 错；`vendor/AtlasRAG` 干净（`strata/m1@ddaddf0`） | `worker-fix-r1.md`、`review-r2.md` |
| **G2（构建与隔离）** | Compose 基础/GPU 校验 + 真实 `DOCKER_BUILDKIT=1` 上下文校验 + 可复现脚本启动 5 大真实后端验证三网/Milvus 同 IP 正反隔离与 UID `10001` 精确模型可读性 | **通过**：Compose 必填凭据缺失被拒；BuildKit 上下文 10 项必需齐备、7 项禁入（含 3 份评测/采集文件与 `raw/`）全部排除（1.78 MB）；`strata-mcp` 解析并连通 `postgres=172.23.0.3:5432`、`redis=172.23.0.5:6379`、`milvus=172.23.0.6:19530` 且公网阻断；`agent-sandbox` 同三 IP 与公网全阻断、仅通 `strata-mcp:8080/healthz`；非 root 读通 `strata-mcp` 12/12 与 `strata-ingest` 6/6，清理后零残留容器 | `g2-buildkit-context.log`、`run-g2-isolation.sh`、`g2-docker-isolation-r3.log`、`review-r3.md` |
| **G3（宿主真栈 E2E）** | 宿主机真实 PG 17.8 + Redis 8.2.10 + Milvus 2.6.20 + CUDA Qwen3/BGE 跑通 `tests/test_e2e_revocation.py`（完整 T1–T6） | **通过（11/11 全绿，656.73s）**；PG 临时 schema 残留 0，Redis DB 15 `DBSIZE=0` | `g3-e2e-r2.log`、`g3-e2e-junit-r2.xml` |
| **G3（宿主 Codex CLI）** | 宿主机真实 `strata.mcp_server`（`127.0.0.1:18080`）+ 独立 `alice`/`bob` `CODEX_HOME`（`web_search="disabled"`）执行 `codex mcp list/get` 与真实 `codex exec` | **通过**：`alice` probe 返回 `[KEP-3329, KEP-3939]`，`bob` probe 仅返回 `[KEP-3329]`（零 `"3939"` 泄漏）；双方查询均精确命中 `KEP-3329` `Design Details > JobSpec API`（`blob_sha=03043b6dc8b2baa2d1a0464c769c73c013fbb82e`，`L1354–1535`） | `g3-codex-live.log` |
| **G3（容器 GPU T6）** | 容器内 GPU 实跑 `strata-mcp` 与 `agent-sandbox` 内 Codex 真调用 | **PENDING（待具备 `nvidia-ctk` 宿主机补验）** | `review-r3.md` |

---

## 3. 设计评审、审查分诊与遗留低风险备忘

- **Advisor（3 轮收敛至 `design-final.md`）**：在编码前经实证拦截并收口了 4 项关键风险——MCP 2.x 跨任务 `AsyncExitStack` 取消竞态、自定义 `MCPError` 错误码归零、`recover_if_due()` 误采信回退 fence，以及单连接池 `write_gate` 与 `_owner_lock` 死锁与 Redis 鉴权错误误旁路。
- **Reviewer（3 轮收敛至 `# 总结论：通过`）**：
  - **R1** 提出 1 高（`H-01` 缺 5 个 HF 二级共享 blob 挂载）+ 3 中（`M-01` `wait_for` 取消丢失、`M-02` `.dockerignore` 宽泛放行评测文件、`M-03` CPU reranker 说明勘误与真实 Milvus 运行态隔离实证）+ 1 低（`L-01`）。`triage-r1.md` 接受全部 4 项高/中风险，将 `L-01` 记为非阻塞。
  - **R2** 确认 `H-01`、`M-01`、`M-02` 全部闭合且零新增高/中风险，仅要求补齐 `M-03` 的可复现宿主命令与 Milvus DNS-to-IP 追溯链。
  - **R3** 核验 `run-g2-isolation.sh` 与 `g2-docker-isolation-r3.log` 后确认 **`M-03` 已闭合**，出具 **`# 总结论：通过`**（0H / 0M）。
- **非阻塞低风险后续注意（跨阶段备忘）**：
  - P1.3 `L-01`：`src/strata/mcp_server.py` 在刻意调小 `mcp_max_response_bytes` 时，超长字符串 JSON-RPC `request_id` 可能导致替代 `500` 错误包略超字节上限（后续发头前检查编码长度、必要时退回空 ID 固定小包即可）。
  - P1.1 `L-01` / `L-02`（沿用备忘）：裸空 `##` 标题边角与入库 CLI `pool.open()` 纳入 `try/finally`。

---

## 4. 阶段 1（M1）总览与下一阶段（阶段 2 · Oracle 止损校验）工作草案

### 阶段 1（M1）总交付回顾
- **P1.0**（`5db46c9`）：独立仓脚手架、Step 0 AtlasRAG 实证测绘与 `strata/m1` 分支策略确立。
- **P1.1**（Strata `82765ef` / AtlasRAG `strata/m1@ddaddf0`）：冻结 KEP 语料清单与解析器、AtlasRAG Path-A 增量扩展（不改上游契约）、PG 侧表与端到端入库。
- **P1.2**（`ded75b4`）：确定性检索管线（纯 PG 探针、路由、原子预算、4A 铁律、复核与全路径 fail-closed）与宿主 T1–T5 全绿。
- **P1.3**（`a090e1a` + 本次结项）：MCP 2.x Streamable HTTP 服务、Redis 撤权证据缓存（T6）、Docker 三网隔离与非 root 精确挂载、`AGENTS.md`、宿主真栈 T1–T6 与 Codex CLI 实测通过。

### 下一阶段待决事项与阶段 2 计划草案（依据 `docs/strata_design_v0_3.md` §7.2 & §8）

1. **前置决策（容器化 GPU T6 补验 vs 直接进入阶段 2）**：
   - 如你希望在本机安装 `nvidia-ctk`（NVIDIA Container Toolkit）或换到带 `nvidia-ctk` 的机器先彻底闭合“容器化 GPU M1”，我们可在进入阶段 2 前补跑一次 15 分钟的容器化 GPU T6 + 容器内 Codex 真调用归档；
   - 如你认可当前“宿主机真栈 T1–T6 + 宿主 Codex CLI + Docker 生产三网/挂载隔离”已充分验证 M1 逻辑，可先保留该待验项并直接推进**阶段 2（Oracle 止损校验）**，待后续需要跑隔离容器大批量评测（阶段 4）前统一补齐 `nvidia-ctk`。
2. **阶段 2 · Oracle 止损校验（核心目标：先验证题目本身可区分“无文档 vs 有正确 KEP 原文”，避免盲目投入阶段 3/4）**：
   - **子阶段 P2.1 · 冻结 K8s 目标仓库基线与 3–5 道隐藏契约题构造**：
     - 在隔离工作区/worktree 中基于 `kubernetes/kubernetes` 与 `kubernetes/enhancements`（冻结提交）挑选 **3–5 道 SIG Apps 隐藏契约题**（覆盖路径 A 真实 Bugfix PR / 路径 B 公开测试降级，且**必须包含至少 1 道路径 C 私有改写契约题**，防止模型靠预训练记忆背出答案）；
     - 同步准备可复现 Go 评测脚本（复用本地 `GOCACHE`/`GOMODCACHE` + `git worktree`，严格区分公开基础测试与隐藏契约测试，隔离未来提交与公网泄题）。
   - **子阶段 P2.2 · Oracle 双组对照实验与止损判定**：
     - 仅跑两组对照：**组 A（原生 Codex，不提供 KEP）** vs **组 B（Oracle：人工精准贴入对应 KEP 规范父段原文）**，每题至少跑 2 次看稳定性；
     - **过关标准（Gate）**：稳定复现“原生组改错隐藏契约、Oracle 组给对 KEP 片段后公开与隐藏测试全绿”；若某题原生组已靠局部代码/预训练直接全绿或 Oracle 组仍失败，则立即调整题库与提示，直至止损校验成立再进入阶段 3（全量 `keps/sig-apps/` 噪音语料 + LLM 路由/冲突复核）。
