# Strata Personal G3 CUDA 显存回收修复

`personal` 本地提交 `45d83a553b8035333065b1fa0200159c42068fad`（`Personal: release CUDA models before stdio integration tests`），基线 `49b9d7f825474abcc79016eeb1a3ae972a1c5af8`。提交范围为一个源码文件和两个测试文件。`main` 仍指向 `871e45b2fe0bf71a6e69163cb7d5487072d5b03a`，vendor 工作区干净并锁定在 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。

宿主机 R1 日志记录了 5 项通过和 1 项失败。失败用例已通过 HTTP 和 stdio 探针，在原生 stdio 查询等待 120 秒后超时，退出等待又产生第二次超时。父进程的模型与 CUDA 分配器缓存、模块级 Qwen fixture 及子进程加载在同一张 8 GB GPU 上发生显存争用。[宿主机 R1 日志](/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/g3-integration-r1.log:187)

## 修复

| 改动 | 位置与行为 |
|---|---|
| 生产模型回收 | `src/strata/runtime.py:203`、`:211`、`:227` 在正常退出、初始化失败和上下文异常路径清空两种 provider 的 `_loaded`、释放局部引用并执行 GC。仅从 `sys.modules` 获取已加载的 `torch`，并在 CUDA 可用时调用 `torch.cuda.empty_cache()`。PG-only 与冷启动路径无需加载 PyTorch。vendor 将模型与 tokenizer 存于 `_loaded`，见 `vendor/AtlasRAG/src/atlasrag/providers/embedding/qwen.py:84`、`:194` 和 `vendor/AtlasRAG/src/atlasrag/providers/reranker/bge.py:69`、`:159`。 |
| G3 父子进程资源交接 | `tests/test_personal_integration.py:117` 只记录真实 embedding 调用。`:153` 的函数级 fixture 仅供四项多次同步用例复用 Qwen。`:503` 的双传输用例由各自的生产上下文托管入库和 HTTP 模型，两个上下文关闭后在 `:536` 启动无辅助的 `python -m strata serve --transport stdio`。HTTP 与 stdio 均使用真实 CUDA Qwen3 和 BGE。 |
| stdio 诊断 | `tests/test_personal_mcp.py:325` 在 EOF 等待超时后强制终止子进程，有界等待原有 `communicate()` 收尾，将现有 stderr 的最后 4 KiB 附到异常。请求已经失败时保留原异常对象。`:388` 以真实挂起子进程回归二次超时和 stderr 保留。 |
| 离线 CUDA 回收回归 | `tests/test_personal_mcp.py:64` 覆盖 `torch` 缺失、CUDA 不可用及 CUDA 可用，验证两个上下文在正常关闭及初始化异常时均释放模型引用。测试拦截对 `torch` 的实际 import，并确认缓存清理发生在引用释放之后。 |

## 本地验证

| 命令 | 实测结果 |
|---|---|
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q` | `105 passed, 6 deselected in 12.69s`，0 失败、0 告警 |
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q tests/test_personal_mcp.py` | `16 passed in 10.39s` |
| `.venv/bin/python -m ruff check src tests` | `All checks passed!` |
| `.venv/bin/python -m mypy src` | `Success: no issues found in 19 source files` |
| `env -i PATH="$PATH" docker compose -f deploy/docker-compose.yml config -q` | 退出 0，无输出 |
| `git diff --check`、`git diff --cached --check`、`git diff HEAD^ HEAD --check` | 退出 0，无输出 |
| `git -C vendor/AtlasRAG status --short --branch --untracked-files=all` | 仅输出 `## strata/m1...origin/strata/m1` |
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest --collect-only -q -m integration tests/test_personal_integration.py` | `6 tests collected in 1.70s` |
| `.venv/bin/python -m pytest -q -m integration --fixtures-per-test tests/test_personal_integration.py -k 'empty_database or live_http_and_unassisted'` | 首建同步用例包含 `reuse_ingestion_embedding`，双传输用例只使用标准工作区 fixture |
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q -rs -m integration tests/test_personal_integration.py` | `6 skipped in 1.71s`，沙箱对 `127.0.0.1:15432` 返回 `PermissionError` |

## 需要 Orchestrator 协助

本轮在沙箱验证了生命周期与异常传播。真实 GPU 显存占用和双传输耗时待宿主机复核。使用已启动的个人版 PostgreSQL 与 Milvus、本地模型缓存和 CUDA 执行定向回归。

```bash
cd /home/melon/projects/Strata
HF_HUB_OFFLINE=1 \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_EMBEDDING_DEVICE=cuda \
STRATA_TEST_RERANKER_DEVICE=cuda \
/home/melon/projects/Strata/.venv/bin/python -m pytest -m integration -vv -rs \
  tests/test_personal_integration.py::test_live_http_and_unassisted_stdio_cite_frozen_bytes
```

完整复跑使用同组环境变量，追加 `STRATA_TEST_CODEX=1` 并将用例选择改为 `tests/test_personal_integration.py`，覆盖全部 6 项及真实 `codex exec`。
