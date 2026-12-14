# [TASK_ID: personal-worker-fix-r2] 修复 R2 唯一残余中风险 `M-06`（扫描恢复校验原始 `config.docs_dir`）

你正在离线沙箱（`network_access=false`）担任 Strata 项目的实现工程师（Worker）。R1 的 2 高 + 5 中已全部闭合，R2 复审（`/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/review-r2.md`）仅发现 1 项由 `950c6ce` 引入的中风险 `M-06`。请在当前 **`personal` 分支**（基线 `950c6ce`，严禁切 `main`、严禁改动 `vendor/AtlasRAG`、严禁 `git push`）做最小精确修复。

## 问题定位（`review-r2.md` `M-06`）
- `src/strata/ingestion/ingest.py` 在 `950c6ce` 中将 `scan_documents` 的参数从 `config.docs_dir` 改为 `Path(binding.docs_root)`，而 `WorkspaceBinding.from_config` 对 `docs_dir` 使用默认非严格 `resolve()`，会提前折叠 `missing/..`，使不存在中间目录的路径（如 `/project/missing/../docs`）绕过 `doc_parser.py` 的 `resolve(strict=True)` 预检。

## 最小精确修复要求
1. **`src/strata/ingestion/ingest.py`**：
   - 保留迁移前的 `H-01` 重叠检查（`binding` 校验）；
   - 扫描时恢复传入原始 `config.docs_dir`（由 `scan_documents` 执行 `resolve(strict=True)` 严格验证原始路径）；
   - 在准备文档和探测 Milvus 之前核对 `scan.root == Path(binding.docs_root)`，不一致立即中止报错。
2. **`tests/test_personal_sync.py`**：
   - 补首次与已绑定两种 `missing/../existing` 用例，断言抛错且未发生探测、绑定、初始化或删除。
3. **离线门禁与本地提交**：
   - 跑通 `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q`、`ruff check src tests`、`mypy src`、`env -i PATH="$PATH" docker compose -f deploy/docker-compose.yml config -q`、`git diff --check`、`git -C vendor/AtlasRAG status --short --branch`；
   - 在 `personal` 分支做干净本地提交（仅暂存源码与测试改动，不暂存 `.orchestrator/`，**禁止 `git push`**）。

## 输出要求
- 将简短修复报告写入：`/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/worker-fix-r2.md`
- 完成后仅简要汇报报告路径、新提交 SHA 与离线测试摘要。
