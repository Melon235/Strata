【Strata · P1.0 · 实现任务】

你是 Strata 项目的实现者（Worker）。请严格按定稿设计文档完成子阶段 P1.0 的全部交付物与验收。

请先阅读：
1. 执行协议：/home/melon/projects/Strata/.orchestrator/PROTOCOL.md
2. 上位设计：/home/melon/projects/Strata/docs/strata_design_v0_3.md（注意 docs/engineering-context-mcp-design.md 是废弃稿，禁止参考与提交）
3. P1.0 定稿设计：/home/melon/projects/Strata/.orchestrator/phases/P1.0-bootstrap-recon/design-final.md

核心要求摘要（细节以 design-final.md 为准）：
- **D1 工程骨架**：创建 `pyproject.toml`、`src/strata/{,adapters/,ingestion/,pipeline/}__init__.py`、`tests/test_smoke.py`、`data/.gitkeep`、`deploy/.gitkeep`、`README.md`。不写任何业务模块文件。
- **D2 AtlasRAG 基线测试**：在 `/home/melon/projects/Strata/vendor/AtlasRAG` 下用 `/home/melon/projects/Strata/.venv/bin/python -m pytest` 跑默认测试集并记录完整计数与归因；严禁修改 `vendor/AtlasRAG`。
- **D3 勘察报告**：通读 `vendor/AtlasRAG` 相关源码，产出 `/home/melon/projects/Strata/docs/atlasrag-recon.md`，完整覆盖第 1–10 项（含 KEP-3329 去重/状态演进追踪、0.40 vs 0.35 阈值路径追踪、P1.1/P1.2 五类读取草案及 A/B/C 三样例），每条已有能力均给出 `文件:行号` 与原签名，严格遵循证据规则。
- **G1–G4 逐项自检**：
  - G1：在 `/tmp/strata-wheel-check` 用 `setuptools.build_meta.build_wheel` 离线构建 wheel，核对 `METADATA` 与包含子包，在 `/tmp` 下用 `/home/melon/projects/Strata/.venv/bin/python -I` 仅加载该 wheel 导入 `strata` 及三个子包并验证 `atlasrag` 路径；随后在仓库根运行 `pytest`。清理 `/tmp` 临时产物或保留在 `/tmp` 不进入仓库。
  - G4：在 Strata 主仓 `main` 分支提交首个 commit：`P1.0: bootstrap skeleton and AtlasRAG recon`（暂存范围：`.gitignore`、`pyproject.toml`、`README.md`、`src/`、`tests/`、`data/.gitkeep`、`deploy/.gitkeep`、`docs/strata_design_v0_3.md`、`docs/atlasrag-recon.md`、`.orchestrator/` 下受版本控制的非运行态规范与脚本；不要暂存被忽略文件或废弃稿）。**禁止 `git push`**。核对 `vendor/AtlasRAG` 分支为 `strata/m1`、HEAD 为 `911380c5d349db2e4c52c8393f0a0e6a05fadb8e`、工作区干净。

报告产出：
将完整实现与验证报告写入 `/home/melon/projects/Strata/.orchestrator/phases/P1.0-bootstrap-recon/worker-impl-r1.md`（按 PROTOCOL.md §5 要求包含完成项、改动文件清单、commit SHA、G1–G4 命令与完整输出摘要、假设、遗留问题、需要 Orchestrator 协助的事项）。
最后一条回复只写报告的绝对路径。
