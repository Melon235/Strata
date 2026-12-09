# 总结论：需修复高或中风险后复审

真机 G3 的七项均已通过。阻断本轮验收的是一个跨库并发问题：同一 KEP 的两个物理版本可以同时通过登记检查，其中一个在 AtlasRAG 已设为 current 后被 Strata 拒绝。失败版本会使全库核验持续报告不可服务。另有六项中风险、两项低风险。下列并发结论来自锁、事务和异常分支的代码审查，真机日志只作为其实际执行用例的证据。

## 高风险必须修正

### H-01　不同物理版本竞争发布时，失败方可留下无法由原观察重试清理的 current

- **位置**　`src/strata/adapters/atlasrag_adapter.py:415`、`:561`、`:992–998`。全库核验路径见 `vendor/AtlasRAG/src/atlasrag/services/sync/verification.py:101–111`、`:179–187`。
- **触发条件**　同一逻辑 KEP 的两份清单具有不同状态或 blob，因而取得不同的 D 锁。两份有限区间相交，两个登记事务都在任一观察发布前提交。`_predecessor` 只查已发布观察。构建锁即使把两次构建排成串行，第二个写者在开始构建前也不会重做登记检查。
- **影响**　第二个 D 可以完成 vendor 发布和向量写入，随后在 Strata 发布事务中因区间冲突回滚。该 D 尚无已发布观察，异常分支跳过收尾。重试同一清单会在登记时再次被拒。全库核验会遍历这个 current，但投影提供器从已发布观察算出的区间为空，抛出 `CanonicalDataError`（适配器 `:294–302`），最终返回 `UNSAFE_TO_SERVE`。逻辑 ACL 与精确时间查询仍阻止该观察返回。G3.3 的冲突发生在首份观察已提交之后（`tests/test_ingest_integration.py:624–636`），未覆盖这个时序。
- **修正建议**　在逻辑 ACL 行锁下为相交的在途观察建立明确的等待或冲突规则，再允许执行外部构建。保留同一意图的恢复入口，也为已经形成的失败孤立版本提供可重试的定向清理。用两个不同 D 和发布屏障做集成回归，断言胜方可读、generation 只加一次、失败方无遗留 current/向量、全库核验通过。

## 中风险建议修正

### M-01　持锁连接失效后，旧写者仍可修改同一 D 的索引

- **位置**　`src/strata/adapters/atlasrag_adapter.py:372–380`、`:934–937`、`:981–991`。
- **触发条件**　专用 PG 会话在长时间嵌入、等待构建槽或分批更新期间单独断开，例如部署设置了空闲会话超时。PG 释放 session advisory lock，进程、业务连接池和 Milvus 客户端仍在运行。
- **影响**　另一个写者可取得同一 D 的锁。旧写者只在外部写结束后才执行 `SELECT 1`，发布也使用另一条池连接。旧批次可以覆盖新写者已经核验的外包；旧调用即使最终报错，也不能撤销这些写入。若覆盖后区间变窄，PG 已发布观察的 child 会被 Milvus 时间过滤漏掉。普通 Python 异常退出时的 `finally` 关闭连接不能处理这种失锁时序。
- **修正建议**　使最终发布事务依附仍持锁的会话，在长操作中检测会话失效并停止后续批次。为失锁时可能已经发出的 Milvus 写保留可恢复的待核验状态，由重新持锁的写者按最终 PG 事实完成 Strong 核验与纠正。补一个仅中断持锁会话、业务进程继续运行的并发恢复用例。

### M-02　全库核验可漏报整份已发布 KEP 消失

- **位置**　`src/strata/adapters/atlasrag_adapter.py:1023–1032`；`vendor/AtlasRAG/src/atlasrag/services/sync/verification.py:99–112`、`:235–246`。
- **触发条件**　Strata 侧表仍有已发布观察，但对应的 vendor 文档及向量已一并缺失。例如 vendor 文档删除路径会先清向量，再删除 PG 文档与段（`vendor/AtlasRAG/src/atlasrag/services/sync/deletion.py:76–96`）。侧表复合外键只引用 Strata 内容版本。
- **影响**　核验从 vendor 的非空 current 枚举期望集合。缺失 D 不会触发 `PgStrataMetadata.load`，实际扫描中也没有这个 D，其他数据正常时会报告 `SAFE_TO_SERVE`。此时 `authorized_at` 已返回不到该观察，重放原清单仍会报告已复用。
- **修正建议**　在 Strata 的全库核验入口对照全部已发布观察的去重 `(D,R)` 与 vendor current，明确报告缺文档、缺 current 或修订不符；保留现有对原生文档和逐 child 投影的核验。在隔离库中增加“侧表完整、整份物理文档及其向量缺失”的回归。

### M-03　程序化入库入口可以把未核实的内容绑定到冻结 blob

- **位置**　`src/strata/ingestion/ingest_snapshot.py:64–78`、`src/strata/adapters/atlasrag_adapter.py:382–391`、`:751–785`、`src/strata/models.py:171–176`。
- **触发条件**　程序调用 `ingest_snapshot` 时传入与清单条目匹配、但 README 字节、解析后的 YAML 字段或行锚与该条目不一致的 `ParsedKepDocument`，且该观察首次导入。CLI 经 `load_snapshot` 会校验原文件，直接调用这一共同入库入口只核对 `doc.entry` 和重复 ID。
- **影响**　R 从调用方提供的正文计算，持久化溯源却使用条目声明的 Git blob。单独变化的标题、状态或行号也不会被物理正文的 vendor 校验发现。第一次发布即可留下来源或状态有误的观察，之后冻结身份检查会拒绝用正确元数据重放。
- **修正建议**　让可调用的入库入口接收清单与冻结原文位置，自行完成双 blob 校验和解析，已验证对象的写入作为内部步骤。若保留分离接口，须由同一份已核实原文字节派生入库元数据和行锚。补首次入库输入不一致的用例，断言在物化和 PG/Milvus 写入前失败。

### M-04　已有未发布物理行的非空主体未被统一拒绝

- **位置**　`src/strata/adapters/atlasrag_adapter.py:461–479`；`vendor/AtlasRAG/src/atlasrag/services/ingestion/persistence.py:267–275`、`:290–306`。
- **触发条件**　接管或恢复的物理行位于正确域和密级，尚无 Strata 已发布观察、current 为空，但行上已有主体。例如共享库内一次既有物理 ACL 更新可产生这种状态，vendor 的安全元数据更新没有 current 前置条件（`repositories/postgres/documents.py:207–218`，相对 vendor 的 `src/atlasrag/`）。正常从空库创建的 Strata 行默认主体为空。
- **影响**　非空主体检查嵌套在“current 既非空、也非预期 R”的分支中。已有行的构建保留其主体，因此 vendor 发布到 Strata 发布之间，物理 current 可带着旧授权。只依赖物理 current 和物理 ACL 的共库读取方会看到过宽授权；Strata 自己的 `authorized_at` 仍要求观察已发布。G3.6 检查的是正常新建行。
- **修正建议**　对已有 D 独立查询是否有已发布 Strata 观察。无已发布观察且物理主体非空时，在构建或恢复前拒绝并报告状态冲突。对已有已发布观察的 D 继续按权威 ACL 处理。补一个已有非空主体、current 为空的恢复用例。

### M-05　Unicode 分隔符会改写原文并使 Git 行锚偏移

- **位置**　`src/strata/ingestion/kep_parser.py:124`、`:141–149`；对应测试取样同样使用 `splitlines()`（`tests/test_kep_parser.py:49–50`）。
- **触发条件**　合法 UTF-8 README 的一个 Git 物理行中含 U+2028 等被 Python `str.splitlines()` 识别的附加分隔符。离线检查中，一份以 LF 分为三行的 Summary 含一个 U+2028，解析得到父段闭区间 1–4。
- **影响**　正文里的原字符被换成 LF，后续 child 和父段行号多算一行。使用相同切行函数的原文对照仍会通过。AtlasRAG 自身的文本规范化只转换 CRLF/CR（`vendor/AtlasRAG/src/atlasrag/domain/ingestion/elements.py:55–68`）。
- **修正建议**　明确按支持的物理换行格式切行，保留正文中的 Unicode 字符。用原始字节中的 LF 边界作为独立断言，同时覆盖 CRLF 和 U+2028 的文本、父子段闭行号及字符偏移。

### M-06　G3.7 的负例不能区分正常零命中和后端不可用

- **位置**　`tests/test_ingest_integration.py:459–460`、`:1013–1049`；`vendor/AtlasRAG/src/atlasrag/services/local_evidence/retrieval.py:149–161`、`:189–200`。
- **触发条件**　某个负例的真实搜索返回依赖错误。两路检索都可将该错误转换为 `UNAVAILABLE` 加空候选，测试只取 candidates。角色正例也只检查同一 D 或分支非空，而该 D 同时含两类角色。
- **影响**　“普通行无 Strata 键”和“区间外零命中”等断言可能在搜索失败时变绿。角色谓词失效时，同一 D 内的另一类 child 也可能满足断言。现有 7/7 记录没有区分这些结果。
- **修正建议**　分别断言 dense、BM25 的正常负例为 `EMPTY`、正例为 `OK`。用 PG 溯源独立核对每个返回 child 的 `section_role`，并对表格或 Alternatives 用例断言至少一个已知目标 child。保留已有空集合零调用的 vendor 单测。

## 低风险后续注意

### L-01　无标题文字的 H2 不会结束上一白名单章节

- **位置**　`src/strata/ingestion/kep_parser.py:56`、`:76–80`。
- **触发条件**　白名单 H2 后出现独占一行的空 ATX 标题 `##`，其后有正文。离线检查确认后一节正文进入了前面的 Summary。
- **影响**　该小节的内容和行号被标成规范性条款。当前三份冻结样本的关键锚点已通过测试。
- **修正建议**　识别空 H1/H2 的结构边界，在此关闭前一准入区间；空标题不得开启新的准入区间。补一个无标题 H2 的小样例。

### L-02　CLI 连接池启动被取消时缺少对应关闭

- **位置**　`src/strata/ingestion/ingest_snapshot.py:181–183`、`:202–203`；已修正的测试 fixture 见 `tests/test_ingest_integration.py:287–289`、`:316–317`。
- **触发条件**　`pool.open(wait=True)` 已启动后台任务，在等待首批连接时调用被取消。CLI 的 `try/finally` 此时尚未进入。
- **影响**　复用同一事件循环的调用者可能留下池工作任务或连接。独立 CLI 进程退出时操作系统会回收资源。
- **修正建议**　将生产入口的 `await pool.open()` 一并放入现有关闭保障范围，用可取消的启动替身验证 `close()` 被调用。

## 已核对的实现与验证记录

- 两仓受审 HEAD 分别为 Strata `main@2c217053c82050369509dc80cb9dac2827b72387`、AtlasRAG `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。已核对主仓两次提交及 vendor 的 18 个源码文件、3 个测试文件。本次唯一新增文件为本报告。
- ACL 正常路径在同一事务锁逻辑行、更新已发布物理 ACL；没有已发布物理行时显式推进域 epoch。真实触发器按主体缩减推进 `min_token_iat`，读取端持域状态共享锁并检查签发时间、逻辑及物理主体。依据为 `src/strata/adapters/atlasrag_adapter.py:595–734` 和 `vendor/AtlasRAG/migrations/versions/20261207_0003_stage13_document_epoch.py:26–64`。新建行使用空主体，已有行的例外见 M-04。
- 公共 `QueryFilters` 和企业工具请求字段保持既有契约。Strata scope 要求域、密级、TEXT_CHILD 和显式发布集；两路共用经 JSON 字面量编码的表达式，空集在调用检索分支前返回。依据为 vendor `src/atlasrag/domain/requests.py:61–69`、`services/local_evidence/scope.py:199–270`、`services/local_evidence/retrieval.py:239–280`。
- 五张侧表的复合外键、快照唯一键和区间/行号 CHECK 与定稿一致。发布、关闭前任及 generation 递增同事务；正常同 D 重放零写入。跨 D 收紧在退出当前 D 锁后再取前任锁，该顺序避免同时持两把 D 锁。发布后收紧中断可对已知前任调用 `reconcile_envelope`。依据为 `src/strata/ingestion/schema.py:7–94`、`src/strata/adapters/atlasrag_adapter.py:561–593`、`:999–1002`、`:1034–1038`。
- Part I 仅新增三项行为版本，区间、ACL、快照号均未进入指纹。新观察沿用已绑定旧 R 的内容键时会在构建前被拒；完全相同的已发布观察沿定稿快速路径返回原 R。候选、PARSED 恢复、全库核验及 current 修复均接入 PG 投影提供器。原地更新读取完整目标行，使用 Strong 回读比较向量及其他字段。依据为 vendor `src/atlasrag/config/fingerprint.py:29–36`、`providers/index/milvus.py:637–722` 及适配器 `:452–477`、`:791–840`、`:960–970`。

| 验证来源 | 命令或记录 | 结果 |
|---|---|---|
| 本轮，Strata 根目录 | `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider` | 15 passed，7 个 integration deselected，2.52 秒 |
| 本轮，Strata 根目录 | `.venv/bin/ruff check --no-cache src tests`；`.venv/bin/mypy --cache-dir=/dev/null src/strata` | Ruff 通过，mypy 检查 9 个源码文件通过 |
| 本轮，两仓 | `git diff --check 5db46c9..2c21705`；`git -C vendor/AtlasRAG diff --check 911380c..ddaddf0` | 均退出 0 |
| 本轮，vendor 根目录 | `PYTHONDONTWRITEBYTECODE=1 ../../.venv/bin/python -m pytest -q -p no:cacheprovider tests/contract/test_config_and_fingerprints.py tests/contract/test_requests_and_retrieval.py tests/stage13/test_strata_path_a.py -k 'not document_build and not recovery_reuses and not metadata_upsert'` | 336 passed，5 deselected。较宽选择在本沙箱未结束，已中止，该次未计为通过 |
| 本轮，解析边界 | `PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -` 调用 `parse_sections`，使用内存中的 LF、CRLF、U+2028 及空 H2 样例 | CRLF 父段 1–2；另两项实测偏差见 M-05、L-01 |
| Worker，vendor 完整默认集 | `/tmp/strata-p11-vendor-final.log:10`、`:236` | 4062 passed，4 skipped，129 deselected；其中 1 项在收集时跳过 |
| Orchestrator，真机 G3 | `.orchestrator/phases/P1.1-ingestion-snapshot/g3-integration-r2.log:10–18` | PostgreSQL 17.8、Milvus 2.6.20、Redis 8.2、CUDA Qwen3 的环境信息由 Orchestrator 提供；日志记录 7 passed，655.16 秒。此前 schema DSN 编码修复由独立离线测试覆盖 |

**假设与遗留**　以本地冻结清单和锁定 vendor 源码为准。授权预选消费服务端验证得到的 scope、签发时间与目标切面。P1.2 的最终授权复核、4A 与 P1.3 缓存不在本次入库 Gate 中。失锁、跨 D 冲突和整份物理文档缺失的结果为静态路径结论，本轮未在共享真机制造这些条件。

**需要 Orchestrator 协助**　Worker 修订后，请在隔离的 PG schema 和 Milvus collection 中运行补充的并发、恢复与检索断言，连同原 G3 一并留存结果供复审。
