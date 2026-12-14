# [TASK_ID: personal-worker-impl] 在 `personal` 分支实现 Strata Personal 简化无权限个人 MCP 工具

你正在离线沙箱（`network_access=false`）担任 Strata 项目的实现工程师（Worker）。请在**当前 `personal` 分支**（严禁切到 `main`、严禁修改 `vendor/AtlasRAG`、严禁 `git push`）完整落实已通过三轮架构终审的设计定稿 `design-final.md`。

## 必读文档
1. `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/design-final.md`（**唯一权威实施规格**，含 §8 三条终审实施备忘）
2. 参考现有代码基线：`src/strata/`、`tests/`、`deploy/`、`pyproject.toml`、`AGENTS.md`、`README.md`

## 严格红线
1. **分支与 vendor 红线**：
   - 确认当前分支为 `personal`（不要修改 `main`）；
   - **`vendor/AtlasRAG` 严禁任何改动**（保持 `strata/m1@ddaddf0` 完全干净）；
   - **禁止 `git push`**，只需在 `personal` 分支完成本地 commit。
2. **彻底移除企业权限与 Redis 缓存残留**：
   - 删除 `src/strata/auth.py`、`src/strata/cache.py` 及对应企业权限/撤权测试（`tests/test_probe_and_acl.py`、`tests/test_cache_and_mcp.py`、`tests/test_e2e_revocation.py` 等旧测试改为个人版对应测试，不留死代码或未引用旧测试）；
   - 移除 `pyproject.toml` 中对 `pyjwt` 的直接依赖，添加 `[project.scripts]`：`strata = "strata.cli:main"`（并重新以离线可编辑方式确认 `strata` CLI 或 `python -m strata` 可运行；注意离线沙箱无外网，切勿执行联网 `uv sync`）；
   - 移除旧企业版部署文件：`deploy/Dockerfile`、`deploy/Dockerfile.dockerignore`、`deploy/docker-compose.gpu.yml`，保留并精简 `deploy/docker-compose.yml`（`name: strata-personal`，仅 `postgres`/`etcd`/`minio`/`milvus` 四服务，全部端口仅绑 `127.0.0.1`，无 Redis/ingress/sandbox/必填环境变量）。
3. **严格对齐 `design-final.md` 全部关键不变量**：
   - **空库首建（P0-01）**：Alembic 迁移显式向 `ATLASRAG_POSTGRES_DSN` 传同一 DSN；首次绑定与 `DomainSecurityRepository.ensure_domain("strata-personal")` 同事务提交；检索用 `ClassificationLevel.PUBLIC_INTERNAL`，写入用 `classification_rank()` 即 `0`。
   - **通用解析与预检（P0-02 / P0-04 / P0-05 / P1-01 / P1-02）**：
     - 纯 Markdown / YAML Frontmatter / 相邻 `kep.yaml` 三级兼容；
     - 仅 `status` 键缺失默认 `active`，`status:`/`status: null`/空串/非字符串报错；未知非空字符串归 `draft` 并输出含文件与原始值的 warning；`replaces` → `supersedes`（不使来源失效），`superseded-by` → `superseded_by`；
     - 规范章节路径、角色与切分**仅由 Markdown 字节与原文 stem 决定**（绝不取 `doc.md` 或外部 `kep.yaml.title`）；
     - 三界限子段切分（UTF-8 `<= 60_000`、Qwen `<= 7_800`、BGE `<= 5_500`，优先按 `\n`，超长单行按字符二分保留同一行号，无缝覆盖父文并通过 `validate_chunk_set`）；
     - 统一 POSIX 路径与分段 glob 匹配器（拒绝绝对路径/`\`/`..`/非独立 `**`，`src/**/*.py` 四例 `T/T/T/F`，`src/auth/` 不命中 `src/authz/`）；
     - 两遍扫描、全局唯一 ID（含派生冲突如 `a.md` vs `a/README.md`）、越界软链（含 `kep.yaml`）、读错误写前中止；
     - 冲突旧行整批判定严格服从排除/跳过保护与 `--no-sync` 拒绝规则。
   - **单写者、四元组工作区绑定与可恢复同步（R2-P0-01 ~ R2-P0-04 / R2-P1-01）**：
     - 持独立 PG 会话锁覆盖扫描到清理；
     - 首次绑定晚于全部预检与 Milvus 集合安全探查（仅确认不存在视作缺失，连接错误中止；新库拒接非空集合，已有发布记录拒接空/缺失集合）；
     - 3c 按 `building_revision_id` 判定候选，异目标先 `reset_stale_candidate` 再重读从头分支；`READY/current==R` 用 Strong `iter_revision_projection(D, R)` 精确区分跳过 / `upsert_structured_metadata_in_place`（零嵌入）/ `reconcile_current(D)`（显式供应待发布投影）；
     - `BuildRequest` 填 `expected_pipeline_fingerprint` 与 `expected_revision_id`，`runner` 填 `initial_security`，仅接受 `outcome == "READY"` 且 `(D, R)` 匹配；
     - 3d 复核后调 `cleanup_non_current(D)` 并用 Strong `iter_document_projection(D)` 确认整文档仅余 `R`；
     - 3e 单事务清旧修订 PG 行（`strata_personal_chunks` → `chunks` → `document_elements`）+ 写新 `strata_personal_chunks` + `update_security_metadata(..., updated_at=datetime.now(UTC))` + `published=TRUE`；
     - 整档删除按“置不可见 → Milvus 删除 + Strong 归零 → 幂等删本地物化副本 → 单事务删 PG”执行。
   - **确定性检索管线（R2-P1-03）**：
     - 移除 `router.py` / `verifier.py` 及 `CONFLICT_DETECTED` 死代码；4 态 `OK` / `INSUFFICIENT_EVIDENCE` / `EXPIRED_OR_DRAFT_ONLY` / `SERVICE_ERROR`；
     - 空候选池在重排前直接返回 `()`；仅非空送排池断言 `ordering == RERANKER`；实际 `(question, child)` BGE 超 8192 或召回 `UNAVAILABLE` / 重排降级均返全空 `SERVICE_ERROR`；未评分尾部跳过；`see_also` 1-hop 与 `superseded_by` 取代链严格复用当前 `mode`/角色/发布/阈值（`active→draft` 绝不回流）；原子父段预算不截断；支持单次传入 `include_alternatives` 与 `token_budget`（`[100, 16000]`）。
   - **双传输协议 MCP Server & CLI（P0-06 / P0-07 / P1-03 / R2-P1-04）**：
     - CLI `src/strata/cli.py`（`strata ingest`、`strata status`、`strata serve`）及 `python -m strata`；
     - 双传输共享无 HTTP slot 的工具注册与 `_StrictToolArgsMiddleware`（额外字段 `-32602`）；
     - HTTP 免鉴权，严格限制回环监听（`127.0.0.1`/`localhost`/`::1`，默认 IPv4+localhost+`[::1]:*` 白名单），拒绝 `0.0.0.0`/`::`/局域网地址，保留 `/healthz` 与 L-01 超限降级小包；
     - `stdio` 直接使用 `MCPServer.run(transport="stdio")`，真正懒加载（`initialize` 不连 PG/Milvus、不导入重依赖；`probe` 按需开 PG；首次 `query` 在锁内用局部 `AsyncExitStack` 原子初始化并移交 Milvus+模型，失败回收可重试且不破坏 PG，取消清理后传播，EOF 退出逆序各关一次）。
   - **文档与规则**：同步更新根目录 `AGENTS.md`（个人版通用 Tier 1 规则）与 `README.md`（3 步上手、多项目配置组、HTTP & stdio Codex 配置、Frontmatter 速查表、CUDA 要求声明）。

## 测试与离线门禁要求
1. 编写覆盖 `design-final.md` §7 全部 G1 离线单测（含真实子进程 `stdio` 握手/纯 PG probe/失败重试/取消/EOF 测试、所有同步状态机与投影/冲突/排除保护离线单测、三界限拆段、glob 匹配、HTTP 回环限制与 L-01）以及标记 `@pytest.mark.integration` 的 G3 宿主机真栈 E2E 测试（含空库首建、全套同步、故障注入恢复、防串库、双传输测试，供 Orchestrator 在宿主机真栈运行）。
2. 在离线沙箱执行并确保全绿：
   - `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q`（全部非 integration 离线单测全绿、0 warning/fail）
   - `.venv/bin/python -m ruff check src tests`
   - `.venv/bin/python -m mypy src`
   - `docker compose -f deploy/docker-compose.yml config -q`（空环境变量下校验四服务 Compose）
   - `git diff --check`、`git -C vendor/AtlasRAG status --short --branch`（确认 vendor 零改动）
3. 完成后在 `personal` 分支做干净的本地 `git commit`（暂存业务源码、测试、部署、文档改动；不要暂存 `.orchestrator/` 下的过程文档）。

## 输出要求
- 将实现报告写入：`/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/worker-report.md`
- 报告需列明：变更文件清单、删除文件清单、提交 SHA、离线 G1/G2 实测结果与命令输出、以及交接给 Orchestrator 在宿主机执行的 G3 真栈验收命令。
- 完成后仅简要汇报报告路径、提交 SHA 与测试摘要。
