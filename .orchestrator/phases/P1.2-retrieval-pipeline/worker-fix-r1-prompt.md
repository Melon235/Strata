# [TASK_ID: P1.2-worker-fix-r1] 修复 Strata P1.2 审查 R1 接受的 5 项问题（H-01, H-02, M-02, M-03, M-04）

你正在离线沙箱（`network_access=false`）担任 Strata 项目的实现工程师（Worker）。请基于分诊结论，精准修复 `review-r1.md` 中被接受的 5 项问题，**切勿修改已明确忽略的 M-01，切勿改动 `vendor/AtlasRAG`**。

## 必读文档
1. `/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/triage-r1.md`（权威分诊清单与逐项最小修复要求）
2. `/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/review-r1.md`（背景上下文）

## 需要落实的 5 项修复
1. **H-01（`src/strata/models.py` + 离线单测）**：
   - `find_referenced_kep_ids(text, candidate_kep_ids)`：对 `candidate_kep_ids`（观察已声明的关系编号集合）按词边界匹配独立数字 `(?<![A-Za-z0-9_]){num}(?![A-Za-z0-9_])`，同时与 `extract_all_kep_references(text)` 取并集后再与 `candidate_kep_ids` 求交。
   - `extract_all_kep_references(text)`：补齐共享 `KEP-` 前缀的并列编号（如 `KEP-3329/3939`、`KEP-3329/KEP-3939`、`KEP-3329 / 3939`）。
   - 单测覆盖：反向 ACL（仅授 3939、无 3329）下使用冻结 `KEP-3939/README.md:328–333`（含 `"In 3329, ..."`）真实子段验证该子段在送入 BGE 前被整段剔除且回执仅保留已授权源 3939；同 KEP 双父段冲突摘要含 `KEP-3329/3939` 时被拒绝并转 `AUTH_OR_SERVICE_ERROR`。
2. **M-02（`src/strata/models.py` + 离线单测，与 H-01 一并改正则）**：
   - 将 `_KEP_REFERENCE` 的目录简写分支收紧为连字符后 slug 必须以 ASCII 字母开头（如 `(?<![A-Za-z0-9_])([0-9]+)-[a-z][a-z0-9-]*`），避免把冻结 `KEP-3329/README.md:371` 中的 `"40-42"` 误识别为 `KEP-40`，同时保留显式 `KEP-xxxx`、并列编号与 `/keps/<sig>/<num>` 规范路径识别。
   - 单测覆盖：包含冻结 `"40-42"` 退出码区间的合法冲突正例返回 `CONFLICT_DETECTED`，同时保留未选 KEP 引用的拒绝用例。
3. **H-02（`src/strata/adapters/atlasrag_adapter.py` + 离线单测）**：
   - 保留 `_read_security_and_authorized` 拿锁后的首次 `now < exp` 检查；在 `_read_gate` 完成全部异步授权查询与逐依赖核对后、`yield conn, authorized` 前再次使用 `self._clock()` 复核 `if not self._clock() < ctx.principal.expires_at_epoch_seconds: raise McpAuthenticationError("Bearer token has expired.")`。
   - 补充可控时钟单测：授权行读取前 `now < exp`、读取后恰好 `now >= exp`，分别断言 `hold_verifier_gate`（verifier 零派发）与 `revalidate_before_publication`（全空 `AUTH_OR_SERVICE_ERROR`）。
4. **M-03（`tests/test_probe_and_acl.py`）**：
   - 新增离线参数化测试，保留真实 `StrataService` 与真实 `AtlasRagAdapter.search_children`，在底层 provider 层分别注入：Dense `UNAVAILABLE`、BM25 `UNAVAILABLE`、`reranker=None`、未初始化 `BgeRerankerProvider(device="cuda")`、以及返回降级池的 reranker，统一断言全空 `AUTH_OR_SERVICE_ERROR`、`stamp is None`、空 `dependencies`；并加一条正常空召回对照断言 `INSUFFICIENT_EVIDENCE`。
5. **M-04（`src/strata/config.py` + 离线单测）**：
   - 在 `load_strata_config` 中，当目标 `(repo, commit)` 与 `manifest.default_target_code` 不同时，要求 `env` 同时显式提供 `STRATA_TARGET_COMMIT`、`STRATA_TARGET_COMMIT_TS` 与 `STRATA_TARGET_VERSION`，缺任一项即抛 `ValueError`（保留 `STRATA_TARGET_VERSION` 校验与完整三元组覆盖支持）。
   - 补充只改 `STRATA_TARGET_COMMIT`（及缺 `TS` / 缺 `VERSION` / 只改 `REPO`）报错、完整切换通过的单测。

## 明确不要做的事
- **不要修改 M-01**：保持 `search_children` 中本地 BGE rerank 在 `_read_gate` 退出后调用，不要将 PG 事务/共享锁横跨 GPU 信号量。
- **不要修改 `vendor/AtlasRAG`**。

## 验证与提交
1. 运行全部离线门禁并确保 0 失败 0 告警：
   - `/home/melon/projects/Strata/.venv/bin/python -m pytest`
   - `/home/melon/projects/Strata/.venv/bin/python -m ruff check src tests`
   - `/home/melon/projects/Strata/.venv/bin/python -m mypy src`
   - 确认 `git -C vendor/AtlasRAG status --porcelain --untracked-files=all` 为空。
2. 在 Strata 主仓 `main` 分支提交干净的 git commit（不要提交 `.orchestrator/` 下文件）。
3. 将修复报告写入：`/home/melon/projects/Strata/.orchestrator/phases/P1.2-retrieval-pipeline/worker-fix-r1.md`，列出 commit SHA、逐项改动文件:行号、以及离线门禁实测结果。
4. 完成后仅简要汇报报告路径、commit SHA 与测试统计。
