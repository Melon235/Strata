# 总结论：需修正

R1 采纳的 **2 高、5 中均已按分诊要求闭合**。本轮新增 **M-06**，同步入口会把部分不存在的源路径当作有效目录，可能触发首次绑定或删除旧索引。残余高风险 **0** 项，中风险 **1** 项。宿主两批 G3 合计覆盖 **9/9** 个唯一用例，现有用例未覆盖 M-06。

## 高风险必须修正

无。

## 中风险建议修正

### M-06　扫描前先折叠原始路径，使无效输入通过严格目录预检

- **位置**　`src/strata/ingestion/schema.py:127-146`、`src/strata/ingestion/ingest.py:237-248,266-287`、`src/strata/ingestion/doc_parser.py:483-486`。对应定稿 `design-final.md:32-39`。
- **触发条件**　向 `strata ingest` 或 `STRATA_DOCS_DIR` 传入形如 `/project/missing/../docs` 的路径，`missing` 不存在，`/project/docs` 存在。CLI 保留原路径（`src/strata/cli.py:92-104`）。`WorkspaceBinding.from_config` 使用默认非严格的 `resolve()`，提前消去了 `missing/..`。本次提交将扫描参数从 `config.docs_dir` 改为 `Path(binding.docs_root)`，后续 `resolve(strict=True)` 只能验证已折叠的路径。
- **影响**　原本应当中止的扫描可以绑定到现存目录。若已有工作区绑定到该目录，默认同步还会把在该目录下找不到的旧行送入删除流程。`src/strata/ingestion/ingest.py:85-108,158-171,216-231` 显示该流程会清理向量、物化副本和 PG 行。触发需特定路径形态，已绑定时仍须匹配原四元组，按中风险处理。
- **独立复现**　以仓库下不存在的 `absent-strata-source-r2/../tests` 为输入。直接调用 `scan_documents(cfg.docs_dir)` 抛出 `FileNotFoundError`，绑定候选却为仓库下的 `tests`。通过 `tests/test_personal_sync.py:435-485` 的后端替身运行真实 `ingest → plan_sync → WorkspaceSync.run`，在写入边界拦截 `publish` 和 `delete`。首次同步中 `bind_first` 和 `initialize` 各调用一次。模拟已绑定、存在已发布的 `old.md` 且集合非空，观察到 `delete(old.md)` 被调用一次。未执行真实删除。
- **最小修正**　保留迁移前的 H-01 重叠检查。扫描时恢复传入 `config.docs_dir`，让严格解析验证原始路径，在准备文档和探测 Milvus 前核对 `scan.root == Path(binding.docs_root)`，不一致即中止。给 `tests/test_personal_sync.py:501-537` 补首次和已绑定两种 `missing/../existing` 用例，断言抛错且未探测、绑定、初始化或删除。现有离线用例和 `tests/test_personal_integration.py:370-375` 仅覆盖末段缺失。

## 低风险后续注意

本轮无新增。按 `triage-r1.md:7,25` 保留原 L-01（UTF-8 BOM）、L-02（显式 ID 中的 C1 控制字符）、L-03（Codex 探针结果和工具来源校验）为非阻塞备忘，详见 `review-r1.md:59-75`。

## 七项修复复核

| 编号 | 结论与实现依据 | 回归核对 |
|---|---|---|
| H-01 | **已闭合**。`src/strata/ingestion/schema.py:127-146`、`src/strata/ingestion/ingest.py:237-239` 在迁移前比较源目录、数据目录及 `objects` 真实路径。相等、源目录位于数据目录下、物化路径落入源目录可扫描区域均拒绝。隐藏目录组合与 `src/strata/ingestion/doc_parser.py:494-521` 的跳过逻辑相符。 | `tests/test_personal_sync.py:540-591` 覆盖内外目录、隐藏目录、两种软链、旧副本保留和未迁移。`tests/test_personal_integration.py:457-497` 检查可见路径拒绝时表和副本均未创建，隐藏路径两次同步分别为 `created`、`reused`。仅有一条 KEP-101 草案，默认查询无证据，显式 history 返回原路径及原文。G3 通过。 |
| H-02 | **已闭合**。`src/strata/ingestion/schema.py:214-238` 读取全部业务行，`src/strata/ingestion/ingest.py:111-126,266-275` 以 `bool(previous)` 区分空库与待办。空库命中非空集合时在绑定和初始化前拒绝，已发布行仍要求非空集合。 | `tests/test_personal_sync.py:501-537,594-611` 覆盖首次、已绑定空库、已发布丢集合及待办重入。待办单测验证到同步入口，中断恢复另见 G3 `tests/test_personal_integration.py:270-363`。新增 G3 `:500-536` 让两个独立 PG 库先后使用同一集合，A 的同路径写入被拒，A 无行及副本，B 的发布行和全量投影前后一致。通过。 |
| M-01 | **已闭合**。`src/strata/ingestion/doc_parser.py:142-168` 仅在严格祖先上匹配目录排除，文件末段保留独立的排除与存在性判断。匹配语义见 `src/strata/paths.py:66-81`。 | `tests/test_personal_parser.py:275-289` 与 `tests/test_personal_integration.py:539-565` 成对验证 `**/test*/`。G3 先确认两档都有向量，删除源文件后仅清理 `adr/test-plan.md`，保留 `adr/test-plan/x.md` 的行、向量及副本。通过。 |
| M-02 | **已闭合**。`src/strata/paths.py:7-8`、`src/strata/ingestion/doc_parser.py:351-357,415-439` 保留显式相对路径前缀，悬空目标存为 `./<根相对路径>`。取代链和一跳均跳过保留前缀（`src/strata/pipeline/service.py:29-46,102-118`）。 | `tests/test_personal_parser.py:221-226`、`tests/test_personal_retrieval.py:183-219` 覆盖两种前缀、无关同名 ID 和旧前缀 ID。来源保持失效，两条查询均只做一次直接检索。独立核对悬空目标与补齐真实路径后的解析结果。 |
| M-03 | **已闭合**。`src/strata/ingestion/doc_parser.py:231-264,309-326` 在局部 SafeLoader 展开 merge 前检查显式重复键，两种元数据共用加载器，错误保留来源和键名。 | `tests/test_personal_sync.py:615-657` 的五种重复键组合分别在首次和已有绑定时验证整批拒绝。`tests/test_personal_parser.py:160-169` 验证显式覆盖。独立核对两种 merge 数组顺序、显式覆盖和合并源内重复键。 |
| M-04 | **已闭合**。`src/strata/runtime.py:28-60,241-277,312-339` 将原取消传给退出栈，模型清理与栈关闭的次生错误经 `add_note()` 附回。正常关闭异常继续传播。 | `tests/test_personal_mcp.py:190-285` 在 BGE 初始化中取消，叠加两次 CUDA 清理错误与 Milvus 关闭错误，核对异常对象身份、任务取消状态、三条注记、BGE → Qwen → Milvus 顺序、重试和复用。正常关闭失败后也继续清理。离线 stdio 替身仅用于生命周期夹具（`:471-494`），真实传输另有 G3 覆盖。 |
| M-05 | **已闭合**。`README.md:12-24,39-44` 统一 ingest、status、HTTP、Codex stdio 的两条绝对路径，说明沿用原绑定。 | 解析示例 TOML 并对比 shell 导出值，两条路径均为绝对路径且一致，生成的工作区绑定通过 `WorkspaceBinding.check`。 |

## 宿主 G3 实证与边界

用 Python AST 提取 `tests/test_personal_integration.py` 的测试名，以 ElementTree 核对两份 JUnit，并与两份日志逐名比对。以宿主提供的同一提交 `950c6ce` 为归档前提。两批通过用例的并集与源码全部 9 个用例相等，零跳过。

- **首批**　`g3-integration-r4.log:8-20,958-961` 与 `g3-junit-r4.xml:1,237,422,655` 记录 7 通过、2 失败、2 退场错误，耗时 1204.47 秒。后两项各有调用失败与退场错误，XML 的 11 条记录对应 9 个唯一名称。新增 H-01、H-02、M-01 均在首批通过。PG 无残留，Milvus 留下两个集合。
- **故障证据**　`g3-integration-r4.log:623-628,709-712,874,949-950` 分别记录 stdio 查询等待 120 秒超时、Codex 进程等待 180 秒超时。退场时 Milvus 拒绝连接和连接重置见 `:94-98,208-214,319-323,441`。WSL2 内存、重启时刻及 `RestartCount=7` 来自宿主说明。仅凭这两份测试归档无法将两次超时都归因于同一次重启。
- **复跑**　`g3-integration-r4-part2.log:8-17`、`g3-junit-r4-part2.xml:1` 只选中首批失败的两项，2 通过，耗时 148.71 秒。最终 `LEFTOVER_PG_DBS: none`、`LEFTOVER_MILVUS: []`。`tests/test_personal_integration.py:614-675,690-744` 对 HTTP、原生 stdio 核对探针和查询引用，对 Codex 核对两个已完成的工具名、查询引用和源文件 SHA-256。L-03 的举证边界保持不变。

## 独立验证与交付范围

| 验证命令 | 结果 |
|---|---|
| `git rev-parse HEAD HEAD^ personal main`、`git diff --stat 87f62d1..950c6ce`、`git diff 87f62d1..950c6ce` | `personal@950c6ce82fdf670696e2ac284468e238c9e661da`，父提交 `87f62d19c26ada5b4b62f671b68a305d65f07ba9`，`main@871e45b2fe0bf71a6e69163cb7d5487072d5b03a`。核对全部 12 个变更文件，新增 608 行、删除 73 行。 |
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -p no:cacheprovider -q` | 141 通过，9 项集成测试按配置排除，12.84 秒。沙箱内未重跑真栈。 |
| `.venv/bin/python -m ruff check --no-cache src tests`、`.venv/bin/python -m mypy --cache-dir=/dev/null src` | Ruff 通过，mypy 核查 19 个源文件，无问题。 |
| `env -i PATH="$PATH" docker compose -f deploy/docker-compose.yml config -q` 及同配置 `config --format json` | 退出 0。项目名 `strata-personal`，四服务，仅 PostgreSQL 和 Milvus 在回环地址发布端口。 |
| `git diff --check 87f62d1..950c6ce`、`git diff --exit-code HEAD --stat` | 均退出 0，主仓无已跟踪文件改动。 |
| `git -C vendor/AtlasRAG rev-parse HEAD strata/m1`、`git -C vendor/AtlasRAG status --short --branch --untracked-files=all`、`git -C vendor/AtlasRAG diff --exit-code ddaddf0 --stat` | 分支及 HEAD 均为 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`，工作树和暂存区干净，无未跟踪文件。 |

- **假设与升级边界**　M-02 以重新扫描过来源文档为前提。旧库的无前缀字符串无法可靠区分 ID 和原悬空路径。按 `worker-fix-r1.md:19` 使用原配置重新入库，确保涉及的来源文档在本次扫描中被接纳。
- **改动文件清单**　仅新增 `.orchestrator/phases/personal-mcp/review-r2.md`。未改业务源码、测试、部署或 vendor，未提交 Git。
- **遗留问题及需要 Orchestrator 协助**　请分诊 M-06。建议修正后复跑上述离线门禁，并在宿主现有 G3 环境用 `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -m integration -q tests/test_personal_integration.py -k 'binding_and_whole_batch or visible_workspace'` 核对原有缺失目录和重叠保护。当前两批 G3 的 9 项实证已核完。
