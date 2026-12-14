# Strata Personal R2 M-06 修复

`personal` 本地提交 `0de574127a9a1d3a6c252776850bfccb34cd8970`（`Personal: validate the original ingestion source path`），基线 `950c6ce82fdf670696e2ac284468e238c9e661da`。

- 入库仍在迁移前运行 H-01 目录重叠检查。扫描直接接收 `config.docs_dir`，由 `resolve(strict=True)` 检验原始路径。扫描根与绑定根不一致时，在准备文档和探测 Milvus 之前报错。[ingest.py](/home/melon/projects/Strata/src/strata/ingestion/ingest.py:238)
- 首次入库和已绑定库的回归都使用 `missing/../docs`。测试验证 `FileNotFoundError`，并断言未探测、绑定、初始化或删除。另有软链在绑定校验后改指向的回归，验证扫描根变化时拒绝继续。3 个新增用例在基线均复现失败，修复后通过。[test_personal_sync.py](/home/melon/projects/Strata/tests/test_personal_sync.py:542)

提交仅包含上述源码和测试文件。`main` 仍指向 `871e45b2fe0bf71a6e69163cb7d5487072d5b03a`，vendor 保持 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3` 且工作区干净。

## 验证

| 命令 | 实测结果 |
|---|---|
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q` | `144 passed, 9 deselected in 11.28s`，0 失败、0 告警 |
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q tests/test_personal_sync.py -k 'missing_component_before_dotdot or scan_root_changed_after_binding_check or rejects_materialized_copies_before_migration'` | `6 passed, 49 deselected in 1.70s` |
| `.venv/bin/python -m ruff check src tests` | `All checks passed!` |
| `.venv/bin/python -m mypy src` | `Success: no issues found in 19 source files` |
| `env -i PATH="$PATH" docker compose -f deploy/docker-compose.yml config -q` | 退出 0，无输出 |
| `git diff --check`、`git diff --cached --check`、`git diff HEAD^ HEAD --check` | 退出 0，无输出 |
| `git -C vendor/AtlasRAG status --short --branch --untracked-files=all` | 仅输出 `## strata/m1...origin/strata/m1` |

本轮按复审结论与本地回归验收，沙箱 stdio 路径探针返回 `SERVICE_ERROR`。9 项宿主 G3 用例按默认离线配置排除。
