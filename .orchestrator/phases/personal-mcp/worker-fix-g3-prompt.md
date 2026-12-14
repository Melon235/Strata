# [TASK_ID: personal-worker-fix-g3] 修复 `open_embedding`/`open_reranker` CUDA 显存释放与 G3 `stdio` 用例 8GB GPU 争用超时

你正在离线沙箱（`network_access=false`）担任 Strata 项目的实现工程师（Worker）。请在当前 **`personal` 分支**（基线 `49b9d7f`，严禁切换 `main`、严禁改动 `vendor/AtlasRAG`、严禁 `git push`）修复宿主机真实 G3 集成测试中暴露的 1 项真实问题。

## 宿主机 G3 实测现场与根因（已完整复现定位）
- 宿主机执行 `tests/test_personal_integration.py`（日志：`/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/g3-integration-r1.log`）：
  - **5/6 通过**（包含空库首建、全量增量同步、故障注入恢复、防串库、空集合拒接，以及 **真实 `codex exec` 双工具调用** `test_host_codex_exec_uses_both_personal_tools`！且 PG/Milvus 清理零残留）；
  - **仅 1 项失败**：`tests/test_personal_integration.py::test_live_http_and_unassisted_stdio_cite_frozen_bytes` 的 `stdio` `query_design_context` 等待 120s 超时（同一用例的 HTTP 部分已通过，`stdio` 的 `initialize` 与 `probe_design_constraints` 也已通过）。
- **独立复现确认根因**：
  - 宿主机为 **8GB 显存 RTX 3070 Laptop GPU**（桌面环境常驻 ~2.6 GiB，空闲约 5.3 GiB）。
  - 脱离 `pytest` 父进程单独运行 `python -m strata serve --transport stdio` 时，`initialize`、`probe_design_constraints`、`query_design_context` 与退出码 `0` 在 **15 秒内全部稳定通过**且 `stdout` 零杂讯。
  - 在 `pytest` 中超时是因为：
    1. `src/strata/runtime.py:201-217` 的 `open_embedding` 与 `open_reranker` 退出上下文时未释放 provider 模型引用和 PyTorch CUDA 缓存，导致 `live_http` 退出后仍在父进程保留约 3.6 GiB CUDA 缓存；
    2. 叠加模块级 `qwen` fixture 在父进程常驻的 ~1.3 GiB 显存，紧接着启动的子进程 `stdio_process` 再次加载 CUDA `Qwen3 + BGE` 时突破 8GB 物理显存边界，触发驱动系统内存换页，将加载拖慢至 `>120s` 且连 `finally` 中 `process.communicate(timeout=8)` 也二次超时掩盖了 `stderr`。

## 最小精确修复要求
1. **`src/strata/runtime.py`（生产显存回收）**：
   - 在 `open_embedding` 与 `open_reranker` 的 `finally:` 中释放模型对象（注意在不改动 `vendor/AtlasRAG` 的前提下，将 provider 实例的本地引用清掉，并在合适位置清理已缓存对象，例如将 `model._loaded = None` 如存在或释放局部变量后执行 `gc.collect()`，**且仅当 `"torch" in sys.modules` 且 `torch.cuda.is_available()` 时**调用 `torch.cuda.empty_cache()`，确保绝不在未加载 `torch` 的冷启动/纯 PG `stdio` 路径触发额外 `import torch`！）；
   - 这同时改善了真实用户退出/重试失败 `PersonalRuntime` 时的 8GB 消费级 GPU 显存归还行为。
2. **`tests/test_personal_integration.py`（避免 8GB GPU 父子进程双持 CUDA 显存）**：
   - 保持 `test_live_http_and_unassisted_stdio_cite_frozen_bytes` 仍用**真实 CUDA `Qwen3 + BGE`** 跑通 HTTP 与无辅助原生 `stdio` 子进程，但在启动子进程 `stdio_process` 之前，确保父进程不再额外霸占第二份 CUDA `qwen` 模型显存（例如将 `qwen` fixture 设计为可在 `stdio` 测试前卸载/释放显存并在需要时自动重初始化，或把子进程测试与父进程常驻 `qwen` 显存解耦）；
   - 同时优化 `tests/test_personal_mcp.py:288-296` 的 `stdio_process` `finally:` 清理逻辑：当外层已经抛出异常（如 `TimeoutError`）时，优先保留原始异常而不是被 `communicate(timeout=8)` 的二次 `TimeoutError` 吞掉，并在强杀后尽量附带已有 `stderr` 摘要便于诊断。
3. **补充离线单测**：
   - 在 `tests/test_personal_mcp.py` 补 1 个离线单测验证 `open_embedding`/`open_reranker` 退出时的缓存清理逻辑（已导入 `torch` 时调用释放、未导入 `torch` 时绝不导入 `torch`）。
4. **本地门禁与提交**：
   - 跑通 `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q`、`ruff check src tests`、`mypy src`、`env -i PATH="$PATH" docker compose -f deploy/docker-compose.yml config -q`、`git diff --check` 与 `git -C vendor/AtlasRAG status --short --branch`；
   - 在 `personal` 分支本地提交（仅暂存源码与测试改动，不要暂存 `.orchestrator/`，**禁止 `git push`**）。

## 输出要求
- 将修复报告写入：`/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/worker-fix-g3.md`
- 完成后仅简要汇报报告路径、新提交 SHA 与离线测试摘要。
