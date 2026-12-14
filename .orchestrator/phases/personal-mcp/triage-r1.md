# Strata Personal · R1 审查分诊裁决（`triage-r1.md`）

审查报告：`/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/review-r1.md`（基线 `personal@87f62d1`）

## 分诊总览
- **接受并要求 Worker 修复（全部 2 高 + 5 中）**：`H-01`、`H-02`、`M-01`、`M-02`、`M-03`、`M-04`、`M-05` —— 经独立研判，全部 7 项均为真实正确性/数据安全/契约/上手体验缺陷，且最小修复均简洁无过度设计。
- **保留为低风险非阻塞后续注意（3 低）**：`L-01`（UTF-8 BOM）、`L-02`（显式 ID C1 控制字符）、`L-03`（Codex 用例探针结果与来源过滤）—— 不扩大本轮修复范围，留作后续优化备忘。

## 逐项裁决与最小修复约束

1. **`H-01`（接受 · 高风险）**：`data_dir` 与 `docs_dir` 重叠导致物化副本 `objects/<hash>/doc.md` 被扫回成现行文档并持续增殖。
   - **裁决**：写前预检（配置/绑定校验）按 `resolve()` 真实路径核对 `docs_dir` 与 `data_dir`：若 `docs_dir` 位于 `data_dir` 内（含相等）直接报错；若 `data_dir`（或 `data_dir/objects`）位于 `docs_dir` 内且其相对 `docs_dir` 路径不含默认跳过的隐藏目录段（`.` 开头），写前直接拒绝并给出迁移到 `docs_dir` 之外或隐藏目录（如 `.strata-data`）的提示。保持 `docs_dir=.` + `data_dir=.strata-data` 等合法隐藏目录组合可用。补离线与 G3 回归（含已有重叠配置与连续同步验证）。
2. **`H-02`（接受 · 高风险）**：已绑定但 PG 无业务行的空工作区可接管后来被其他项目写入的同名默认 Milvus 集合并删掉其向量。
   - **裁决**：向集合校验显式区分“PG 无任何业务行（`not previous`）”与“PG 有未发布待办行（`previous` 非空但 `published=False`）”；只要 `not previous` 且目标 Milvus 集合非空，即使工作区已绑定，也在初始化与任何写入前直接拒绝接管；保留“已有未发布待办行”的合法中断重跑。补离线与双独立 PG 共享空集合的 G3 回归，确认项目 B 向量完整无损。
3. **`M-01`（接受 · 中风险）**：目录排除模式（如 `**/test*/`）误将已删除文件 `adr/test-plan.md` 判为受目录保护而不清理。
   - **裁决**：`confirmed_missing` 仅对严格祖先目录段（`parts[:-1]`）检查 `matches_directory`，完整文件路径仅按文件匹配规则与已记录排除集合判定。补离线与 G3 成对测试（`adr/test-plan.md` 删除后应清理、`adr/test-plan/x.md` 因目录排除保留）。
4. **`M-02`（接受 · 中风险）**：悬空显式相对路径（如 `./new.md`）经归一化存为 `"new.md"` 后，被取代链与 1-hop 误解释为无关文档的 `id: new.md`。
   - **裁决**：保留悬空引用与来源失效语义，同时无歧义区分已解析 `doc_id` 与未解析显式相对路径（如拒绝用户显式 `id` 以 `./` 或 `../` 开头，并将悬空显式路径保留带 `./` 前缀或专用不可碰撞标记，确保 `current_replacements` 与 1-hop 绝不对未解析路径发起对无关 `doc_id` 的关系检索）。补 `./` 与 `../` 悬空撞名回归。
5. **`M-03`（接受 · 中风险）**：`yaml.safe_load` 静默折叠 Frontmatter 与 `kep.yaml` 中的重复键，覆盖无效状态或失效声明。
   - **裁决**：实现局部 `_UniqueKeySafeLoader(yaml.SafeLoader)` 在构造映射时拒绝重复键（报出文件路径与冲突键名），覆盖 Frontmatter 与相邻 `kep.yaml`；补重复 `status` 与重复 `superseded_by` 写前拒收（无绑定/删除/发布）测试。
6. **`M-04`（接受 · 中风险）**：首次 `query` 取消与清理失败（如 `cuda.empty_cache()` 或关闭回调异常）同时发生时，`CancelledError` 被次生异常覆盖并转成 `SERVICE_ERROR`。
   - **裁决**：在 `open_embedding`/`open_reranker` 与 `resource_stack` 退场路径中，捕获当前因 `CancelledError` 触发的清理，继续逆序完成剩余清理，将次生错误类型以 `cancelled.add_note(...)` 保留后重新抛出原始 `CancelledError`；非取消正常退场时的关闭异常仍按原契约传播。补取消叠加清理失败且随后可重试的离线回归。
7. **`M-05`（接受 · 中风险）**：`README.md` 快速上手第二步未导出与 `stdio` 示例一致的绝对 `STRATA_DATA_DIR`，按教程切 `stdio` 会触发 `WorkspaceBinding` 失配。
   - **裁决**：统一 `README.md` 中 `ingest`/`status`/HTTP/`stdio` 全部步骤的 `STRATA_DOCS_DIR` 与绝对 `STRATA_DATA_DIR` 环境变量，并明确说明已绑定工作区需沿用最初的绝对路径。
8. **`L-01`、`L-02`、`L-03`（保留为低风险非阻塞注意）**：本轮不扩大范围，记入 `phase-summary.md` 后续注意。
