# [TASK_ID: personal-worker-fix-g3-r2] 为真实 CUDA `stdio` 进程退场增加 `eof_timeout` 参数

你正在离线沙箱（`network_access=false`）担任 Strata 项目的实现工程师（Worker）。请在当前 **`personal` 分支**（基线 `45d83a5`，严禁切换 `main`、严禁改动 `vendor/AtlasRAG`、严禁 `git push`）做一处极小测试修复。

## 宿主机实测结果（`45d83a5`）
- 宿主机复跑 `test_live_http_and_unassisted_stdio_cite_frozen_bytes` 已证实你的显存回收修复完全生效：**HTTP、`stdio` `initialize`、`stdio` `probe_design_constraints`、`stdio` `query_design_context`（含精确行号与 SHA-256 断言）已 100% 通过！**
- 唯一失败点在 `tests/test_personal_mcp.py:360` 的 `teardown` 阶段：`stdio` 子进程在退出 lifespan 时释放 3.5 GiB CUDA 模型（`open_reranker` + `open_embedding` 析构与 `torch.cuda.empty_cache()` + Milvus/PG 关闭 + Python 进程退出）在 WSL2 驱动上实测耗时 6–10 秒，超过了硬编码的 `_STDIO_EOF_TIMEOUT = 8` 秒。

## 最小修复要求
1. 在 `tests/test_personal_mcp.py` 的 `stdio_process(*arguments, environ=None, eof_timeout: float | None = None)` 增加可选参数 `eof_timeout`（默认使用模块级 `_STDIO_EOF_TIMEOUT = 8`，保持离线单测紧超时与既有 monkeypatch 行为不变）。
2. 在 `tests/test_personal_integration.py` 的 `test_live_http_and_unassisted_stdio_cite_frozen_bytes` 调用 `stdio_process(...)` 时显式传入 `eof_timeout=30`（为真实 CUDA 模型卸载与进程退出留足余量）。
3. 无需修改任何 `src/` 业务源码。跑通 `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q`、`ruff check src tests`、`mypy src`、`git diff --check`、`git -C vendor/AtlasRAG status --short --branch`，并在 `personal` 分支本地 commit（仅暂存修改的两个测试文件，**禁止 `git push`**）。

## 输出要求
- 将简短修复报告写入：`/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/worker-fix-g3-r2.md`
- 完成后仅简要汇报报告路径、新提交 SHA 与离线测试摘要。
