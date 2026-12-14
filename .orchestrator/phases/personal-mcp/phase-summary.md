# Strata Personal（`personal` 分支）阶段验收总结

- **分支与定位**：独立分支 **`personal`**（基于 `main@871e45b` 切出），面向个人开发者本地日常编码的**无权限简化版工程设计上下文 MCP 工具**。
- **状态**：G1–G3 全量门禁通过，Reviewer 终审（[review-r3.md](file:///home/melon/projects/Strata/.orchestrator/phases/personal-mcp/review-r3.md)）出具 **`# 总结论：通过`**（**0 高 / 0 中**，仅保留 3 项低风险非阻塞注意 `L-01`~`L-03`），已推送至 GitHub `origin/personal`，现暂停等待用户审核并放行切回 `main` 启动阶段 2（Oracle 止损校验）。
- **仓库状态**：
  - **Strata `personal`**：已推送至 `https://github.com/Melon235/Strata`（分支 `personal`，含实现 `49b9d7f`、CUDA/glibc 内存回收与 G3 适配 `45d83a5`/`18292d0`/`87f62d1`、R1 修复 `950c6ce`、R2 `M-06` 修复 `0de5741` 及本次结项归档提交）。
  - **Strata `main`**：完全未受影响，保持 `871e45b2fe0bf71a6e69163cb7d5487072d5b03a` 与 `origin/main` 同步。
  - **`vendor/AtlasRAG`**：**零改动**，保持 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3` 工作区干净。

---

## 1. 核心交付物（45 业务/测试/文档文件，+6204 / -11531 行，净精简 5327 行）

1. **彻底移除企业多租户权限与 Redis 缓存体系**：
   - 删除 `src/strata/auth.py`、`src/strata/cache.py`、`src/strata/pipeline/router.py`、`src/strata/pipeline/verifier.py`、`src/strata/ingestion/ingest_snapshot.py`、`src/strata/ingestion/kep_parser.py` 及旧企业部署文件（`deploy/Dockerfile`、`deploy/Dockerfile.dockerignore`、`deploy/docker-compose.gpu.yml`）；
   - `pyproject.toml` 移除对 `pyjwt` 的直接依赖并注册 CLI 命令 `strata = "strata.cli:main"`（同步支持 `python -m strata`）；零鉴权路径、零 Redis 连接、零必填密钥；
   - 内部复用 `vendor/AtlasRAG` v2-ACL 底座（固定内部单域 `strata-personal`、`ClassificationLevel.PUBLIC_INTERNAL` / rank `0`），对外零权限暴露。
2. **通用个人设计文档解析、路径匹配与两遍预检（`src/strata/ingestion/doc_parser.py`, `src/strata/paths.py`）**：
   - 三级兼容开箱即用：**纯 Markdown**（零配置可用）、**YAML Frontmatter**（`id`/`title`/`status`/`applies_to`/`see_also`/`supersedes`/`superseded_by`/`version`）、以及向下兼容相邻 **`kep.yaml`**（含 `replaces → supersedes` 方向一致）；
   - 拒绝重复 YAML 键（局部 `_UniqueKeySafeLoader`）、显式空 `status: null`/空串、派生 ID 冲突（如 `a.md` vs `a/README.md`）与越界软链（含 `kep.yaml`）；未知非空状态保守归 `draft` 并输出告警；
   - 规范章节路径与角色严格仅由 Markdown 字节与原文 stem 决定（外部 `kep.yaml.title` 仅作展示）；三界限子段安全拆段（60,000 字节 / 7,800 Qwen tokens / 5,500 BGE tokens，无缝覆盖父文并通过 `validate_chunk_set`）；
   - 统一 POSIX 相对路径与分段 glob 匹配器（支持精确路径、尾斜杠目录边界、`*` 与独立 `**` 段，精确处理目录排除保护与已删文件清理）。
3. **四元组工作区绑定与单写者可恢复增量同步（`src/strata/ingestion/schema.py`, `src/strata/ingestion/ingest.py`, `src/strata/adapters/atlasrag_adapter.py`）**：
   - 精简为 1 张绑定单行表（`strata_personal_workspace`，记录规范 `docs_root`/`data_dir`/`milvus_endpoint`/`milvus_collection`）+ 2 张业务表（`strata_personal_docs`、`strata_personal_chunks`）；
   - 单写者 PG 会话锁；严格检验原始 `config.docs_dir` 与 `docs_dir`/`data_dir` 重叠保护（支持 `.strata-data` 等隐藏目录）；写前完成全量两遍预检、冲突旧行整批判定（服从排除/跳过与 `--no-sync` 保护）及 Milvus 集合防串库探测（含已绑定空工作区拒接其他项目已填充集合）；
   - 支持未变 `reused`、纯 PG 元数据更新、仅状态变更原地 `upsert_structured_metadata_in_place`（零重嵌入）、`A→B(中断)→A` 重置后重读分支、单事务 PG 旧行清理与发布、以及“隐藏 → Strong 向量归零 → 删物化副本 → 删 PG”整档删除协议。
4. **确定性检索管线与双传输 MCP Server / CLI（`src/strata/pipeline/*`, `src/strata/mcp_server.py`, `src/strata/runtime.py`, `src/strata/cli.py`）**：
   - 双只读工具 `probe_design_constraints`（纯 PG 路径探针）与 `query_design_context`（Dense + BM25 + PG 精确 `symbols` 字面量匹配 → RRF → 8,192 上限防线 → BGE Cross-Encoder 重排 → 4A 现行闸门与限深取代链/1-hop 展开 → 原子父段 Token 预算，支持单次 `include_alternatives` 与 `token_budget` `[100, 16000]` 覆盖，4 态 `OK`/`INSUFFICIENT_EVIDENCE`/`EXPIRED_OR_DRAFT_ONLY`/`SERVICE_ERROR`）；
   - 双传输共享零 HTTP slot 的工具层与 `-32602` 严格参数拦截：
     - **免鉴权回环 Streamable HTTP**（严格限 `127.0.0.1`/`localhost`/`::1`，默认含 `[::1]:*` 白名单、`GET /healthz` 与 L-01 超限小包，默认启动预热）；
     - **原生 `stdio`**（`MCPServer.run(transport="stdio")`，冷启动零重依赖导入、纯 PG `probe` 免连 Milvus、首次 `query` 原子移交重资源、失败回收可重试、取消传播保护次生错误、退出逆序释放 CUDA 缓存并调用 Linux best-effort `malloc_trim(0)` 归还 glibc 空闲内存）；
   - 配套开箱个人基础设施 `deploy/docker-compose.yml`（`name: strata-personal`，仅 `postgres`/`etcd`/`minio`/`milvus` 四服务、零必填密钥、仅绑 `127.0.0.1`），以及全新个人版 `AGENTS.md` 与 `README.md`。

---

## 2. Gate 验收结果（最终代码提交 `personal@0de5741`）

| Gate | 验证内容 | 实测结果 | 证据文件 |
|---|---|---|---|
| **G1（离线）** | 全量离线单测 + 静态检查 + CLI 可编辑安装 + vendor 清洁度 | **通过**：`144 passed, 9 deselected`（0 fail/warn，含冷 `stdio` 0.802s 零重依赖握手、三界限拆段、同步/冲突/取消/回环全回归）；`ruff` 0 错；`mypy`（19 文件）0 错；`vendor/AtlasRAG` 干净（`strata/m1@ddaddf0`） | `worker-fix-r2.md`、`review-r3.md` |
| **G2（Compose）** | 空环境变量校验个人开发四服务 Compose | **通过**：`env -i PATH="$PATH" docker compose -f deploy/docker-compose.yml config -q` 退出 `0`，仅四服务且仅暴露 `127.0.0.1:15432` 与 `127.0.0.1:29530` | `review-r3.md` |
| **G3（宿主真栈 E2E）** | 真实 PG 17.8 + Milvus 2.6.20 + CUDA Qwen3/BGE + 真实 Codex CLI（`STRATA_TEST_CODEX=1`），覆盖全部 9 个唯一 E2E 用例（空库首建、全量增量同步、故障注入恢复、防串库、`H-01`/`H-02`/`M-01` 真栈回归、原生 `stdio` + 免鉴权 HTTP、`codex exec` 双工具调用） | **通过（9/9 唯一用例全通，PG 临时库与 Milvus 集合残留 0）**：`950c6ce` 两批去重覆盖 7/7 + 2/2（148.71s），`0de5741` 针对 `M-06` 定向复跑 2/2（100.46s）全绿；另实测 `strata ingest` / `strata status` CLI 全通 | `g3-integration-r4.log`、`g3-junit-r4.xml`、`g3-integration-r4-part2.log`、`g3-junit-r4-part2.xml`、`g3-r2-targeted.log`、`g3-r2-targeted.xml` |

---

## 3. 设计评审、审查闭环与低风险后续备忘

- **Advisor（3 轮收敛至 `0 P0 / 0 P1` 定稿 `design-final.md`）**：前置拦截了 `ClassificationLevel.PUBLIC_INTERNAL` 空库初始化、预计算投影、单写者可恢复状态机、`building_revision_id` 重置重读、外部 `kep.yaml.title` 与规范章节解耦、三界限 Token+字节子段切分、回环监听锁定及 `stdio` 原子资源移交。
- **Reviewer（3 轮收敛至 `# 总结论：通过`，0 高 / 0 中）**：
  - **R1** 提出 2 高（`H-01` 物化目录重叠、`H-02` 已绑定空工作区接管他项集合）+ 5 中（`M-01` 目录排除误保已删文件、`M-02` 悬空相对路径撞名无关 ID、`M-03` YAML 重复键、`M-04` 取消叠加清理失败覆盖 `CancelledError`、`M-05` `README.md` 快速上手路径不一致）+ 3 低；`triage-r1.md` 经独立研判全部采纳 2 高 + 5 中并保留 3 低为非阻塞。
  - **R2** 确认 2 高 + 5 中全部闭合，发现 1 项 `950c6ce` 引入的中风险回归 `M-06`（扫描未传原始 `config.docs_dir`）。
  - **R3** 确认 `0de5741` 彻底闭合 `M-06` 且无新增缺陷，出具 **`# 总结论：通过`**。
- **宿主机实测额外收获**：真栈测试捕获并修复了 Linux glibc arena 在卸载 Qwen3/BGE 后滞留 3.95 GiB RSS 的真实痛点（在 `_collect_model_memory()` 补充 Linux best-effort `malloc_trim(0)`，当场归还 2.16 GiB 内存，大幅提升 8GB 消费级笔记本日常使用体验）。
- **低风险非阻塞后续注意**：
  - `L-01`：带 UTF-8 BOM（`\ufeff---`）的 Frontmatter 会被当作普通正文；
  - `L-02`：显式 YAML 转义 ID 中的 C1 控制字符未按 Unicode `Cc` 拦截；
  - `L-03`：G3 `codex exec` 测试仅断言探针工具完成与查询引用，未额外按服务名断言探针返回内容（HTTP 与 `stdio` 用例已分别核验探针返回）。

---

## 4. 下一步工作草案（切回 `main` 启动阶段 2 · Oracle 止损校验）

经你审核放行 `personal` 分支成果后，我将切回 **`main@871e45b`** 启动已获批的**阶段 2（Oracle 止损校验）**（依据 `docs/strata_design_v0_3.md` §7.2 & §8）：
- **P2.1 · K8s SIG Apps 隐藏契约题库与 Go 评测脚手架**：
  - 环境确认：当前宿主机尚未安装 `go` 工具链（已确认 814 GiB 可用磁盘），将按方案采用本机固定版本 Go（或容器内挂载持久化 `GOCACHE`/`GOMODCACHE`）+ `git worktree` 复用构建缓存；
  - 围绕 `kubernetes/kubernetes` 与 `kubernetes/enhancements` 冻结提交构造 **3–5 道高质量 SIG Apps 隐藏契约题**（覆盖路径 A 真实 Bugfix PR / 路径 B 公开测试降级，且**含至少 1 道路径 C 私有改写契约题**防预训练记忆污染），配套严格防泄题隔离与自动化判题脚本。
- **P2.2 · Oracle 双组对照止损实验**：
  - 仅跑 **原生 Codex（不给 KEP） vs Oracle（人工精准贴入正确 KEP 父段原文）**（每题至少 2 次），验证“原生改错隐藏契约、Oracle 组公开+隐藏测试全绿”的止损 Gate 成立后再进入阶段 3。
