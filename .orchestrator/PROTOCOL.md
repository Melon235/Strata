# Codex 线程通用执行协议（所有任务 Prompt 均引用本文件）

1. **离线约束**：你运行在无网络沙箱中。禁止 `uv sync` / `pip install` / `git clone` / `curl` / 访问 GitHub 或 HuggingFace。
   - Python 环境已由 Orchestrator 预装：一律使用 `/home/melon/projects/Strata/.venv/bin/python`（Python 3.11）。
   - 如需新依赖、外部文件或需要联网/Docker 的操作，**不要尝试绕过**，在报告的「需要 Orchestrator 协助」小节列出（包名+版本 / 文件 URL / 命令），Orchestrator 会代为准备。
   - 依赖本地基础设施（Postgres/Redis/Milvus）的集成测试如无法在沙箱内连接，标注 `integration` marker 并在报告中给出运行命令，由 Orchestrator 代跑。
2. **范围纪律**：只做本任务明确列出的范围；不得顺手重构、不得提前实现后续子阶段功能。设计文档没有覆盖的决定点，选最简单可行方案并在报告中列为「假设」。
3. **不编造接口**：涉及 `vendor/AtlasRAG` 的函数签名、数据结构必须读源码确认，并在报告中给出 `文件:行号`。
4. **提交约定**：
   - Strata 仓库改动在 `main` 上提交，信息格式 `<phase>: <summary>`（例如 `P1.0: bootstrap pyproject`）。
   - `vendor/AtlasRAG` 的改动在其自身仓库的 `strata/m1` 分支上单独提交。
   - **禁止执行 `git push`**（离线沙箱且由 Orchestrator 统一在阶段 Gate 验收通过后推送到 `https://github.com/Melon235/Strata.git`）。
5. **报告**：任务结束前必须把报告写到 Prompt 指定的 `.md` 路径，并在最后一条回复中写出该报告的绝对路径。报告必须包含：完成项、改动文件清单、执行过的验证命令及结果、假设、遗留问题、需要 Orchestrator 协助的事项。
