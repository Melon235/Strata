# Strata Personal G3 主机内存回收与双传输顺序修复

`personal` 本地提交 `87f62d19c26ada5b4b62f671b68a305d65f07ba9`（`Personal: release glibc model allocations and sequence G3 transports`），基线 `18292d0f846a11a1a09230b617d9eafd1544b959`。`main` 仍指向 `871e45b2fe0bf71a6e69163cb7d5487072d5b03a`，vendor 锁定在 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3` 且工作区干净。

宿主机复现时，HTTP 退出后父进程 RSS 为 3953 MiB，调用 `malloc_trim(0)` 后降至 1790 MiB，系统可用内存从 2504 MiB 增至 4612 MiB。R2 的 G3 全量在双传输用例发生查询超时和 Milvus 清理错误，其余五项通过。[R2 宿主机日志](/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/g3-integration-r2.log:512)

## 改动文件

- `src/strata/runtime.py:203` 在 GC 和已有 CUDA 缓存清理之后，Linux 尝试调用一次 `malloc_trim(0)`。缺少 libc 或相应符号时静默跳过。PyTorch 仍只从 `sys.modules` 读取。
- `tests/test_personal_integration.py:513` 将双传输用例顺序调整为入库、原生 stdio、HTTP。stdio 正常退出并回收子进程后才加载 HTTP 模型，两种传输继续用真实 CUDA Qwen3 与 BGE 核验原文、行号和 SHA-256。stdio 保留 30 秒 EOF 时限。
- `src/strata/cli.py:49`、`:83` 将 CLI 的预热选择传入服务构造。stdio 默认懒加载，显式 `--eager-load` 启动时预热，HTTP 默认预热。
- `tests/test_personal_mcp.py:71`、`:106` 新增 7 项参数化断言，覆盖 CLI 预热组合、GC 和 CUDA 清理后的 trim 调用顺序、libc 缺失、符号缺失与非 Linux 跳过。

## 离线验证

| 命令 | 实测结果 |
|---|---|
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q` | `112 passed, 6 deselected in 15.64s`，0 失败、0 告警 |
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q tests/test_personal_mcp.py -k 'eager_to_transport or trims_when_available or cold_stdio'` | `8 passed, 15 deselected in 3.13s` |
| `.venv/bin/python -m ruff check src tests` | `All checks passed!` |
| `.venv/bin/python -m mypy src` | `Success: no issues found in 19 source files` |
| `HF_HUB_OFFLINE=1 .venv/bin/python -m strata serve --help` | 退出 0，列出 `--eager-load` 与 HTTP 默认预热说明 |
| `git diff --check`、`git diff --cached --check`、`git diff HEAD^ HEAD --check` | 退出 0，无输出 |
| `git -C vendor/AtlasRAG status --short --branch --untracked-files=all` | 仅输出 `## strata/m1...origin/strata/m1` |
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q -rs -m integration tests/test_personal_integration.py` | `6 skipped in 2.38s`，沙箱连接 `127.0.0.1:15432` 返回 `PermissionError` |

## 宿主机验收

本轮真实 CUDA 峰值内存、双传输完整执行和 Milvus 稳定性待宿主机复核。以本地容器栈、CUDA 与已缓存模型运行全量 G3。

```bash
cd /home/melon/projects/Strata
HF_HUB_OFFLINE=1 \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_EMBEDDING_DEVICE=cuda \
STRATA_TEST_RERANKER_DEVICE=cuda \
STRATA_TEST_CODEX=1 \
.venv/bin/python -m pytest -m integration -vv -rs tests/test_personal_integration.py
```
