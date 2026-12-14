# [TASK_ID: personal-review-r1] 审查 Strata Personal（`personal` 分支）全量实现与 G1–G3 宿主机实证

你正在离线沙箱（`network_access=false`）担任 Strata 项目的代码审查员（Reviewer）。请严格对照定稿设计 `design-final.md`，审查 `personal` 分支当前提交 `87f62d19c26ada5b4b62f671b68a305d65f07ba9`（相对 `main@871e45b2fe0bf71a6e69163cb7d5487072d5b03a` 的全部改动）以及宿主机已完成的 G1–G3 实证日志。**不要修改任何业务源码或提交 git**，仅将审查报告写入指定路径。

## 审查对象
- 分支：`personal@87f62d19c26ada5b4b62f671b68a305d65f07ba9`（基线 `main@871e45b`；`git diff 871e45b..87f62d1`）
  - `49b9d7f`：`Personal: add local Markdown sync and dual-transport MCP`
  - `45d83a5`：`Personal: release CUDA models before stdio integration tests`
  - `18292d0`：`Personal: allow longer stdio teardown timeout for CUDA integration test`
  - `87f62d1`：`Personal: trim glibc arenas after model unload and pass stdio eager flag`
- `vendor/AtlasRAG` 应保持 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3` **零改动**。

## 必读材料与宿主机实证归档
1. `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/design-final.md`（三轮 Advisor 终审定稿，含 §8 实施备忘）
2. `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/worker-report.md`、`worker-fix-g3.md`、`worker-fix-g3-r2.md`、`worker-fix-g3-r3.md`
3. `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/g3-integration-r3.log` 与 `g3-junit-r3.xml`（在 `87f62d1` 上宿主机真实 PG 17.8 + Milvus 2.6.20 + CUDA Qwen3/BGE + 真实 `codex exec` 全量跑通：**6 passed in 736.41s**，`LEFTOVER_PG_DBS: none`，`LEFTOVER_MILVUS: []`）

## 审查重点
1. **严格对照 `design-final.md` 逐项核查**：
   - §1 权限/缓存/企业遗留清理：`auth.py`/`cache.py`/`router.py`/`verifier.py` 及 `pyjwt` 直接依赖是否彻底清除，无鉴权或 Redis 路径残留，四服务 Compose（`name: strata-personal`）无必填密钥且仅绑 `127.0.0.1`；
   - §2 通用 Markdown/Frontmatter/`kep.yaml` 解析与预检：状态缺失 vs `status: null`/空串 vs 未知状态归 `draft`+告警、`replaces→supersedes` 方向、规范章节仅依赖 `.md` 与原文 stem、三界限子段拆段（60,000B / 7,800 Qwen / 5,500 BGE）及 `validate_chunk_set`、POSIX 分段 glob（含 `**` 与目录边界）、两遍关系解析、派生 ID 冲突与越界软链（含 `kep.yaml`）写前拒收；
   - §3 工作区四元组绑定与可恢复同步：单写者会话锁、首次绑定晚于预检并与 `ensure_domain` 同事务提交、Milvus 集合安全探测防串库与空集合拒复用、冲突旧行整批判定服从排除/跳过保护与 `--no-sync` 拒删、`building_revision_id` 异目标重置后重读分支、Strong `iter_revision_projection(D, R)` 与原地更新/修复、`BuildRequest` 校验 `READY` + `(D, R)`、`cleanup_non_current` + Strong 整档复核、单事务 PG 旧行清理与 `updated_at=UTC`、整档删除顺序；
   - §4 确定性检索管线：空池早退、实际送排配对超 8192 及召回/重排降级返全空 `SERVICE_ERROR`、未评分尾部跳过、4A 硬闸门、`superseded_by` 取代链与 `see_also` 1-hop 过滤不回流非现行、原子父段预算、单次 `include_alternatives`/`token_budget` 护栏；
   - §5 双传输 MCP & CLI：共享无 HTTP slot 工具层与 `-32602` 校验、HTTP 严格回环限制与 IPv6 `[::1]:*` 白名单及 L-01 超限小包、`stdio` 原生管道与分阶段懒加载/原子资源移交/失败可重试/取消清理/EOF 逆序关闭、`_collect_model_memory()` 显存与 glibc `malloc_trim(0)` 安全性（绝不触发冷启动 `import torch`）。
2. **独立离线复核**：
   - 在沙箱运行 `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -p no:cacheprovider -q`、`.venv/bin/python -m ruff check --no-cache src tests`、`.venv/bin/python -m mypy --cache-dir=/dev/null src`、`env -i PATH="$PATH" docker compose -f deploy/docker-compose.yml config -q`、`git diff --check 871e45b..87f62d1` 与 `vendor/AtlasRAG` 清洁度检查；
   - 核对 `g3-integration-r3.log` 与 `g3-junit-r3.xml` 用例覆盖与真实断言强度。
3. **务实分级**：严格区分 **高风险必须修正** / **中风险建议修正** / **低风险后续注意**，避免过度设计。

## 输出要求
- 将审查报告写入：`/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/review-r1.md`
- 报告首行给出 `# 总结论：通过` 或 `# 总结论：需修正`。
- 完成后仅简要汇报报告路径、高/中/低风险数量与总结论。
