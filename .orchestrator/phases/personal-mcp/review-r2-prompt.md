# [TASK_ID: personal-review-r2] 复审 Strata Personal R1 修复提交（`950c6ce`）与全量 9/9 G3 宿主机实证

你正在离线沙箱（`network_access=false`）担任 Strata 项目的代码审查员（Reviewer）。请复审 Worker 针对 `review-r1.md` 与 `triage-r1.md` 提交的 R1 修复（2 高 + 5 中），以及宿主机在 `950c6ce` 上完成的全量 9 项 G3 端到端实证日志，确认全部已采纳高/中风险是否完全闭合且未引入新缺陷。**不要修改任何业务源码或提交 git**，仅将复审报告写入指定路径。

## 审查对象
- 分支与提交：`personal@950c6ce82fdf670696e2ac284468e238c9e661da`（父提交 `87f62d19c26ada5b4b62f671b68a305d65f07ba9`；差异 `git diff 87f62d1..950c6ce`）
- `vendor/AtlasRAG` 仍应保持 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3` **零改动**，`main` 仍为 `871e45b`。

## 必读材料与宿主机实证归档
1. `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/review-r1.md`（首轮发现：H-01, H-02, M-01~M-05, L-01~L-03）
2. `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/triage-r1.md`（分诊裁决：全部 2 高 + 5 中采纳修复，3 低维持非阻塞）
3. `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/worker-fix-r1.md`（修复报告与离线验证）
4. **宿主机 `950c6ce` 全量 9/9 G3 端到端实证（两批覆盖全部 9 个唯一用例，零代码改动）**：
   - `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/g3-integration-r4.log` 与 `g3-junit-r4.xml`：前 7 项（含新增 `H-01`、`H-02`、`M-01` 真栈回归）**7/7 PASSED**；第 8–9 项因 7.6 GiB WSL2 宿主机连续跑满 7 轮后 Milvus 容器在 `15:43:06Z` 瞬时重启（`RestartCount=7`）报连接拒绝。
   - `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/g3-integration-r4-part2.log` 与 `g3-junit-r4-part2.xml`：清理残留集合后在同一提交 `950c6ce` 上独立复跑第 8–9 项（`test_live_http_and_unassisted_stdio_cite_frozen_bytes` + `test_host_codex_exec_uses_both_personal_tools`），**2/2 PASSED in 148.71s**，`LEFTOVER_PG_DBS: none`，`LEFTOVER_MILVUS: []`。

## 复审重点
1. 逐项核实 7 项已采纳的高/中风险是否完全闭合、回归测试真实有效且无新引入高/中风险：
   - `H-01`：`docs_dir`、`data_dir` 与 `data_dir/objects` 真实路径重叠预检与隐藏目录放行逻辑，及离线 + G3 连续同步回归；
   - `H-02`：`has_docs=bool(previous)` 区分已绑定空库与未发布待办行，及离线 + 双独立 PG 库共享空集合 G3 回归；
   - `M-01`：`confirmed_missing` 仅对严格祖先目录检查目录排除模式，及离线 + G3 `adr/test-plan.md` 与 `adr/test-plan/x.md` 成对回归；
   - `M-02`：保留 `./`/`../` 路径命名空间区分悬空显式相对路径与合法 `doc_id`，取代链与 1-hop 不对未解析路径发起无关 ID 检索；
   - `M-03`：局部 `_UniqueKeySafeLoader` 在 Frontmatter 与 `kep.yaml` 拒绝重复键（且兼容正常 YAML merge 顺序）；
   - `M-04`：`runtime.py` 取消退场保留原始 `CancelledError`、继续逆序清理、次生错误记入 `add_note()`，且正常关闭错误仍传播；
   - `M-05`：`README.md` 快速上手与 Codex `stdio` 示例对齐同一组绝对 `STRATA_DOCS_DIR` 与 `STRATA_DATA_DIR`。
2. 尊重 `triage-r1.md` 对 `L-01`、`L-02`、`L-03` 的非阻塞裁决；独立运行离线 `pytest`、`ruff`、`mypy`、Compose 静态校验、`git diff --check` 与 `vendor/AtlasRAG` 清洁度检查。

## 输出要求
- 将复审报告写入：`/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/review-r2.md`
- 报告首行给出 `# 总结论：通过` 或 `# 总结论：需修正`。
- 完成后仅简要汇报报告路径、残余高/中风险数量与总结论。
