# [TASK_ID: personal-worker-fix-r1] 修复 Strata Personal R1 审查采纳的 2 高 5 中问题

你正在离线沙箱（`network_access=false`）担任 Strata 项目的实现工程师（Worker）。请在当前 **`personal` 分支**（基线 `87f62d1`，严禁切到 `main`、严禁修改 `vendor/AtlasRAG`、严禁 `git push`）严格按 `triage-r1.md` 修复 R1 审查采纳的全部 **2 项高风险（`H-01`、`H-02`）与 5 项中风险（`M-01` ~ `M-05`）**；`L-01`、`L-02`、`L-03` 维持非阻塞不扩大范围。

## 必读文档
1. `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/review-r1.md`（完整问题定位、触发场景与最小修正建议）
2. `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/triage-r1.md`（分诊裁决与逐项约束）

## 必须完成的 7 项修复与回归
1. **`H-01`（防物化副本与文档目录重叠）**：
   - 在写前预检（配置/绑定校验）按 `resolve()` 真实路径核对 `docs_dir` 与 `data_dir`：
     - 若 `docs_dir == data_dir` 或 `docs_dir` 位于 `data_dir` 之内，直接拒绝；
     - 若 `data_dir`（或 `data_dir/objects`）位于 `docs_dir` 之内且相对 `docs_dir` 路径不含默认跳过的隐藏目录段（`.` 开头，如 `.strata-data`），直接写前拒绝并给出将 `STRATA_DATA_DIR` 移出 `docs_dir` 或改用隐藏目录的清晰提示；
     - 注意不要误伤合法默认配置（如 `docs_dir=.` + `data_dir=.strata-data`）以及普通外部路径。
   - 补离线回归与 G3 真实同步回归（验证 `docs` + `docs/runtime` 被拒、合法隐藏目录连续同步两次仅有原始草案且默认查询无该草案正文）。
2. **`H-02`（已绑定无业务行工作区拒接后续被填充的 Milvus 集合）**：
   - 在 `ingest.py` 的集合校验中显式传入“PG 是否存在任何业务行（`has_docs = bool(previous)`）”，区分：
     - `not previous` 且集合非空（无论工作区是否已绑定！）→ 写前直接拒绝接管；
     - `previous` 非空但 `published=False`（上次构建/发布中断留下的待办行）→ 合法重放继续恢复；
     - `published=True` 且集合缺失或为空 → 继续拒绝复用。
   - 补离线回归与 G3 双独立 PG 顺序共享同一空集合回归（A 空目录首次绑定空集合 → B 写入 `intro.md` → A 新增不同 `intro.md` 同步被拒且 B 完整投影完好无损）。
3. **`M-01`（目录排除模式不误保护已消失同名文件）**：
   - 修正 `confirmed_missing`（及相关路径排除判定）：仅对严格祖先目录段（`parts[:-1]`）检查 `matches_directory`，末段完整路径按文件匹配规则及已记录的排除集合判断。
   - 补离线与 G3 成对测试：在 `**/test*/` 下，删除 `adr/test-plan.md` 被正常清理（不再残留），而 `adr/test-plan/x.md` 因目录排除继续保留。
4. **`M-02`（悬空显式相对路径不得被取代链/一跳误解释为 `doc_id`）**：
   - 保留悬空引用与来源失效语义，同时无歧义区分已解析目标 `doc_id` 与未解析显式相对路径（例如禁止显式 frontmatter `id` 以 `./` 或 `../` 开头，对未解析显式路径保留明确不可与任意 `doc_id` 碰撞的表示，确保 `current_replacements` 与 1-hop 展开绝不针对未解析路径去检索无关 `doc_id`）。
   - 补 `./new.md`、`../new.md` 悬空且与无关文档 `id: new.md` 撞名的取代链与一跳回归测试（断言不发起对该无关 ID 的关系检索，保持 `EXPIRED_OR_DRAFT_ONLY`）。
5. **`M-03`（拒绝 Frontmatter 与 `kep.yaml` 中的重复 YAML 键）**：
   - 实现局部 `_UniqueKeySafeLoader(yaml.SafeLoader)` 在构造映射时检测重复键并报错（含文件路径与冲突键名），用于 Frontmatter 与相邻 `kep.yaml`。
   - 补 Frontmatter 与 `kep.yaml` 重复 `status`、重复 `superseded_by` 的预检拒收回归（断言无绑定、无删除、无发布）。
6. **`M-04`（取消叠加清理失败时保留原始 `CancelledError`）**：
   - 在 `src/strata/runtime.py` 的 `open_embedding`/`open_reranker` 与 `resource_stack` 退场中：若退场由 `asyncio.CancelledError` 触发，继续逆序完成其余资源清理，将次生错误类型通过 `cancelled.add_note(...)` 附记后重新抛出原始 `CancelledError`（保证 `task.cancelled()` 语义且不被转成 `SERVICE_ERROR`）；正常退场时的清理异常仍按原契约传播。
   - 补取消叠加 `cuda.empty_cache()` 抛 `RuntimeError` 以及栈回调抛 `OSError` 的离线回归，断言最终仍传播原取消、资源已释放、随后可重试成功。
7. **`M-05`（统一 `README.md` 快速上手与 `stdio` 示例的绝对 `STRATA_DATA_DIR`）**：
   - 在 `README.md` 第二步起统一导出与 `stdio` 示例一致的绝对 `STRATA_DATA_DIR`（使 `ingest`/`status`/HTTP/`stdio` 共享同一四元组绑定），并说明已完成绑定的工作区需沿用最初的绝对路径。

## 离线门禁与提交要求
1. 跑通：
   - `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q`（全部离线单测含新增回归全绿，0 失败 0 告警）
   - `.venv/bin/python -m ruff check src tests`
   - `.venv/bin/python -m mypy src`
   - `env -i PATH="$PATH" docker compose -f deploy/docker-compose.yml config -q`
   - `git diff --check`、`git -C vendor/AtlasRAG status --short --branch`（确保 vendor 零改动）
   - `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest --collect-only -q -m integration tests/test_personal_integration.py`
2. 在 `personal` 分支做干净本地 commit（仅暂存源码、测试、README 改动，不要暂存 `.orchestrator/`，**禁止 `git push`**）。

## 输出要求
- 将修复报告写入：`/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/worker-fix-r1.md`
- 逐项列明 `H-01`、`H-02`、`M-01` ~ `M-05` 的修改定位、新增回归测试、提交 SHA 及离线校验结果。
- 完成后仅简要汇报报告路径、提交 SHA 与测试摘要。
