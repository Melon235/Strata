# 总结论：需修正

审查 `personal@87f62d19c26ada5b4b62f671b68a305d65f07ba9` 相对 `main@871e45b2fe0bf71a6e69163cb7d5487072d5b03a` 的全部改动。发现 **高风险 2 项、中风险 5 项、低风险 3 项**。优先处理物化副本被当作现行文档、已绑定空工作区清除其他项目向量两条路径。两者均可在本地顺序执行的同步中触发。

离线 G1、G2 通过。宿主 G3 日志和 JUnit 均记录 6 项通过、0 跳过。下述新增复现使用内存数据、真实生产函数及注明的替身，未在沙箱重跑宿主真栈。

## 高风险必须修正

### H-01　扫描物化副本会让草案重新成为现行证据

- **位置**　`src/strata/ingestion/ingest.py:134-145,241-246,284-286`，`src/strata/ingestion/doc_parser.py:258-264,288-316,451-509`，`src/strata/adapters/atlasrag_adapter.py:69-70`。对应定稿 §2.1、§3.3、§4.1。
- **触发与证据**　将 `STRATA_DOCS_DIR` 设为 `docs`，`STRATA_DATA_DIR` 设为 `docs/runtime`。源 `a/README.md` 只有正文，`a/kep.yaml` 指定 `kep-number: 20` 和 `status: draft`。扫描器只收到源根和用户排除项。用内存目录模拟每轮写入预定的 `relative_source` 和原始字节，运行真实 `scan_documents → prepare_document → plan_sync`。连续三轮准入数为 1、2、3，均无冲突。第二轮新增的 `runtime/objects/<hash>/doc.md` 没有 sidecar，状态为 `active`，`is_current=True`。
- **影响**　副本可在默认模式通过 4A，返回同一份草案正文和错误的来源路径。普通 Markdown 会持续产生新副本，带显式 ID 的副本还会导致下次同步因重复 ID 失败。默认隐藏目录通常避开此问题，合法的自定义路径仍可触发。
- **最小修正**　在首次绑定和写入前按解析后的真实路径核对源目录与 `data_dir/objects`。对可进入扫描的物化树拒绝重叠配置并给出迁移提示，或将其保留为专用输出并统一排除目录及指向其中的文件别名。避免误伤默认隐藏目录。回归应连续同步两次，确认仅有原始草案、默认查询无该正文，且已有副本不会继续作为现行行复用。

### H-02　已绑定但无业务行的工作区可接管后来被其他项目填充的集合

- **位置**　`src/strata/ingestion/ingest.py:111-124,264-273`，`src/strata/adapters/atlasrag_adapter.py:114-116,334-338`，`vendor/AtlasRAG/src/atlasrag/domain/ingestion/source.py:124-127`，`vendor/AtlasRAG/src/atlasrag/services/sync/recovery.py:241-272`。对应定稿 §1.3、§3.3 步骤 1 和 3d。
- **触发与证据**　A 在空文档目录首次同步并绑定空集合。B 使用独立 PG 和物化目录，误用同一默认 collection，在仍为空的集合写入 `intro.md`。随后 A 新增不同内容的 `intro.md` 再同步。第三次检查得到 `bound=True, published=False, nonempty=True`，现有校验放行。独立调用实际配置、指纹和预计算函数确认两项目同 D、异 R。用内存索引和 PG 读取替身执行 vendor 真实 `DocumentRecoveryService.cleanup_non_current`，观察到删除 B 的 R、仅余 A 的 R，清理返回 `True`。
- **影响**　B 的 PG 仍显示已发布，向量已被 A 删除。误接发生在空库绑定之后，已有 G3 只测了第一次绑定时集合已经非空的情形。独立 PG 的写锁无法识别该顺序错误。
- **最小修正**　向集合校验传入旧行业务状态。只要 `previous` 为空且集合非空，就在初始化和任何业务写入前拒绝接管，即使已有绑定。区分“没有业务行”和“只有未发布待办”，保留后者合法的中断重放。补两个独立 PG 顺序复用同一空集合的回归，断言 A 后续写入被拒且 B 的完整投影不变。

## 中风险建议修正

### M-01　目录排除模式误保护已消失的同名文件

- **位置**　`src/strata/ingestion/doc_parser.py:141-165,465-490`，`src/strata/paths.py:62-77`，`src/strata/ingestion/ingest.py:98-106`。对应定稿 §2.1、§2.4、§3.3 步骤 4。
- **触发与影响**　使用目录排除模式 `**/test*/` 时，文件 `adr/test-plan.md` 正常入库。删除该文件后，`confirmed_missing` 对包括文件名在内的每个前缀调用 `matches_directory`。离线复核得到文件匹配为假、目录匹配为真，`plan_sync.missing` 从不带该模式时的 1 变为 0。旧正文仍可召回，后续迁移同 ID 还会被误判为受保护冲突。
- **最小修正**　仅对真正的祖先段检查目录模式，末段按文件匹配规则及已记录的排除集合判断。增加 `adr/test-plan.md` 删除应清理、`adr/test-plan/x.md` 因目录排除仍保留的成对测试。

### M-02　已判定悬空的相对路径会被取代链和一跳展开重新解释为 ID

- **位置**　`src/strata/ingestion/doc_parser.py:384-407,415-423`，`src/strata/pipeline/service.py:28-40,96-110`。对应定稿 §2.1、§4.1。
- **触发与证据**　`old.md` 写 `superseded_by: ./new.md`，实际没有 `new.md`，另有无关的 `elsewhere.md` 显式设置 `id: new.md`。真实两遍解析输出悬空告警并保存 `("new.md",)`。以两条预计算记录调用 `current_replacements`，得到 `elsewhere.md`。一跳展开也直接用存储字符串查 ID。
- **影响**　无关文档一旦通过相似度阈值，就可能被标为现行替代依据，改变原本应为 `EXPIRED_OR_DRAFT_ONLY` 的结果。角色和状态闸门无法纠正关系指向。
- **最小修正**　保留悬空引用及来源失效语义，同时区分已解析 ID 和未解析路径。可对悬空显式路径保留无歧义的路径表示，或单独保存已解析目标供展开。覆盖 `./`、`../` 归一化后与无关 ID 同名的取代及一跳用例，确保悬空时不发起对该 ID 的关系检索。

### M-03　重复 YAML 键可覆盖无效状态和失效声明

- **位置**　`src/strata/ingestion/doc_parser.py:228-235,258-264,280-297,335-343`，`tests/test_personal_parser.py:136-157`。对应定稿 §2.1、§2.2。
- **触发与影响**　`yaml.safe_load` 先把重复键折叠成一个字典，后续验证只看到最后的值。分别用两行 `status: null`、`status: active`，以及两行 `superseded_by: [new]`、`superseded_by: []` 运行解析和预计算，两份均成为 `active`。前者本应写前拒收，后者会丢失失效声明。相邻 `kep.yaml` 共用该加载器。
- **最小修正**　使用局部 SafeLoader 或在构造映射前检查顶层显式重复键，报出文件和冲突键。为 Frontmatter 和 sidecar 补重复状态、关系键用例，确认预检失败时没有绑定、删除或发布。

### M-04　取消与清理失败同时发生时，取消信号会被覆盖

- **位置**　`src/strata/runtime.py:28-37,198-214,221-244,287-305`，`src/strata/mcp_server.py:146-150`，`tests/test_personal_mcp.py:357-370,569-582`。对应定稿 §5.4。
- **触发与证据**　首次 query 等待 BGE 初始化时取消任务，同时令已加载 torch 的 `cuda.empty_cache()` 抛 `RuntimeError`。使用真实 `PersonalRuntime.query`、模型上下文和退出栈，替换设备、初始化及后端 I/O。复核结果为 Milvus 已关闭、`_query is None`，但最终抛 `RuntimeError` 且 `task.cancelled() == False`。单独让栈中关闭回调抛 `OSError` 也能覆盖原取消。
- **影响**　工具的普通异常处理会将取消转成 `SERVICE_ERROR`。已有取消回归仅覆盖所有关闭动作均成功的路径。
- **最小修正**　在模型初始化上下文及局部栈退场时保留原始 `CancelledError`，继续逆序清理，将次生错误类型以异常注记保留后重新抛出原取消。正常退场的资源关闭错误仍按原契约处理。增加取消叠加清理失败、随后可重试的回归。

### M-05　按 README 上手后切到 stdio 会使用另一物化目录

- **位置**　`README.md:7-23,38-43,49-59`，`src/strata/config.py:25-26`，`src/strata/ingestion/schema.py:126-140,241-249`。对应定稿 §6.3。
- **触发与影响**　在 Strata 仓库按教程入库一个外部项目时只导出了 `STRATA_DOCS_DIR`，绑定的 `data_dir` 为 Strata 仓库下的 `.strata-data`。stdio 示例显式指向外部项目下的 `.strata-data`。用两组示例配置执行 `WorkspaceBinding.check` 确认失配。握手仍成功，实际两项工具都会遇到绑定错误。
- **最小修正**　在第二步同时导出与 stdio 示例相同的绝对 `STRATA_DATA_DIR`，让 ingest、status、HTTP 和 stdio 共用同一组路径。说明已完成绑定的用户须沿用最初的绝对路径。

## 低风险后续注意

### L-01　带 UTF-8 BOM 的 Frontmatter 被作为普通正文

- **位置**　`src/strata/ingestion/doc_parser.py:273-287,335-343`，`README.md:61-84`。
- **触发与影响**　带 BOM 的 Markdown 首行实际为 `\ufeff---`。离线样例中的 `status: draft` 被收入正文，状态默认成 `active`。定稿 §2.2 要求首行精确匹配，未规定 BOM，按兼容边界记录。
- **最小修正**　仅在解析视图去除开头的 UTF-8 签名，继续对原始字节计算 SHA-256，或对该格式明确拒收并提示另存为无 BOM 的 UTF-8。

### L-02　显式 ID 的控制字符校验未覆盖 C1

- **位置**　`src/strata/ingestion/doc_parser.py:322-334`，`src/strata/models.py:41-44`。
- **触发与影响**　YAML 双引号转义的 `id: "x\u009fy"` 经加载后含 Unicode 类别 `Cc` 的字符。实测能通过解析和投影预计算，影响标识符的显示和核对，偏离定稿 §2.2 的无控制字符约束。
- **最小修正**　按 Unicode `Cc` 检查解码后的 ID，补 C1 转义用例。

### L-03　Codex 用例未校验探针结果和工具来源

- **位置**　`tests/test_personal_integration.py:589-633`。
- **触发与影响**　当前按工具名收集所有 `completed` 事件，仅检查探针名称出现。若探针业务返回 `SERVICE_ERROR`、匹配为空，或配置中有同名工具，后续查询返回正确引用仍可能让测试通过。独立的 HTTP 和 stdio 用例已经检查探针命中，本项仅影响 Codex 端的证明强度。
- **最小修正**　按本次 `strata_personal` 服务过滤事件，保留顺序，并断言探针先返回 `OK` 和 `retry`，随后查询命中同一文档，继续核验行号、原文和 SHA-256。

## 完成项与定稿核对

本节路径中的 `design-final.md`、Worker 报告与宿主归档均位于 `.orchestrator/phases/personal-mcp/`。已核读定稿、`worker-report.md`、`worker-fix-g3.md`、`worker-fix-g3-r2.md`、`worker-fix-g3-r3.md`，按最终提交核对生产代码和测试。

| 定稿 | 除上述发现外的核对结果 |
|---|---|
| §1、§6 | 删除鉴权、缓存、路由、复核和旧企业部署入口。`pyproject.toml:11-19` 无直接 PyJWT，注册 `strata`。`runtime.py:65-76,120-125` 仅保留底座占位值和关闭的缓存开关，`pipeline/retrieval.py:110` 未传父段缓存。四态处置见 `AGENTS.md:3-10`。 |
| §2、§8.1 | `ingestion/doc_parser.py:168-225,258-362,371-427,429-514,528-686` 区分缺失、显式空值和未知状态，`replaces` 进入 `supersedes`。标题与角色来自正文及源 stem，围栏、裸标题、闭区间行号、重复 ID、软链越界、三项子段上限和 vendor 校验均有实现。`adapters/atlasrag_adapter.py:140-148` 将已归一化关系计入元数据哈希。 |
| §3、§8.1–2 | `ingestion/ingest.py:52-75,85-124,134-166,171-207,232-284` 以专用 PG 会话持非阻塞写锁，传递迁移 DSN，两遍预检和冲突批判定先于绑定，物化后才构造 SourceFile。`ingestion/schema.py:201-239` 处理缺绑定旧行，绑定和 ensure_domain 同事务。集合存在性异常向上传播，首条探测使用 aclosing。 |
| §3.3 发布和恢复 | `adapters/atlasrag_adapter.py:162-208,228-344` 重置异目标后重读，按边界恢复，比较完整投影并复核，校验构建 READY 和 D/R，清理必须返回 True。`ingestion/schema.py:340-435` 锁检待办，在同一事务内清旧行、写锚点、以 UTC 更新安全元数据并发布。删档依次隐藏、向量归零、移除物化、PG 清除。vendor Strong 迭代见 `vendor/AtlasRAG/src/atlasrag/providers/index/milvus.py:724-794`。 |
| §4、§8.3 | `pipeline/probe.py:29-74` 使用 PG 现行集与显式映射。`pipeline/retrieval.py:125-249,251-324` 执行双路召回、PG 字面量、RRF、空池早退、实际送排上限、降级失败、未评分尾部过滤和父段核验。`pipeline/service.py:24-41,62-125` 与 `pipeline/budget.py:78-92` 覆盖现行闸、显式 history、五跳防环、单跳角色过滤、首段超限和最多三段。 |
| §5 | `cli.py:49-84` 转交预热选择。`mcp_server.py:55-152,174-269` 共享参数中间件和两个只读工具，HTTP 限额、IPv6 白名单及超限小包可核。`runtime.py:171-306` 分阶段加锁、成功后移交资源，回收仅读取已导入的 torch，Linux 尝试 trim。冷握手、首次直查、重试、并发、取消和 EOF 测试见 `tests/test_personal_mcp.py:517-614`，其中生命周期故障使用后端替身。 |

上表省略的 Strata 源码目录前缀为 `src/strata/`。vendor 的 `BuildRequest` 和 runner 参数分别见 `vendor/AtlasRAG/src/atlasrag/graphs/indexing/contracts.py:18-32`、`vendor/AtlasRAG/src/atlasrag/application/document_build.py:137-170,218-226`。原地更新与修复分别见 `vendor/AtlasRAG/src/atlasrag/providers/index/milvus.py:637-694`、`vendor/AtlasRAG/src/atlasrag/services/sync/current_repair.py:179-221,297-311`。

## 独立验证与宿主实证

| 验证命令或归档 | 结果 |
|---|---|
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -p no:cacheprovider -q` | 112 passed, 6 deselected in 12.83s。默认配置排除 integration。 |
| `.venv/bin/python -m ruff check --no-cache src tests` | All checks passed! |
| `.venv/bin/python -m mypy --cache-dir=/dev/null src` | 19 个源文件无问题。上述 Python 命令均额外设置 `PYTHONDONTWRITEBYTECODE=1`。 |
| `env -i PATH="$PATH" docker compose -f deploy/docker-compose.yml config -q` 和同环境 `config --format json` | 退出 0。项目 `strata-personal` 仅 postgres、etcd、minio、milvus。仅发布 `127.0.0.1:15432→5432` 和 `127.0.0.1:29530→19530`。 |
| `git diff --check 871e45b..87f62d1`、`git diff --numstat 871e45b..87f62d1`、`git log --oneline 871e45b..87f62d1` | 差异检查退出 0。45 个文件，增加 5,606 行，删除 11,531 行，范围包含 `49b9d7f`、`45d83a5`、`18292d0`、`87f62d1`。 |
| `git -C vendor/AtlasRAG rev-parse HEAD`、`git -C vendor/AtlasRAG --no-optional-locks status --short --branch --untracked-files=all`、`git -C vendor/AtlasRAG diff --exit-code ddaddf0 --stat` | `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`，工作树、暂存区和未跟踪文件检查均干净。 |
| `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:tests HF_HUB_OFFLINE=1 .venv/bin/python -` 内存复核 | 除逐项复现外，使用锁定快照中的真实 Qwen3/BGE tokenizer。3,000 行代码分为两段，Qwen 分别为 7,796 和 7,205 tokens。21,000 个 `㍑` 分为 12 个同一行子段。两例均无缝还原且 `validate_chunk_set` 为 PASS。将 `"㍑" * 1024` 与 `"a b c d e f " * 860` 配对实得 8,237 tokens，经真实 query 和送排前检查返回空 `SERVICE_ERROR`，评分替身调用 0 次。 |

**G3 归档核对**　`g3-integration-r3.log:8-21` 与 `g3-junit-r3.xml:1` 用例名一致。日志为 6 passed in 736.41s，XML 为 6 项、0 失败、0 错误、0 跳过，耗时 736.392 秒。日志另记 `LEFTOVER_PG_DBS: none`、`LEFTOVER_MILVUS: []`。

- `tests/test_personal_integration.py:68-162,183-266` 创建独立 PG 库和随机集合。嵌入计数包装器调用原实现。前四项复用各用例内的 Qwen，计数证明标题、状态单改没有新增 `embed` 调用。正文回退、换 ID、双文件交换及删除均有状态断言。删档检查真实向量、PG 文档和副本归零，未另发删除后查询。
- `tests/test_personal_integration.py:269-454` 在 vendor 发布前后、实际 upsert 之后和实际向量删除之后注入中断，检查隐藏、恢复及复用。另测锁冲突、坏根、端点不符、新库接非空集合、排除保护、软链、不可读目录和已发布库接空或缺失集合。不可读目录由注入 PermissionError 模拟。
- `tests/test_personal_integration.py:493-564,579-633` 先运行原生 stdio 子进程，正常退出后再启动 HTTP。两种传输均核验 `retry.md` 第 5–7 行、完整正文和原始 SHA-256。子进程退出码与多余 stdout 检查见 `tests/test_personal_mcp.py:392-453`。Codex 用例运行真实 CLI 并检查工具事件。两项 E2E 都把阈值设为 0，证明传输及溯源链路，默认 0.35 的行为另由代码和离线测试核对。

## 假设、改动文件与后续

- **假设**　按单机、顺序同步和配置允许的自定义目录审查。H-02 特指误用同一集合的防错场景。宿主栈版本与提交归属采用 Orchestrator 提供的信息，日志及 XML 本身可核对用例、计数和时长。
- **改动文件清单**　仅 `/home/melon/projects/Strata/.orchestrator/phases/personal-mcp/review-r1.md`。未改业务源码、测试、配置或 vendor，未提交 Git。
- **遗留问题与需要 Orchestrator 协助**　高、中风险修正后复审。建议宿主在原有测试环境加入 H-01、H-02 和 M-01 的真实同步回归，保留独立测试库和集合清理。可在原 G3 配置下执行 `HF_HUB_OFFLINE=1 STRATA_TEST_CODEX=1 .venv/bin/python -m pytest -m integration -vv -rs tests/test_personal_integration.py`。
