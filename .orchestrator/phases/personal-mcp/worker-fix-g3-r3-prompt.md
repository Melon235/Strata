# [TASK_ID: personal-worker-fix-g3-r3] 补充 glibc `malloc_trim(0)` 宿主机内存归还并调整 G3 双传输顺序（消除 7.6 GiB 主机换页与 Milvus OOM）

你正在离线沙箱（`network_access=false`）担任 Strata 项目的实现工程师（Worker）。请在当前 **`personal` 分支**（基线 `18292d0`，严禁切换 `main`、严禁改动 `vendor/AtlasRAG`、严禁 `git push`）完成以下精确修复。

## 宿主机实测根因（100% 实证量化）
在宿主机 7.6 GiB RAM WSL2 环境下对 `test_live_http_and_unassisted_stdio_cite_frozen_bytes` 实测父进程 RSS 与系统可用内存：
- 启动时：`VmRSS = 22 MiB`，`MemAvailable = 6252 MiB`
- `ingest` 后：`VmRSS = 2715 MiB`，`MemAvailable = 3934 MiB`
- `live_http` 内：`VmRSS = 3978 MiB`，`MemAvailable = 2421 MiB`
- `live_http` 退出后（已有 `gc.collect()` + `torch.cuda.empty_cache()`）：**`VmRSS = 3953 MiB`，`MemAvailable = 2504 MiB`**（glibc arena 未向内核归还已释放内存！）
- 紧接着执行 `ctypes.CDLL("libc.so.6").malloc_trim(0)` 后：**`VmRSS = 1790 MiB`，`MemAvailable = 4612 MiB`**（立刻归还 **2.16 GiB** 真实物理内存！）

正是因为 `live_http` 退出后父进程仍霸占 3.95 GiB RSS（仅余 2.5 GiB 可用内存 + 0.5 GiB Swap），随后启动的 `stdio` 子进程加载 Qwen3 + BGE（峰值需 ~3.9 GiB）突破 7.6 GiB 物理内存触发剧烈换页（将 `from_pretrained` 从 1.5s 拖慢至 >120s，并在全量 6 用例运行中触发 `strata-milvus-1` 重启）。

## 最小精确修复要求
1. **`src/strata/runtime.py`（`_collect_model_memory()` 归还 glibc 空闲内存）**：
   - 在 `gc.collect()` 与 `torch.cuda.empty_cache()` 之后，若 `sys.platform == "linux"`，执行一次 best-effort `malloc_trim(0)`（例如加载 `ctypes.CDLL("libc.so.6")` 并调用 `malloc_trim(0)`，捕获 `(OSError, AttributeError)` 静默跳过，兼容 musl/非 Linux 平台且绝不触发 `import torch`）。
2. **`tests/test_personal_integration.py`（`test_live_http_and_unassisted_stdio_cite_frozen_bytes` 先测 `stdio` 后测 `live_http`）**：
   - 将该用例中的 `stdio_process(...)` 移到 `live_http(cfg)` **之前**运行（即 `ingest` → 归还空闲 RAM → `stdio` 子进程跑通后退出并 100% 释放其操作系统进程内存 → 再启动 `live_http`），使整个 6 用例 G3 运行期间宿主机峰值内存始终保持安全余量；两种传输仍均使用真实 CUDA Qwen3 + BGE。
3. **`src/strata/cli.py`（对齐 `design-final.md` §5.1 `--eager-load` 语义）**：
   - 允许 `strata serve --transport stdio --eager-load` 将 `eager=True` 透传给 `create_server(config, eager=eager)`（不传 `--eager-load` 时 `stdio` 保持默认 `eager=False` 懒加载；HTTP 模式保持默认 `eager=True` 预热）。
4. **补充离线单测与本地提交**：
   - 在 `tests/test_personal_mcp.py` 补测 `_collect_model_memory()` 的 `malloc_trim` 容错路径与 `cli` `--eager-load` 透传；
   - 跑通 `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q`、`ruff check src tests`、`mypy src`、`git diff --check`、`git -C vendor/AtlasRAG status --short --branch`；
   - 在 `personal` 分支做干净本地提交（仅暂存源码与测试改动，不暂存 `.orchestrator/`，**禁止 `git push`**）。

## 输出要求
- 将修复报告写入：`/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/worker-fix-g3-r3.md`
- 完成后仅简要汇报报告路径、新提交 SHA 与离线测试摘要。
