# 总结论：通过

**M-06 已闭合。** 在 `personal@0de5741` 上，首次入库和已有绑定两种场景均能拒绝含缺失中间目录的原始路径。软链改指向后，扫描根与绑定根不一致会中止同步。H-01 迁移前检查仍有效。本次两文件差异未发现新增缺陷，残余高风险 0 项、中风险 0 项。

## 高风险必须修正

无。

## 中风险建议修正

无。

## 低风险后续注意

本轮无新增。沿用 `review-r2.md:19-21` 的非阻塞裁决，保留 L-01（UTF-8 BOM）、L-02（显式 ID 的 C1 控制字符）、L-03（Codex 探针结果和工具来源校验）。

## M-06 终审核对

- **调用顺序**　`src/strata/ingestion/ingest.py:237-245` 仍在取得写锁后、迁移前执行 `WorkspaceBinding.from_config`，按 `src/strata/ingestion/schema.py:127-146` 检查源目录、数据目录与 `objects` 的重叠。PG 迁移、建表和读取快照仍可发生在扫描前。首次绑定和业务写入必须等扫描校验通过。
- **严格解析和根目录核对**　`src/strata/ingestion/ingest.py:246-252` 将原始 `config.docs_dir` 直接交给扫描器。`src/strata/ingestion/doc_parser.py:483-486,538-546` 通过 `resolve(strict=True)` 确认目录存在并返回实际扫描根。与 `Path(binding.docs_root)` 不一致时抛出 `ValueError`。检查位于加载分词器、准备文档、探测 Milvus、生成同步计划、绑定、初始化和执行删除之前（`ingest.py:253-292`），符合 `design-final.md:32-39`。
- **首次和已绑定回归**　`tests/test_personal_sync.py:540-568` 先移除源文件，确认 `missing/../docs` 与合法配置产生相同绑定候选。已绑定分支还提供已发布旧行及非空投影。两种场景都要求抛出指向缺失组件的 `FileNotFoundError`，锁正常释放，未探测、绑定、初始化或删除。后端替身和无写入断言见 `:435-498`，保留了真实路径解析与扫描。
- **软链改指向回归**　`tests/test_personal_sync.py:571-596` 在读取快照时将真实目录软链改指向另一含 Markdown 的目录。用例要求明确的根目录变化错误，并断言没有准备文档、探测 Milvus 或写入。原有 `:626-650` 还覆盖可见目录与两种软链重叠在迁移前被拒。
- **独立对照**　用 `git show 950c6ce:src/strata/ingestion/ingest.py` 将父提交模块仅加载到独立 Python 进程内，运行本轮新增的 3 项测试。两项未抛出预期的 `FileNotFoundError`，软链项进入了文档准备，3 项均能检出旧行为。当前提交的 3 项均通过。另用 `STRATA_DOCS_DIR` 重放上轮的 `absent-strata-source-r2/../tests`，首次和已绑定两次均在缺失组件处中止，绑定、初始化、删除调用次数均为 0。以中间目录存在的 `src/../tests` 作对照，正常进入模拟绑定和初始化。此对照使用后端替身，未操作真实业务数据。

## 独立验证与宿主归档

| 检查 | 结果 |
|---|---|
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -p no:cacheprovider -q` | 144 通过，9 项集成测试按配置排除，11.82 秒。 |
| 同一离线命令追加 `tests/test_personal_sync.py -k 'missing_component_before_dotdot or scan_root_changed_after_binding_check or rejects_materialized_copies_before_migration'` | 6 通过，49 未选中，1.47 秒。 |
| `.venv/bin/python -m ruff check --no-cache src tests` 和 `.venv/bin/python -m mypy --cache-dir=/dev/null src` | Ruff 通过，mypy 检查 19 个源文件，无问题。 |
| `docker compose -f deploy/docker-compose.yml config -q` | 当前环境和仅保留 PATH 的空环境均退出 0。 |
| `git diff 950c6ce..0de5741`、`git diff --check 950c6ce..0de5741`、`git diff --check`、`git diff --cached --check` | 仅改动 `src/strata/ingestion/ingest.py`、`tests/test_personal_sync.py`，新增 64 行、删除 1 行。差异检查通过。 |
| `git rev-parse HEAD HEAD^ personal main`、`git diff --exit-code HEAD --stat` | HEAD 和 personal 均为 `0de574127a9a1d3a6c252776850bfccb34cd8970`，父提交 `950c6ce82fdf670696e2ac284468e238c9e661da`，main 仍为 `871e45b2fe0bf71a6e69163cb7d5487072d5b03a`，主仓无已跟踪文件改动。 |
| 在 `vendor/AtlasRAG` 执行 `git rev-parse HEAD strata/m1`、`git status --short --branch --untracked-files=all`、`git diff --exit-code ddaddf0 --stat` 及暂存区检查 | `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`，工作树及暂存区干净，无未跟踪文件。 |

**宿主 G3**　按宿主提供的提交归属核对 `g3-r2-targeted.log:8-17` 与 `g3-r2-targeted.xml:1`。从源码提取的定向用例名与日志、JUnit 完全一致。共 9 项，选中 2 项，均通过，耗时 100.46 秒，零失败、错误或跳过。结束时 PG 临时库和 Milvus 集合均无残留。

- `tests/test_personal_integration.py:367-435` 验证末段缺失不绑定、整批拒绝后旧行和向量保留等行为。
- `tests/test_personal_integration.py:457-497` 验证可见重叠路径在建表前拒绝，隐藏路径连续同步仅保留一份草案，默认查询无证据，显式 history 可回取原文。

**验证边界**　M-06 的缺失中间目录与软链改指向由本轮离线回归直接覆盖。当前提交真栈实证为定向 2/2。全量 9/9 沿用 `review-r2.md:35-41` 对 `950c6ce` 两批归档的去重结论。沙箱内未另跑真栈。

**交付与后续**　仅新增 `.orchestrator/phases/personal-mcp/review-r3.md`，未修改业务源码、测试或 vendor，未提交 Git。无待修正高、中风险，无需 Orchestrator 追加补证。
