## 总体结论

**需修改后定稿。** 首轮 9 项都有对应修订。构建指纹、三个样例的父段边界、企业 MCP 公共 schema 的隔离和测试计数口径已经写清。仍有可导致真实入库失败或发布错误数据的问题，主要涉及域权限触发器、跨事务写锁、候选恢复入口，以及观察与物理文档的绑定。路径 A 和现有五张表足以完成修正。

## 建议清单

下表的行号均针对本次读取的 v2 和锁定版源码。源码短路径相对 `vendor/AtlasRAG/src/atlasrag/`，迁移短路径相对 `vendor/AtlasRAG/`。

| 编号 | 优先级 | 问题 | 理由 / 证据 | 建议并入 v2 的修改与验收 |
|---|---|---|---|---|
| R2-01 | **P0 必须改** | 首次给物理文档分配 Strata 域可能直接失败；撤权还会影响同域旧 JWT，与 P1.0 所述行为有冲突。 | 已部署的迁移在每次物理文档变更后触发：目标域状态缺失时，非隔离域抛 SQLSTATE 23514；从非空主体集合撤掉成员时，触发器会推进旧域的 `min_token_iat`。应用再调用 `bump_epochs` 不能撤销这个副作用。MCP 拒绝签发时间小于或等于该水位的令牌。见 `migrations/versions/20261207_0003_stage13_document_epoch.py:26–38,52–73`、`repositories/postgres/domain_security.py:96–132,151–169`、`mcp/revalidation.py:90–101`；对照 `docs/atlasrag-recon.md:109` 和 `design-v2.md:188–190,205–210,242`。 | “初始化时幂等插入语料代次单例，并在首个物理写之前用 `ensure_domain` 确保目标域 epoch 行存在。沿用现有触发器，区分它已推进的域与仅发生逻辑授权变动、仍需显式推进的域。G3 从只完成 Alembic 迁移的空库导入；随后撤销一个 KEP，断言旧域令牌的水位结果，并用水位之后签发的同身份凭证验证仍可读的其余 KEP。” 将该行为与 P1.0 的同 JWT 预期明确对齐；若必须保留旧 JWT，需单独裁定授权契约，不能用跳过水位检查来验收。 |
| R2-02 | **P0 必须改** | ACL 控制函数可以修改已发布 KEP 的域和密级，但只更新 PG；步骤 2 的原地更新只写 JSON。 | 域和密级是 Milvus **顶层标量**。例如把已发布 D 从域 A 调到 B，PG 预选允许 B，正常检索仍按 B 过滤索引中标记为 A 的行，两分支都可能为空。G3.6 只查 PG 会通过。步骤 3 发现失配后返回步骤 2，也没有处理“R 已为 current、区间未变、只有 ACL 标量变了”的写入分支。见 `design-v2.md:59,192–199,205–210,242`、`providers/index/milvus.py:378–395`、`services/local_evidence/scope.py:208–226`。 | “仅修改主体时同步逻辑和物理 PG 权限；对域或密级的变更，明确已发布 D 的顶层标量更新、Strong 核验及失败重试顺序，转换中按最新权威 ACL 拒绝未获授权的读取。M1 若只需固定域/密级，更小的方案是在首次配置后显式拒绝变更，并从写入契约删除动态迁移承诺。G3 对选定语义跑一次真实双路检索，或验证拒绝后两库均保持原值。” |
| R2-03 | **P0 必须改** | 短事务锁无法串行覆盖 Milvus 扩区和最终发布；重新取得锁时仅复核 ACL 也防不住区间丢失。 | 步骤 1 提交即释放行锁。以原外包 [10,20) 为例，两个写者各自核验 [5,20) 与 [10,40)，后写者可以覆盖前一次扩展，导致 PG 已发布的左端切面在索引中消失。vendor 的 session lease 只覆盖单次 build，且 build 自行在独立连接取锁、退出时释放。见 `design-v2.md:186–204,240–241`、`application/document_build.py:175–202,242–247`、`repositories/postgres/locks.py:157–185`。 | “选定一种贯穿步骤 1–3 的同 D 写入串行机制。例如 Strata 用独立于 vendor build 锁键的 session advisory lock，导入、扩区、修复遵守同一顺序；PG 事务仍短，连接池为持锁会话预留容量。获锁后重读已提交外包；候选期望只合并本次待发布观察，先处理同 D 的未完成意图，避免把其他失败意图一并发布。中断后以 PG 已提交外包和该意图恢复，即使 Milvus 已部分变宽也逐行核对。在 G3.4/5 用屏障固定两写者的顺序，并断言旧、左、右三个切面均可检索、空档仍为空。” |
| R2-04 | **P0 必须改** | 首次物理行初始化和构建中断恢复缺少真实接入点。普通 build 能正确切分，并不能保证恢复时使用同一规则。 | v2 指定的 `DocumentBuildApplication` 在锁定源码中无对应类。实际 `DocumentBuildRunner` 内部由 prepare 创建物理行，调用前对它执行安全元数据 UPDATE 会找不到记录。另一个 `DocumentRecoveryService` 从 PARSED 恢复时硬编码 `build_chunks`，并自行构造 verification attempt；只向 `BuildResources` 注入回调会漏掉这条路径。build 也可能正常返回 FAILED 或 SOURCE_MUTATED。见 `design-v2.md:46–58,188–195`、`application/document_build.py:131,168–176,238`、`services/ingestion/persistence.py:233–257,290–293`、`services/sync/recovery.py:97–103,184–195,216–226`、`graphs/indexing/contracts.py:34–39`。 | “在 `DocumentBuildRunner` 的 prepare 创建新物理行时或其后、首次索引前设置权威域/密级，主体为空。Strata 装配下由恢复路径复用同一切分器和投影提供器，或让受管候选统一由 Strata 重新构建并阻止默认恢复接管。首次 build 只有 READY 且 PG current 与预期 (D,R) 相同才进入步骤 3；已为 current 的恢复用 current 核验路径。G3 增加 PARSED 后中断和一次非 READY 返回，分别验证恢复后 child ID/行锚与正常导入一致、失败时观察不可见。” |
| R2-05 | **P0 必须改** | 两个复合外键只校验 D/R 成对存在；可把 A 的逻辑观察绑定到 B 的有效物理对。快照唯一键也允许同一冻结 KEP 换起点后再次插入。 | 观察重复存储 doc_id、KEP 编号、路径、blob、状态，外键仅引用 D/R；段溯源也可带不匹配的 blob。按 v2 同形 PK/FK/UNIQUE 的内存约束模型，写入“观察 KEP-A → 内容 KEP-B”成功，同一 `(snapshot, KEP-A)` 改起点后再次写入也成功。若按观察查 ACL、按物理对取正文，这会破坏授权或出处绑定。见 `design-v2.md:126–150,159–180`。 | “以内容版本行为 D/R 到逻辑 KEP、路径、blob、状态的权威映射；从该行派生重复字段，确需冗余存储的字段用对应唯一键和外键保证相符。按本阶段一份冻结快照内每篇 KEP 一项的约定约束 `UNIQUE(snapshot_id,doc_id)`。同一项的重复导入要比较不可变清单字段（含原声明截止或其摘要），相同才复用。G3 直接验证跨 KEP 错绑与同快照改起点均被拒绝；不同快照的分离区间仍可发布。” |
| R2-06 | **P1 建议改** | 重放判断只明确处理已关闭观察。重叠关闭条件又可能把一条普通相交观察误判为后继。 | 同一未关闭观察重放时，与自身同起点，走不到“前任起点较早”分支；按“其余重叠拒绝”会与 G3.2 冲突。仅凭起点落在旧区间内，也区分不了具有后继依据的状态演进与窗口冲突，例如 [10,30) 遇到 [20,25)。关闭前任后，前任 D 的旧外包可能仍延伸至原截止，v2 只描述更新本 D。见 `design-v2.md:142,160–167,192–204,238–240`、`docs/atlasrag-recon.md:46–48`。 | “在任何外部写入前核对冻结身份；同一观察已发布且不可变内容一致时，无论是否已关闭都直接复用。未发布意图继续恢复。仅在约定的明确后继条件下关闭前任，例如较新可信快照替代同一逻辑 KEP 的开放观察；其他重叠原子拒绝。关闭先提交 PG 精确区间，再按前任 D 的已发布观察收紧并核验外包。G3 增加有歧义的相交区间被拒绝、generation 不变，以及前任 D 的收紧或可恢复待办。” |
| R2-07 | **P1 建议改** | Strata 内部入口仍可表示缺少时间或授权范围的调用；现有验收只列出显式空列表。 | v2 将 `target_commit_ts` 设为可空，并允许 `text_child_only=False`。原 hybrid 在 `published is None` 时加载全局 current；原 scope 允许域与密级同时为空。若直传的 resolved scope 和原授权参数同时存在，稿中也没指定采用哪个。公共接口兼容性已经处理，应补齐内部入口的必需参数。见 `design-v2.md:61–73,232,243`、`services/local_evidence/retrieval.py:222–238`、`services/local_evidence/scope.py:95–98,150–165`、`domain/requests.py:149–155`。 | “内部 Strata 调用由同一次可信预选提供目标时间、域/密级和显式物理对，固定 TEXT_CHILD；选择由 builder 建 scope 或传可信 resolved scope 其中一种。缺参或重复且不一致时拒绝，显式空集合返回空，两种情况都断言 snapshot.load、dense、BM25 调用数为 0。普通调用继续走既有入口。” |
| R2-08 | **P1 建议改** | G1 漏掉 v1 对非白名单 H2、Alternatives 角色的正反例；原生 TABLE 在 G3 变成可选。G3.4 的数量断言也不足以验证全行 upsert 保留了向量。 | 黑名单与父段交集为空，仍允许错误收录 Motivation；真实过滤器命中正确角色，也不能单独证明解析器给每个角色打对了标。路径 A 还承诺保留普通 TABLE 的 JSON。vendor 的 Strong `MilvusRevisionProjection` 明确不含向量，向量写错但维数和行数正确时标量核验仍可能通过。见 `design-v1.md:164`、`design-v2.md:53–59,94–97,218–224,237–243`、`providers/index/projection.py:71–98`。 | “恢复 G1 对 Alternatives 为 rejected_alternatives、其他准入段为 normative、非白名单 H2 零入库的断言；至少用一个原生 TABLE 记录做序列化或混库回归。在 G3.4 的隔离小样上，扩区前后按相同 child ID 读取并比较 dense_vector，断言 embed 调用为 0；同时比较非目标标量、正文和 BM25 输入。Strong 投影仍用于独立核验扩区结果。” |

## 其他备注

**首轮 9 项逐项对应**

| 首轮项 | 本轮判定 |
|---|---|
| #01 投影与修复 | 元数据类和主要核验路径已修正。构建恢复路径、原生表覆盖见 R2-04、08。源码写入点是 `services/indexing/candidate.py:79–101` 调用 `services/indexing/records.py:50,86`，请将 v2 L57 的 `build_milvus_records` 校正为实际名称。 |
| #02 指纹 | 已落实。默认指纹兼容、Strata 三项行为版本、可变值排除和拒绝隐式覆盖均有明文。见 v2 L46–51、230。 |
| #03 中断与扩区 | 两个断点和原地更新目标已纳入；锁的生命周期、构建中途恢复、向量保真见 R2-03、04、08。 |
| #04 时间与代次 | 单例代次、半开边界、重放已关闭前任均有验收；未关闭的重放、歧义重叠与前任外包见 R2-06。 |
| #05 权威 ACL | 已明确空主体、逻辑行锁、两种提交顺序；实际 PG 触发器及域/密级派生字段见 R2-01、02。 |
| #06 内部过滤 | 已保留公共 QueryFilters，并覆盖两分支正常入口；缺参和冲突参数见 R2-07。 |
| #07 切分与行锚 | 三个精确父段、跨度、真实校验器均已落实。G1 L219 的要求可执行。建议按该句统一 L107：空行切分保证一个 child 覆盖 L1388–1393，结构体 L1388–1422 内的 L1401、1414 是空行。L104–105 使用真实名称 `ElementType.PARAGRAPH`、`retrieval_role`、`chunking_strategy`。见 `domain/ingestion/enums.py:18–23`、`domain/ingestion/chunks.py:409–420`。 |
| #08 清单与绑定 | 双 blob 和 YAML 编号已落实；逻辑到物理的唯一绑定仍需 R2-05。 |
| #09 验收环境 | 两仓 HEAD、完整计数、隔离数据和静态检查路径已落实；混库与原地写入观测见 R2-08。 |

**完成项与依据。** 已对照首轮报告、v2、P1.0 定稿及锁定源码。执行 `git -C vendor/AtlasRAG rev-parse HEAD` 和 `git -C vendor/AtlasRAG status --short --branch`，结果为 `911380c5d349db2e4c52c8393f0a0e6a05fadb8e`、干净的 `strata/m1`。用 `rg -n`、`nl -ba` 核对引用位置，并用 `.venv/bin/python -IB -` 在 SQLite 内存库检验 R2-05 的关系约束反例；它验证键的覆盖范围，未测 PostgreSQL 的并发、触发器或隔离级别。

**改动文件、假设与待验事项。** 本轮仅新增 `.orchestrator/phases/P1.1-ingestion-snapshot/advisor-r2.md`。评审采用“一份冻结快照每个逻辑 KEP 一项”的 M1 输入约定。PG/Milvus 的中断恢复、向量保真和真实双路结果留待实施后的 G3。**需要 Orchestrator 协助**：定稿时确认单 KEP 撤权后的 JWT 续签口径，并使 P1.0 的说明、P1.1 验收和 P1.3 客户端预期一致。本轮没有外部资源需求。
