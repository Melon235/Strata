# 总结论：需修正

审查范围为 Strata `82765ef..4b92cce` 的 13 个文件。发现高风险 2 项、中风险 4 项、低风险 1 项。宿主 G3 的 14 项通过记录成立，T3 的一跳归因、T4 的历史模式、T5 的预算边界均有有效断言。阻断验收的主要问题是受限编号仍有路径进入模型或冲突摘要，以及 JWT 在最终授权查询期间过期后仍可能开始交付。

## 高风险必须修正

### H-01　引用识别漏掉冻结正文和项目自身采用的编号写法

- **位置**　`src/strata/models.py:645`、`src/strata/adapters/atlasrag_adapter.py:1248`、`src/strata/pipeline/verifier.py:107`。语料依据为冻结快照 `3dec25b3d2f6` 下 `3939-allow-replacement-when-fully-terminated/README.md:326`、`:328` 及同目录 `kep.yaml:19`。项目里的并列编号写法见 `data/probe_map.yaml:9`。
- **触发与影响**　只授权 3939 时，其已声明关系 3329 应受 Q1 保护。冻结原文的显式链接位于第 326 行，而第 328–333 行是单独的可检索子段，以 “In 3329” 引出该提案的决定。当前提取器识别不到这处编号。该子段进入候选时可以送入 BGE，父段随后因第 326 行被剔除也无法撤回模型输入。同一个提取器校验冲突摘要时，对仓库已有的 `KEP-3329/3939` 写法只提取第一项。两个已选父段都来自 3329 时，第二项可以随摘要对外交付。这个输出路径在 P1.2 已可通过注入 verifier 使用。
- **最小修正**　对源正文按当前观察已声明的关系编号识别独立编号，包括冻结语料中的这种用法。对冲突文本补齐带共同 KEP 前缀的并列编号，并逐一核对已选文档集合。用上述真实子段核对反向 ACL 下的 BGE 输入，再用同 KEP 双父段核对冲突回执。被剔除时仅保留已授权源依赖。

### H-02　最终门在授权查询完成前就采样了 JWT 到期时间

- **位置**　`src/strata/adapters/atlasrag_adapter.py:1000`、`:1019`、`:1040`、`:1122`。verifier 和发布共同使用此门，见同文件 `:1128`、`:1142`。
- **触发与影响**　JWT 在两把共享锁均取得时尚有效，随后在读取观察、读取物理文档或核对依赖期间到期。这些步骤包含异步数据库往返。门仍会 `yield`，verifier 可收到已经过期的请求所携带的正文，最终发布门也可能交出带证据的业务回执。锁能阻止并发撤权提交，不能阻止时间推进。G3 在取得 corpus 锁**之前**推进时钟（`tests/test_retrieval_integration.py:769`），覆盖的是另一个时序。
- **最小修正**　在共享门完成所有授权 I/O 和逐依赖核对后、交出控制权前，再用注入时钟检查 `now < exp`。保留拿锁后的首次检查以便尽早拒绝。用可控时钟覆盖授权行读取前有效、读取后恰好到期的情形，分别断言 verifier 零派发和最终回执全空。

## 中风险建议修正

### M-01　本地 BGE 接收子段前已释放撤权共享锁

- **位置**　`src/strata/adapters/atlasrag_adapter.py:1270`、`:1288`。底座实际派发见 `vendor/AtlasRAG/src/atlasrag/services/local_evidence/reranking.py:58`，本地 BGE 还会等待推理信号量，见 `vendor/AtlasRAG/src/atlasrag/providers/reranker/bge.py:168`。
- **触发与影响**　候选源或其引用目标通过 `before_rerank` 后，事务先提交并异步归还连接，之后才调用 reranker。单进程内并发的 ACL 更新可以在这期间提交。BGE 此时仍收到基于旧授权放行的子段。后续父段门和最终门能拒绝用户响应，影响限于本地模型输入。G3 的撤权派发屏障覆盖的是外置 verifier。
- **最小修正**　将现有本地 rerank 调用移入已取得的读门，复用当前事务、依赖和锁序。增加一项受控并发断言，验证撤权先完成时不派发，以及已获准派发时写者在评分退出后能继续。

### M-02　合法的退出码区间会让 verifier 报服务故障

- **位置**　`src/strata/models.py:647`、`src/strata/pipeline/verifier.py:98`、`:107`。冻结的 `3329-retriable-and-non-retriable-failures/README.md:371` 使用退出码范围 `40-42`。
- **触发与影响**　启用 verifier 后，若冲突点或逐字摘录包含这一范围，第二个正则分支会把纯数字区间当作 KEP 目录名。本轮直接对第 371 行调用生产提取器，结果为 `KEP-40`。即便两个父段、出处和摘录都合法，冲突仍会被转换成全空 `AUTH_OR_SERVICE_ERROR`。
- **最小修正**　为自由文本中的目录简写要求实际目录语境或可识别的文字 slug，保留显式 KEP 编号、并列编号和规范路径识别。补一条带冻结退出码区间的合法冲突正例，同时保留未选 KEP 引用的拒绝用例。

### M-03　G1 的故障测试跳过了真正负责解释模型降级状态的代码

- **位置**　`tests/test_probe_and_acl.py:720`、`:728`；生产判定在 `src/strata/adapters/atlasrag_adapter.py:1218`、`:1226`、`:1286`、`:1292`。定稿 `design-final.md:226` 要求离线覆盖模型未初始化或故障。
- **触发与影响**　现有测试用直接抛异常的 mock 替换整个 `search_children`。实际 Dense/BM25 可以返回带空候选的 `UNAVAILABLE`，reranker 可以返回 `degraded` 候选池。如果适配层日后误把这些值当空召回，现有测试仍会通过。当前生产代码有显式拒绝分支，此项为验收覆盖缺口。
- **最小修正**　保留真实 `search_children` 和服务入口，在 provider 或检索分支一层分别注入 Dense/BM25 不可用、BGE 未初始化或降级。断言全空错误回执、`stamp is None`、无依赖，并以正常空召回作对照。无需数据库或 GPU。

### M-04　只覆盖目标提交时，返回的提交与实际用于检索的切面可以不一致

- **位置**　`src/strata/config.py:70`、`:74`、`:76`；时间过滤和版本判定分别在 `src/strata/adapters/atlasrag_adapter.py:1032`、`src/strata/pipeline/service.py:232`。
- **触发与影响**　宿主仅设置新的 `STRATA_TARGET_COMMIT` 时，配置接受新 SHA、清空旧 tag，却继续使用冻结默认提交的时间和版本。切换到更早的提交时，查询可按较晚时间检索、按较晚版本标记父段为现行，并把结果标在较早 SHA 下。这一问题无需伪造工具参数。现有配置用例同时提供了所有覆盖值（`tests/test_probe_and_acl.py:332`）。
- **最小修正**　当宿主选择了与冻结记录不同的提交或仓库时，要求显式提供对应的提交、时间和版本，或从本地已知的同一目标记录整体载入。对不完整覆盖报配置错误，增加只改 SHA 与完整切换两组配置断言。

## 低风险后续注意

### L-01　随阶段交付的 G3 文本日志没有保留 T3 实得分数

- **位置**　`tests/test_retrieval_integration.py:352`、`.orchestrator/phases/P1.2-retrieval-pipeline/g3-integration-r1.log:12`、同目录 `worker-report.md:61`。
- **触发与影响**　T3 将一跳父段 ID 和分数交给 `record_property`。提供的日志只有测试名与通过状态，阶段目录中没有对应的 JUnit 记录。可复核一跳归因断言已通过，无法从交付记录读出该次的具体分数。
- **最小修正**　归档宿主这次生成的 JUnit 属性，或在下次指定复跑时将该属性随阶段日志留存。无需为此调整排序或预算。

## 规格与验证记录

| 核查范围 | 核查结果 |
| --- | --- |
| §3.1–3.2 配置和身份 | 请求模型禁止额外字段，身份来自已验签主体，工具参数不能覆盖切面。认证固定 HS256、零时钟容差，校验签名、签发者、受众、TTL 和时间声明。逻辑与物理授权均参与切面选择，水位要求严格大于。见 `src/strata/auth.py:60`、`:82`、`src/strata/models.py:40`、`src/strata/adapters/atlasrag_adapter.py:1010`。时效与宿主覆盖分别见 H-02、M-04。 |
| §3.3–3.4 状态、依赖和探针 | 探针按路径边界匹配、只取授权元数据，已取代的 implemented 观察退出现行集合。空匹配和正常匹配都经过发布门。公开错误字段及空回执约束见 `src/strata/models.py:465`、`:594`、`:609`，探针见 `src/strata/pipeline/probe.py:81`。引用边界见 H-01、M-02。 |
| §3.5 读写锁与兼容性 | 读门先按域排序锁 `domain_security_state`，再锁 corpus 单行，其余授权查询用普通 SELECT。发布先更新物理文档安全状态再递增 generation。ACL 写者不等待 generation。未发现相反锁序。事务通过 `finally` 归还连接，发布栈持锁到调用方退出。P1.1 写入逻辑及 `authorized_at` 调用签名、半开区间和物理 current 交集保留。见 `vendor/AtlasRAG/src/atlasrag/repositories/postgres/domain_security.py:67`、`src/strata/adapters/atlasrag_adapter.py:305`、`:872`、`:939`、`:955`、`:990`。 |
| §3.5 检索、父段和关系 | Dense 逐个去重问句检索，以 RRF 合并。精确符号按授权物理对、child 类型及角色筛选，转义后区分大小写，保留真实 BM25 分。无分尾部丢弃。父段展开前复核精确观察，回取后校验物理身份、角色、blob、章节和正文。关系遍历只沿授权切面，记录经过的授权观察。见 `src/strata/adapters/atlasrag_adapter.py:426`、`:457`、`:1297`、`:1335`、`:1360`、`:1447`。 |
| §3.6–3.8 路由、预算和 4A | 路由只收请求信息，超时或输出非法会回退。只有请求显式指定 history 可交付非现行正文。阈值包含 0.35，按 (D,R,parent_id) 取最高分并去重。原子预算最多三段，首段超限立即返回，后续超限整段跳过。四类业务状态共用最终门。见 `src/strata/pipeline/router.py:44`、`src/strata/pipeline/budget.py:46`、`:111`、`src/strata/pipeline/service.py:165`、`:195`。 |
| §5 终审批注 | 同 KEP 两个不同父段可构成冲突，两类摘录均有 240 字符上限。G1 使用轻量计数器。宿主 verifier 取消用例在 PG 确认写者阻塞后取消读者，并等待撤权提交，确实验证了该路径的锁清理。见 `src/strata/pipeline/verifier.py:19`、`:83`、`tests/test_router_and_verifier.py:382`、`tests/test_retrieval_integration.py:859`。 |

- **独立离线验证**　`.venv/bin/python -m pytest -p no:cacheprovider -q` 得到 **80 passed, 25 deselected**。`.venv/bin/ruff check --no-cache src tests` 通过，`.venv/bin/mypy --cache-dir=/dev/null src` 检查 16 个源文件通过。另对整仓运行 Ruff，在范围外的既有 `.orchestrator/codex_orchestrator.py` 得到 39 项提示。以 `PYTHONPATH=src HF_HUB_OFFLINE=1` 调用生产 tokenizer，仅计冻结父段正文，独立得到 **1762、362、91、96** tokens，对应 JobSpec API、Evaluation、Defaulting and validation、Preemption Retry Matrix。
- **G2 与差异边界**　`git diff --check 82765ef 4b92cce` 通过。主仓 HEAD 为 `4b92ccecb37f098aebe00801c07aee4b175a2b3e`。vendor 的 `git status --porcelain --untracked-files=all` 为空，分支及提交为 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。
- **宿主 G3**　核对 `g3-integration-r1.log:10` 至 `:25`，**14 passed in 636.31s**。T1 禁止实际检索 provider 被调用。T2 比对完整冻结行段。T3 默认组记录真实关联父段并与最终证据逐字段比对，受控组仅固定首轮，开关一跳对 3939 的出现有正反断言。T4 逐字比对草案表格和 Note，并分别验证两个用户。T5 固定 JobSpec 首段，分别断言 1762 完整交付、1761 空结果，另取真实无关查询的 BGE 分数检验阈值。发布和 verifier 的屏障使用 `pg_blocking_pids` 确认实际阻塞。相应入口为 `tests/test_retrieval_integration.py:257`、`:296`、`:329`、`:370`、`:411`、`:451`、`:636`。本轮沙箱未重跑宿主 G3。
- **交接**　审查按 M1 单进程、本地 Qwen/BGE 和已实现的可注入 verifier 契约进行。本轮仅写入本报告。修正后，请 Orchestrator 在宿主复跑受影响的撤权、到期和双用户用例，并保留 T3 分数记录。
