# Strata Personal R1 审查修复报告

`personal` 本地提交 `950c6ce82fdf670696e2ac284468e238c9e661da`（`Personal: address R1 workspace and lifecycle findings`），基线 `87f62d19c26ada5b4b62f671b68a305d65f07ba9`。本次提交包含 12 个源码、测试和 README 文件。 `main` 仍指向 `871e45b2fe0bf71a6e69163cb7d5487072d5b03a`，vendor 保持 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3` 且工作区干净。

## 逐项闭合

| 发现 | 修订 | 回归 |
|---|---|---|
| H-01 | `src/strata/ingestion/schema.py:127` 检查源码、物化根和 `objects` 的真实路径，拒绝相等、源码位于物化根下及源码内可被扫描的物化路径。隐藏子目录可用。`src/strata/ingestion/ingest.py:238` 在迁移前执行检查并使用解析后的源码路径扫描。 | `tests/test_personal_sync.py:551`、`:569` 覆盖合法隐藏和外部路径、路径重叠、软链及保留已有副本。G3 `tests/test_personal_integration.py:457` 检查可见目录写前拒绝、隐藏目录两次同步仅有原始草案，默认模式返回空证据，显式 history 取回原始草案。 |
| H-02 | `src/strata/ingestion/ingest.py:118`、`:268` 使用 `has_docs=bool(previous)` 区分已绑定空工作区与未发布待办。无记录且集合非空在初始化前拒绝，已有待办可恢复，已发布记录仍要求原集合非空。 | `tests/test_personal_sync.py:512`、`:595` 覆盖首次及已绑定空库拒接和待办恢复路径。G3 `tests/test_personal_integration.py:500` 使用两个独立 PG 库顺序共享同一空集合，验证 A 后续写入被拒且 B 的发布行与 Strong 投影完整。 |
| M-01 | `src/strata/ingestion/doc_parser.py:142` 只对严格祖先目录应用目录匹配。末段按文件规则和已记录的排除项判断。 | `tests/test_personal_parser.py:275` 和 G3 `tests/test_personal_integration.py:540` 覆盖 `**/test*/` 下已删 `adr/test-plan.md` 的清理与 `adr/test-plan/x.md` 的保护。G3 同时检查 PG、向量和物化副本。 |
| M-02 | `src/strata/paths.py:7`、`src/strata/ingestion/doc_parser.py:357`、`:416` 保留 `./` 和 `../` 作为路径命名空间，解析后的悬空显式目标储存为 `./<根相对路径>`。`src/strata/pipeline/service.py:36`、`:110` 取代链和一跳跳过带路径前缀的目标，悬空取代声明仍使原件失效。 | `tests/test_personal_parser.py:222` 和 `tests/test_personal_retrieval.py:191` 覆盖保留前缀、`./new.md` 与 `../new.md` 同无关 ID 撞名、历史已记录的保留前缀 ID 和零关系召回。仅命中非现行原件时维持 `EXPIRED_OR_DRAFT_ONLY`。 |
| M-03 | `src/strata/ingestion/doc_parser.py:231`、`:255` 在局部 SafeLoader 中拒绝重复显式键，先核对重复再应用 YAML merge。Frontmatter 和 `kep.yaml` 共用加载器，报错包含文件路径与冲突键。 | `tests/test_personal_sync.py:626` 验证重复状态和取代声明在首次或已有绑定时均不绑定、不删除、不发布。 `tests/test_personal_parser.py:160` 验证正常 merge 覆盖顺序。 |
| M-04 | `src/strata/runtime.py:29`、`:42`、`:241`、`:262` 在取消退场时将次生错误类型附到原 `CancelledError`，继续逆序退出并重新抛出原取消。正常退场仍传播关闭错误。 | `tests/test_personal_mcp.py:191` 同时注入 CUDA 缓存释放和关闭回调失败，核对原异常对象、`task.cancelled()`、清理顺序及重试成功。 `:271` 检查正常关闭错误及后续清理。 |
| M-05 | `README.md:14`、`:24`、`:43` 对齐快速上手与 Codex stdio 的两个绝对路径，说明已绑定工作区沿用原路径。 | 用 TOML 解析 stdio 环境并同上手步骤比对，两个绝对路径均一致。 |

交付范围按分诊限于上述七项。为稳定验证 M-04，`tests/test_personal_mcp.py:473` 让原有 stdio 生命周期夹具直接注册检索替身。此前一次全量及一次定向复跑于 8 秒握手窗口超时，退场读到了握手包。去掉夹具的额外 PyMilvus 导入后，保持原时限、真实 SDK 和清理断言，6 项定向用例通过。

从旧版升级的工作区需用原工作区配置重新执行 `strata ingest`，让源文档重新生成关系元数据。旧版已存的无前缀路径和合法 ID 在数据库中使用相同字符串表示。

## 验证结果

本轮在沙箱内调用 stdio 路径探针得到 `SERVICE_ERROR`，行为约束以本地分诊、定稿和回归测试为准。

| 命令 | 实测结果 |
|---|---|
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q` | `141 passed, 9 deselected in 51.62s`，0 失败、0 告警 |
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q tests/test_personal_mcp.py -k 'real_stdio_tools or cold_stdio or cancellation_through'` | `6 passed, 19 deselected in 47.19s` |
| `.venv/bin/python -m ruff check src tests` | `All checks passed!` |
| `.venv/bin/python -m mypy src` | `Success: no issues found in 19 source files` |
| `env -i PATH="$PATH" docker compose -f deploy/docker-compose.yml config -q` | 退出 0，无输出 |
| `git diff --check`、`git diff --cached --check`、`git diff HEAD^ HEAD --check` | 退出 0，无输出 |
| `git -C vendor/AtlasRAG status --short --branch --untracked-files=all` | 仅输出 `## strata/m1...origin/strata/m1` |
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest --collect-only -q -m integration tests/test_personal_integration.py` | `9 tests collected in 7.79s` |
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q -rs -m integration tests/test_personal_integration.py` | `9 skipped in 7.86s`。连接 `127.0.0.1:15432` 的沙箱探测返回 `PermissionError`。 |

改动文件为 `README.md`、`src/strata/ingestion/doc_parser.py`、`src/strata/ingestion/ingest.py`、`src/strata/ingestion/schema.py`、`src/strata/paths.py`、`src/strata/pipeline/service.py`、`src/strata/runtime.py`、`tests/test_personal_integration.py`、`tests/test_personal_mcp.py`、`tests/test_personal_parser.py`、`tests/test_personal_retrieval.py`、`tests/test_personal_sync.py`。报告为工作区过程文件。

## 宿主机验收

本提交的 9 项 G3 待在真实 PostgreSQL、Milvus 和 CUDA 上复跑。宿主机须提供锁定的本地 Qwen3 与 BGE 模型，PG 测试角色须能创建临时数据库。完整验收使用配置好的 Codex CLI。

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
