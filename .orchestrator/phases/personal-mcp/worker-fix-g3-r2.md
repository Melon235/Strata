# Strata Personal G3 stdio 退场超时修复

`personal` 本地提交 `18292d0f846a11a1a09230b617d9eafd1544b959`（`Personal: allow CUDA stdio integration teardown more time`），父提交 `45d83a553b8035333065b1fa0200159c42068fad`。

- `tests/test_personal_mcp.py:325` 增加可选 `eof_timeout`，`:360` 在 EOF 等待开始时解析 `None` 为模块级 `_STDIO_EOF_TIMEOUT`。离线用例继续使用默认 8 秒，原有 monkeypatch 回归仍可缩短等待。
- `tests/test_personal_integration.py:552` 仅在真实 CUDA 双传输用例中传 `eof_timeout=30`。宿主机上一轮复跑已通过 HTTP 和 stdio 工具及引用断言，失败发生在 WSL2 上的进程退场等待。子进程查询时限仍为 120 秒。 [宿主机日志](/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/g3-stdio-check.log:50)

提交仅含上述两个测试文件。`main` 仍指向 `871e45b2fe0bf71a6e69163cb7d5487072d5b03a`，vendor 保持 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3` 且工作区干净。

## 验证

| 命令或验证项 | 结果 |
|---|---|
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q` | `105 passed, 6 deselected in 16.37s`，0 失败、0 告警 |
| `.venv/bin/python -m ruff check src tests` | `All checks passed!` |
| `.venv/bin/python -m mypy src` | `Success: no issues found in 19 source files` |
| `git diff --check`、`git diff --cached --check`、`git diff HEAD^ HEAD --check` | 退出 0，无输出 |
| `git -C vendor/AtlasRAG status --short --branch --untracked-files=all` | 仅输出 `## strata/m1...origin/strata/m1` |
| 离线显式超时覆盖检查 | 模块默认临时设为 0.05 秒，子进程收到 EOF 后等待 0.2 秒。传入 `eof_timeout=2` 后子进程正常退出，退出码为 0。 |
| 沙箱定向尝试 | `1 skipped in 2.50s`，`127.0.0.1:15432` 返回 `PermissionError`。 |

## 宿主机复跑

在可访问本地 PostgreSQL、Milvus 和 CUDA 缓存模型的宿主机，以同组 `STRATA_TEST_*` 环境变量定向复跑。

```bash
cd /home/melon/projects/Strata
HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -m integration -vv -rs \
  tests/test_personal_integration.py::test_live_http_and_unassisted_stdio_cite_frozen_bytes
```
