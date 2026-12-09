# AtlasRAG 勘察 · Strata P1.0

依据 Strata v0.3 §2–5，比对本地 `strata/m1@911380c5d349db2e4c52c8393f0a0e6a05fadb8e`。源码位置相对 `vendor/AtlasRAG/src/atlasrag/`，部署文件与测试路径另标 vendor 根。文末按类名列出调用接口的原签名。本报告中的 KEP 映射、适配接口与 A/B/C 是后续实现推演，P1.0 实测范围为默认测试、构建与导入。

## 1. 候选检索入口与接入点

| 入口 | 输入、注入与实际调用 | 能观察到什么 |
|---|---|---|
| 企业 MCP | `mcp/service.py:179` 构造器注入 config、revalidator、local、cache、两种指纹、ready、clock。`mcp/service.py:201` 接收 PrincipalContext、SearchDomainDocsRequest、publication。装配在 `server/app.py:460`，从 coordinator 取得 UoW、本地 services、Redis，并建立 (document_id, revision_id) → version 的可信表，要求 schema-v2-acl。目录 demo 另见 `mcp/local_runtime.py:243`、`mcp/local_runtime.py:545` 的词法评分/内存召回，不能代表数据库或 BGE 路径。 | resolve scope → epochs → 缓存或 _retrieve → 发布前复核；返回已选父段、每父段一个代表 child 的分数。见 `mcp/service.py:114`、`mcp/service.py:232`、`mcp/service.py:364`。 |
| 应用 retrieval runner | `application/retrieval.py:26` 注入 RetrievalGraphServices；run → run_with_facts → 为该调用建图，ainvoke(UserTurnRequest)，校验 FinalResponse 与 cache_status。UserTurnRequest 的 session_id、query、filters 见 `domain/requests.py:65`。 | run 返回最终答复，run_with_facts 另带缓存状态。 |
| retrieval 图 | `graphs/retrieval/graph.py:20` 注入 SessionQueryCache 与 RagCoreRunner；`graphs/retrieval/graph.py:25` 造图，可注入 execution_facts、cache_facts。命中直接 END，miss 经 rag_core 再 cache_write，只有已知 web_invoked 才写。 | 是上行 runner 调用的会话缓存包装，输出 final_response，无逐子段出口或企业主体参数。 |
| RagCore runner | `application/rag_core.py:22` 用 RagCoreServices 构造普通图和 expose_state 图；run/run_with_facts 校验同一个 UserTurnRequest。注入 query_construction、local_evidence、routing、web_evidence、answer_input、answer、completion、observer，见 `graphs/rag_core/subgraph.py:40`。图在 `graphs/rag_core/subgraph.py:192` 装配查询构造、本地证据、纠正路由（重试/web）、生成与完成判定。 | 返回 RagCoreResult 或该结果加 web_invoked；没有显式企业 ACL 裁决，也已经越过父段选择。 |

**P1.2 接入点**是企业 MCP 的内部组件组合。在适配层复用 `mcp/service.py:371` 到 `mcp/service.py:393` 的顺序，取得 RerankerService 返回的 CandidatePool。不要从私有方法的最终响应反推分数。生产组件的实例化可对照 `runtime/production.py:263`，其中 embedding+Milvus → dense，Milvus → BM25，BGE → reranker，PG UoW → parent_context。适配层负责显式传入当前主体授权且在目标切面内的 published 集及两个分支共同的结构化条件。须保留 before_rerank、before_parent_expansion、缓存命中/写入与最终发布门，以及发布期间的共享锁、令牌有效期和 fence。探针与关系返回的元数据也要参与发布复核，详见 §4、§6。候选召回、交叉编码器本身仍有计算上限，§5 说明未评分尾部的处置。

## 2. 索引、快照身份与 KEP-3329 状态演进

**物理存储。** `providers/index/schema.py:30` 的 collection 为 atlas_chunks。`providers/index/schema.py:130` 禁用动态字段与自动 ID。下表覆盖 v2 的全部字段；v1 缺 domain_id、classification_rank。标量表达式的公开入口另受 §4 的 allowlist 限制。

| 字段 | 类型及用途 |
|---|---|
| chunk_id | VARCHAR 主键，调用方写入稳定 ID |
| document_id、revision_id、file_name | VARCHAR 标识物理文档、发布版本和来源文件 |
| parent_id | nullable VARCHAR，子段指向 PG 父段 |
| chunk_type、source_type | VARCHAR，检索粒度和文件类型 |
| domain_id、classification_rank | v2 的 VARCHAR 和 INT16，用于域和密级预过滤 |
| content、sparse_text | VARCHAR，前者用于候选文本，后者经 analyzer（默认 standard）进入内建 atlas_bm25 |
| dense_vector、sparse_vector | FLOAT_VECTOR（指定 dimension）与 SPARSE_FLOAT_VECTOR（服务端 BM25 生成） |
| structured_metadata | JSON，现行生产写入 section_path、provenance、source_anchor |

索引为 HNSW/COSINE 与 SPARSE_INVERTED_INDEX/BM25（`providers/index/schema.py:223`）。`providers/index/projection.py:71` 定义核验投影，含上述非向量字段，读回 JSON；`services/indexing/records.py:13` 从 canonical 数据产生期望投影，写入映射见 `services/indexing/records.py:86`。能读取 JSON 不等于生产写入模型或过滤器接受任意业务键。父段保存在 PG，只有文本子段与表的检索表示入 Milvus（`services/indexing/representation.py:90`）。PG 的 documents/current/building、elements、chunks、权限状态是发布与回读依据，索引是可核验的派生数据。

**最小入库入口。** 单文件用 `application/document_build.py:168` 的 build(BuildRequest)，参数模型仅有 source、expected_pipeline_fingerprint、可选 expected_revision_id（`graphs/indexing/contracts.py:18`）。构造器需要 BuildResources、连接池、锁与元数据仓库工厂、并发/池容量。持文档 lease，经 prepare → parse → persist_parsed → chunk → persist_chunked → index → verify → publish（`graphs/indexing/document_build.py:24`）。`services/indexing/publication.py:49` 在事务中从 building 提升 current，标记查询缓存需失效。全目录同步另由 `application/index_sync.py:114` 调用图和 planner。完整快照不能用只包含新文件的增量目录驱动全目录删除流程。

**单库映射草案。** 设 P 为 `keps/sig-apps/3329-retriable-and-non-retriable-failures/README.md`，B 为 `03043b6dc8b2baa2d1a0464c769c73c013fbb82e`。v0.3 给定的是 implemented 版本与出处，以下较早的 provisional 状态及边界 t₀/t₁ 是推演用值。逻辑 doc_id=KEP-3329、kep_id=3329。单库、单来源 repo 内以 (P,B,status) 唯一标识**内容状态版本**，可另存多条“哪个冻结提交观察到该版本”的记录。建议让每个键在只读知识目录有确定的实体路径，如 `objects/<该三元组规范编码的摘要>/README.md`，原 P、B 和提交留在 Strata 权威映射。SourceFile 校验实际存在且与根目录、后缀一致（`domain/ingestion/source.py:148`）。vendor 从该物理路径导出 D=doc_…，从 D、原始文件字节 SHA-256、pipeline fingerprint 导出 R=rev_…（`domain/ingestion/source.py:124`、`services/ingestion/identity.py:49`）。Git blob B 与字节 SHA-256 各自记录。每个 (D,R) 生成完整 H3/H4 父段及其自然段 child，物理 chunk ID 绑定身份、策略、溯源与内容（`domain/ingestion/chunks.py:322`），child.parent_id 引用同 (D,R) 父段。外部响应还原原 P，不能发布内部 objects 路径。

| 导入/时间 | 数据与查询结果（草案） |
|---|---|
| 首次 provisional 于 t₀ | 建键 K₀=(P,B,provisional)、物理 D₀ 及其 current R₀、PG 父子段、Milvus 子段向量、授权映射、观察与区间。 |
| 同一冻结快照、同一 pipeline 重放两次 | 第二次复用 K₀、D₀/R₀、父子、向量及同一观察/区间；这些表新增 0 行。以唯一键和文档 lease 收敛并发；原同步 planner 对内容及指纹一致返回 UNCHANGED（`services/sync/planner.py:77`）。裸 build 的 prepare 会拒绝 current==candidate（`services/ingestion/persistence.py:261`），调用前应查已完成状态，失败中间态走恢复/核验。另一提交仍引用 K₀ 时只记新观察，可延长连续区间。 |
| README 未改，kep.yaml 在 t₁ 变为 implemented | 新键 K₁=(P,B,implemented) 创建独立 D₁/R₁、父子及对应版本的子段索引。发布后将 K₀ 区间关在 t₁，K₁ 从 t₁ 起算。若直接沿用 P，状态不参与 vendor 指纹时甚至不会触发 build；即使强制产生 R₁，同一个 D 也只发布一个 current，旧 R₀ 无法通过 `services/local_evidence/scope.py:100` 和 `mcp/revalidation.py:127`。保留两个独立 D 的 current，查询仍正常检查 current。 |
| t<t₀；t₀≤t<t₁；t≥t₁ | 本例依次为空、只见 K₀、只见 K₁（到其 valid_to_ts 为止）。一般区间 [a,b) 在 t<a 或 t≥b 均不命中本版，t=b 可命中后继，空档仍为空。history 也先选切面，再判断展示策略。 |

**权威元数据与发布。** 冻结 manifest.json 应提供/绑定 repo、原 file_path、文档 commit SHA、Git blob SHA、有效区间或可推导边界的快照时序，以及 KEP 子集。目标代码 repo/commit/Unix 秒/version 由可信宿主绑定，须与文档 commit 分开。v0.3 未给 manifest 的最终 JSON schema；上述是 P1.1 需要验证的契约。kep.yaml 提供标题、编号、status、stage、milestone（推导 latest_milestone）、see-also、取代关系（若缺失用空列表或由经验证的反向边派生）；ACL 从服务端授权配置取，不能相信文档自报主体。黑名单由 Strata parser 在生成任何 PG 元素/父子段或索引前剔除，见 §3。出处、状态/里程碑、关系或 ACL 可独立于正文变化：按冻结观察保存元数据，授权始终读现在的 ACL。若同键在不连续时间重现，复用内容/向量、记录分离的有效区间，绝不把中间空档并入一个可见区间。

建议以 PG 已发布快照为唯一可读入口。先暂存元数据并构建、验证对应索引，再在事务内切换观察、区间与可见版本戳。区间变更同步到派生预过滤数据并核验后才放行；失败/重试期间返回旧一致快照或服务错误。对不连续区间，PG 在搜索前先选中该时刻精确的 (D,R)，再和 Milvus 条件求交，保留每个三元组一份向量。§9 列出必须扩展的字段及测试。

## 3. 父子段与 Markdown 行号

`domain/ingestion/chunks.py:409` 的 ChunkRecord 同时绑定 document_id、revision_id、chunk_id、parent_id、粒度、顺序、策略、正文和 section_path。TextParentProvenance 是有序 element spans；TextChildProvenance 另含在父文本中的半开字符偏移（`domain/ingestion/chunks.py:96`、`domain/ingestion/chunks.py:145`）。标准选择器从 child.parent_id 建 EvidenceRef，按 document/revision/type/context 去重并提早停止（`services/local_evidence/selection.py:15`）。ParentContextService.expand 批量回 PG；即使命中父段缓存也检查 current revision、chunk header 与父类型；无缓存时还校验映射后的完整 chunk，再返回 raw_content（`services/local_evidence/parent_context.py:86`、`services/local_evidence/parent_context.py:231`）。这些内容一致性检查须与外层权限检查合用。

标准 MarkdownParser 识别标题并以 heading 构造 anchor（`providers/parsing/markdown.py:175`、`providers/parsing/markdown.py:217`）。`domain/evidence.py:45` 的 SourceAnchor 只有 page_number、heading、sheet_name、cell_range；文本父段回读明确置 anchor=None（`services/local_evidence/parent_context.py:185`、`services/local_evidence/parent_context.py:254`）。字符偏移指向规范化元素/父段，无法反推出 Git blob 中的 1-based 闭区间。草案：先按冻结字节核验 Git blob，按物理行编号，然后解析标题层级，在归一化/拼接前为父子段各记录 (repo,doc_commit_sha,P,B,line_start,line_end,section_path,section_role)。以 (D,R,chunk_id) 联结 PG 侧溯源。验证从 B 的原始行切片重现完整父段，包括 Note 和例外；输出如 *Design Details > JobSpec API*，v0.3 示例 1388–1393（条款 1392–1393），仅为已有设计引用，未独立读取原 blob。包含 Markdown 标记/空行的精确原文以冻结切片为准。

**注入边界。** ParserRouter 允许注入 markdown parser（`providers/parsing/routing.py:14`）。BuildResources 只接 chunking_profile，DocumentBuildServices.build_chunks 固定调用 build_chunks，BuildRequest 无父子段参数（`services/indexing/build.py:89`、`services/indexing/build.py:176`）。底层 persist_chunked 接受 Iterable[ChunkRecord]，但要求 CHUNKING/CHUNKED、已持久化且完全匹配的 DocumentContainer、validate_chunk_set，通过后事务替换（`services/ingestion/persistence.py:404`）。校验覆盖父段、相邻子段、顺序、对齐元素和父文本完整覆盖（`services/ingestion/validation.py:741`、`services/ingestion/validation.py:995`）。建议为构建资源加可选 chunk 回调，默认保留原函数。KEP parser 只生成准入元素，按 Summary/Proposal/Design Details 子树标 normative，Alternatives 标 rejected_alternatives，优先排除 Test Plan、Graduation Criteria、Implementation History、Infrastructure Needed 整棵子树，过滤在 persist_parsed 前完成。为 H3/H4 等完整小节生成父段，为自然段生成 child，保存父段内所有间隔字符；不跨黑名单或重叠记段。继续执行原 validation、index、独立 verify 和 publish。

## 4. ACL、前置过滤与元数据

可信身份从受保护的 HTTP mount 读取唯一 Bearer，验证后绑定 ContextVar 并在请求结束时 reset（`mcp/auth.py:393`）；工具入口在 `mcp/server.py:244` 获取主体。PrincipalContext 包括身份、签发者、授权域、密级、角色、iat/exp；acl_principals 是 principal_id 与角色的去重并集（`domain/mcp.py:138`、`domain/mcp.py:174`）。resolve_effective_scope 对域取交集，对密级取更低者；请求字段只有收窄权限的作用（`domain/mcp.py:325`）。Strata 应由宿主绑定目标代码 commit、ts 和版本；file_paths、symbols、mode 均不授予任何权限。

| 执行点 | 强制条件 |
|---|---|
| PG 预选 | `repositories/postgres/documents.py:147` 先查指定域有 current 的文档（可按物理 IDs 限定）；该 SQL 本身没有裁决主体。`mcp/revalidation.py:90`、`mcp/revalidation.py:127` 在 fresh UoW 检域状态、iat 水位、epoch、域、密级、主体交集、current revision 和可选版本约束；每个准入的 (D,R) 必须有可信 publication version。 |
| Milvus 搜索前 | 传入上述授权对；`services/local_evidence/scope.py:185` 把成对的 document_id AND revision_id 析取，与 domain_id IN、classification_rank 上限、chunk_type IN 及 file_name、source_type、JSON sheet_name 合取。稀疏和稠密共用同一 expression（`services/local_evidence/retrieval.py:251`），命中返回后再检查 pair 和重复 chunk_id（同文件第 81 行）。主体列表没有投影到 Milvus。 |
| 新的组合条件 | QueryFilters、ResolvedRetrievalScope 以及 compiler 只接受上述字段（`domain/requests.py:53`、`domain/requests.py:113`、`services/local_evidence/scope.py:198`）。没有自由表达式或 KEP 字段。草案在内部增加有类型的目标 ts、role 白名单、逻辑 ID 集、状态集，解析逻辑 ID 到授权 D/R，将 valid_from_ts ≤ t AND t < valid_to_ts、role、可选 status/doc 子集与原条件相交，空集合立刻为空。写入和核验投影同步升级，字符串按现行 compiler 编码，禁止拼入请求原始表达式。 |
| 召回之后至发送 | 对每个候选再读 PG → rerank；对每个将展开的父段再读 PG → expand；对发送及写缓存的完整依赖集再查 PG、epoch、slice/version 和令牌有效期。见 `mcp/revalidation.py:190`、`mcp/revalidation.py:199`、`mcp/revalidation.py:246`。Strata 需将新字段纳入复核，不可把返回标题、关联 ID、冲突摘要或 missing_decision 排除在检查外。 |

PG 的 StoredDocument 把 domain_id、0–3 的 classification_rank、默认空的 acl_principals 与 current/building 身份保存在同一行（`repositories/postgres/records.py:188`）。DomainSecurityState 单独保存域的 epoch≥1 和 min_token_iat≥0（`repositories/postgres/records.py:322`）。导入时应在派生投影前设置可信域与密级，新行的空主体列表须保持拒绝直到授权发布。

探针仅用静态路径映射缩小候选，在 PG 中对同一授权切面交集取标题、状态与里程碑。关系先从已准入源读取，目标再过相同检查；包括没有展开的边，只有两端均可读才序列化标签/目标。读取异常 fail closed，普通空结果不区分不存在和无权。

## 5. 混合召回、symbols 与 0.40 的全路径

dense 用 query embedding 搜索；BM25 用查询文本在 sparse_vector 上搜索（`services/local_evidence/retrieval.py:117`、`services/local_evidence/retrieval.py:175`）。默认各 Top-20，`services/local_evidence/fusion.py:61` 对同 chunk_id 合并，分数为各命中分支 1/(60+rank) 之和，平局看最佳分支排名、chunk_id。RerankerService 按原问题与各子段 retrieval_text 送 score，保留原分支分数并写入 scores.rerank_score。BGE 返回单 logit 经 sigmoid 的数值，非未经归一化的 logit（`providers/reranker/base.py:38`、`providers/reranker/bge.py:180`、`services/local_evidence/reranking.py:19`）。

现状：LocalRetrievalRequest 只有 original_query、retrieval_query 和 filters（`domain/requests.py:80`）；两个分支实际共用 retrieval_query，sparse_text 来自正文，标准 analyzer 不提供大小写/标识符边界保证。**symbols 精确匹配草案**：dense 可用 rewritten_query，BM25 保留原问题及原样符号，禁止改写吞掉 onExitCodes、NotIn 等。保留授权子段中精确标识符的词项映射（从原文按完整标识符分词，区分大小写），在相同 ACL/时间/role 范围检出完整词项并优先并入词法候选，再与 BM25 排名去重、RRF 和 rerank；不能单靠拼接查询声称 exact。回归要覆盖大小写、较长标识符包含同一子串、只靠 symbols 才召回、以及无权精确命中。

**边界推演。**

1. 验 JWT/iat/exp，取 epoch；PG 授权 (D,R) 与已发布时间切面相交，双分支前置过滤，fusion 去重。空候选为 INSUFFICIENT_EVIDENCE；服务降级、不可用或授权状态读取失败给 AUTH_OR_SERVICE_ERROR。
2. `mcp/service.py:388` 先 revalidate_before_rerank。适配层取 `services/local_evidence/reranking.py:46` 返回的完整候选池（相当于 `mcp/service.py:391` 后、394 前）。默认只给前 20 个打分，尾部可留在池内且 score=None；只用真正打分的子段，不能把融合分冒充交叉编码器分。
3. 原 MCP 此时先 select（最多 5），再切 request.max_evidence，并看**最高**分；≤0.2 给不足，(0.2,0.5) 给 ambiguous，0.40 返回 EMPTY（`mcp/service.py:394`、`services/local_evidence/profile.py:13`）。P1.2 在这之前对**每个**已评分 child 判 `score >= 0.35`，0.40 和恰好 0.35 保留，低于门槛丢弃。
4. 对保留者按 (D,R,parent_id) 分组取最高分、按分数排序，建立 TEXT_PARENT refs。先做 before_parent_expansion + 切面/role 复核，再用 expand 从 PG 回取完整父段并联结原文锚点。关系/替代回取重复同一授权流程。按父段原子预算组装至多 3 段，首段超限直接不足；后续超限整段跳过，禁止切句补满。
5. active 的 4A 优先于后置 LLM，只有授权现行父段才能送后置复核。缓存命中/写入及响应发布再裁决所有输出依赖。0.40 允许进入父段组装，最终状态仍取决于权限、预算、时效及复核。

## 6. 缓存键、撤权与发布竞争

| 层 | 键及判定 |
|---|---|
| Parent Context | `providers/cache/keys.py:55` 为 atlasrag:parent:revision_id:parent_id。无主体、切面或权限戳；只可在已授权父段回取内用。命中仍查 PG current 与 chunk header（§3）。 |
| 通用 Query Cache | `providers/cache/keys.py:61` 为 atlasrag:query:session_id:runtime_fingerprint:request_hash。没有独立 ACL/epoch/slice 分量；通用最终答复不适合作为 Strata 授权结果。 |
| 企业 Evidence Cache | `mcp/cache.py:31`、`providers/cache/keys.py:74` 为 atlasrag:mcp:evidence: 加六分量：域与密级摘要、principal_id 与主体集合摘要、有序域 epoch 向量摘要、pipeline 指纹、检索语义指纹、请求摘要（query、filters、max_evidence、document_version_constraints）。没有原生 target_commit/ts/version、intent 或 role 开关。Redis 入口 `mcp/cache.py:109`、`providers/cache/redis.py:329`；同 key 的并发 miss 由 `mcp/cache.py:211` 合并。 |
| Strata 草案 | 复用权限分量，加可信快照标识/发布时间版本、commit、ts、target_version、模式/路由决策、symbols/paths/问题、role 开关、阈值/预算/模型与映射版本到语义或请求摘要。缓存正文、探针、关系及状态派生所依赖的 (D,R,版本) 和元数据来源；无证据的响应也绑定 epoch/语料代次。MCP 现有响应/缓存类型受限于企业证据项和 OK/EMPTY（`mcp/cache.py:77`、`domain/mcp.py:499`），应包装相同校验流程，不能直接序列化 Strata 任意结果。 |

撤权由控制面在**同一 PG UoW** 更新涉及该逻辑 KEP 的所有物理版本的 ACL 并 bump 所有受影响域的 epoch 后提交。两项是独立仓库操作（`repositories/postgres/documents.py:169`、`repositories/postgres/domain_security.py:135`）。若撤的是 JWT 携带的域/角色授权，同一事务还要推进 min_token_iat；旧 iat≤水位的凭证被拒，需签发新授权且 iat 严格大于水位的 token。单文档 ACL 更新可只 bump epoch，使仍合法的同一主体凭证继续读其他 KEP。

每次请求先取 PG epoch，撤权提交后旧 key 随即不可达，无需等 TTL。即使读到旧 payload，`mcp/service.py:310` 的 revalidate_before_cache_hit 仍重查 current/域/密级/ACL/版本/来源，失败时放弃缓存或拒绝；publication gate 再查 epoch 和当前 Redis write fence。缓存写门在 PG FOR SHARE 下核验、Redis CAS，single-flight 的跟随者发布前重查；见 `mcp/service.py:324`、`mcp/revalidation.py:155`、`mcp/revalidation.py:227`。生产 transport 传 AsyncExitStack，使锁跨过实际发送（`mcp/server.py:194`）。Strata 必须同样覆盖最终序列化/交付；任何失败都不能回退旧正文。Redis fence 管写入代次，PG 决定主体当前可见的文档和元数据。

## 7. 认证

选型为在后续 `src/strata/auth.py` 包装现有 HS256 验签与 PrincipalContext。McpConfig 默认为禁用和 OIDC_JWT；显式 enabled、HS256_SHARED_SECRET、可信 issuer/audience，并把 STRATA_JWT_SECRET 作为 SecretStr 注入。HmacSha256Verifier 要求 UTF-8 至少 32 字节并恒时比较。JwtPrincipalResolver 检查 Bearer 结构、算法、签名、iss/aud/sub、exp/iat、可选 nbf、最大 TTL；验证配置的域/clearance/roles 声明，默认主体取 sub。`mcp/auth.py:113`、`mcp/auth.py:225`、`mcp/auth.py:243`、`mcp/config.py:86`。OIDC 路径支持注入 SignatureVerifier，本地 HS256 不需要 JWKS。工具入参不接收 user_id；服务端映射签名主体、绑定冻结目标，异常映射到认证/服务错误。请求结束清理上下文。复用 resolver 不等于完整复用 vendor HTTP 出错响应；异常到 Strata 状态码的映射由 Strata 完成。
## 8. M1 运行依赖与资源

下列端口来自 **vendor 根** `deploy/local/compose.yaml:4` 起的服务定义；已发布端口默认绑定 127.0.0.1。Strata M1 这里选用 PG+Milvus 的企业组件、Redis 证据缓存和预置本地模型。P1.0 本身只做离线检查。

| 服务 | M1 用途与必需性 | 默认端口 |
|---|---|---|
| PostgreSQL | 必需。canonical 数据、文档身份、权限/epoch、发布事务、元数据读取。 | 宿主 5432 → 5432 |
| Milvus standalone | 必需。共享 dense/BM25 索引和两路过滤。 | 宿主 19530 → 19530、9091 → 9091 健康检查 |
| etcd | 此 compose 的 Milvus 元数据依赖，随 Milvus 必需。 | 网络内部 2379；无宿主映射 |
| MinIO | 此 compose 的 Milvus 对象存储依赖，随 Milvus 必需。 | 内部 9000 API、9001 console；无宿主映射 |
| Redis | 采用企业 Redis 缓存做 M1/T6 时必需。关闭证据与父段缓存的单次检索可以不读 Redis；内存 store 可用于单测。 | 宿主 6379 → 6379 |
| SearXNG | M1 本地检索不用；通用 RagCore 的可选 web 分支使用。 | 默认宿主 8080 → 8080；与 v0.3 的 Strata 端点同端口，M1 部署省略该服务 |
| LLM 网关 | 阶段 1 先关闭 LLM 路由；确定性查询不依赖远端模型。启用路由或后置 LLM 时需可达兼容网关和对应密钥。 | 由网关配置 |

**配置来源。** vendor 根 `deploy/local/compose.yaml:10`、`deploy/local/compose.yaml:73`、`deploy/local/compose.yaml:121` 的必填插值为 POSTGRES_PASSWORD、MINIO_ROOT_USER、MINIO_ROOT_PASSWORD、SEARXNG_SECRET。原样解析整份 compose 时需满足插值；只包含所需服务的 M1 文件无需 SearXNG secret。host/各端口、POSTGRES_DB、POSTGRES_USER 有默认值。vendor 根 `deploy/local/.env.example:19` 给出 ATLASRAG_POSTGRES_DSN、ATLASRAG_REDIS_URL、ATLASRAG_MILVUS_URI、collection、embedding dimension 和基础设施探测变量。Alembic 从 vendor 根用 `/home/melon/projects/Strata/.venv/bin/python -m alembic -c alembic.ini upgrade head`，进程环境需 ATLASRAG_POSTGRES_DSN。脚本目录由 `alembic.ini:2` 指定，`migrations/env.py:12` 读取 DSN；迁移沿 20260928_0001 → 20261203_0002 → 20261207_0003，分别为主体存储、域 ACL、token 水位。

底座 application 的 RuntimeConfig 另从 ATLASRAG_CONFIG 或 ATLASRAG_CONFIG_JSON 加载（`runtime/config.py:36`）；InfrastructureConfig/ModelConfig 的 required 字段包括 knowledge_directory、PG 坐标/凭据、Redis 与 Milvus 坐标、searxng_url、模型身份/revision/device、deepseek_api_key（`config/models.py:56`、`config/models.py:87`）。全套 runtime 的配置要求不能据此推断最小检索必须发起 web/生成请求。MCP 配置支持 ATLASRAG_MCP_CONFIG、ATLASRAG_MCP_CONFIG_JSON 和显式字段覆盖（`mcp/config.py:210`）；Strata 包装层需供应上节的可信认证设置和 publication versions。按 v0.3，快照 manifest、KEP 子集、STRATA_JWT_SECRET 和宿主绑定的目标信息是 M1 输入，STRATA_RERANK_MIN_SCORE、STRATA_TOKEN_BUDGET、STRATA_INCLUDE_ALTERNATIVES 影响返回语义。可选 LLM 路径再使用 STRATA_ENABLE_LLM_ROUTER、STRATA_LLM_BASE_URL、STRATA_LLM_API_KEY、STRATA_LLM_MODEL、STRATA_LLM_TIMEOUT_SEC。

**资源边界。** `providers/embedding/qwen.py:22` 指定 Qwen3-Embedding-0.6B rev 97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3、1024 维，构造器允许 cpu/cuda。BGE reranker rev 953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e、默认输入上限 8192、显式 CUDA 与 FP16（`providers/reranker/bge.py:19`、`providers/reranker/bge.py:79`、`providers/reranker/bge.py:102`）。原 provider 跑真实 rerank 需要可用 CUDA；P1.0 没有加载模型。compose 给 etcd 的 4294967296 字节是后端配额。各服务峰值 RSS、CPU、GPU 显存、模型实际磁盘占用、吞吐量、P95 延迟均**未测**。

## 9. 对 v0.3 的差距与最小改造

以下文件均为预计触点，Strata 文件以 `src/strata/` 为根；vendor 文件延用报告开头的相对路径。优先用 Strata PG 侧表记录业务事实，扩展 vendor 的位置限于构建注入、派生投影和安全过滤。表中测试为下阶段应验证的行为。

| 规格/能力 | 底座现状及限制处 | 处置与预计文件 | 兼容与验证 |
|---|---|---|---|
| §2.1、§3.2 冻结 KEP、blob 去重、跨时间版本 | 部分；路径+内容 SHA256+pipeline 决定身份，PG 仅认可 current（§2） | 适配包装。ingestion/ingest_snapshot.py + adapters/atlasrag_adapter.py + Strata PG 迁移，落实 (path,blob,status) 唯一、观察/区间、逻辑/物理身份映射 | 同快照重放、仅状态变、区间端点、失败续跑；保持原 derive 系列与 current 约束 |
| §3.2 doc_id/kep_id/repo/doc_commit_sha/file_path/blob_sha、状态/stage/latest_milestone、see_also/supersedes/superseded_by | 缺失 KEP 字段；原 provenance 仅文件/路径/section/anchor（domain/evidence.py:75），版本约束仅企业 document/revision/version（domain/mcp.py:180） | Strata 自行实现 models.py、ingestion/kep_parser.py 与侧表；关系两端映射逻辑 ID，按冻结观察入库 | 字段逐项回溯 manifest/kep.yaml，覆盖同 blob 不同状态、同键不同观察，不改 vendor 版本模型 |
| §2.1、§3.2 section_path/role、parent_id/chunk_type、line_start/end 与完整条件 | 部分；已有 ChunkRecord/父子，默认按 profile 切；文本无 Git 行锚（§3） | Strata parser + vendor 最小扩展 services/indexing/build.py 的可选 chunk 回调，PG 侧表绑定每个父子段的 role/blob/行号 | 新回调默认原切分，保留 validation/verification；黑名单无元素和向量，行切片与 Note 精确比对 |
| §2.1、§3.2 acl_principals、域、密级及撤权 | 已有 PG 权限与域 epoch、Milvus 域/级别+授权 pair，见 §4、§6 | 直接复用 revalidator 和文档/域仓库，adapter 绑定所有物理版本的逻辑 KEP ACL | 不改默认策略、身份格式；两用户、跨版本撤权和在途发布竞争回归 |
| §3.2、§5.2 时间/role/status/doc 预过滤 | 部分；闭集 compiler、v1/v2 schema 和生产投影无上述 KEP 标量（§2、§4） | vendor 最小扩展：Strata 专用版本/collection 的 providers/index/{schema,models,projection,milvus}.py、domain/indexing/models.py、services/indexing/{records,representation,verification}.py；domain/requests.py 和 services/local_evidence/scope.py 用有类型分支。新列 valid_from_ts/valid_to_ts、section_role、kep_status、逻辑 doc_id；PG 依据精确观察区间提供可见物理对 | v1/v2 与原 enterprise mount 的 schema 守卫保持原语义，新模式由 adapter 显式启用；补写/读回/独立核验以及两个分支过滤一致测试，时间空档不放行 |
| §2.1、§5.2 dense+BM25、symbols、逐子段 rerank | 混合与 BGE 已有，精确符号与可直接使用的已授权 score 出口部分具备（§1、§5） | 直接复用 retrieve/fuse/rerank，适配层组织访问；Strata 侧记录原样词项并与 BM25 合并 | 原接口默认 profile、selector 与 0.5 阈值照旧，新增 0.35/0.40/None、标识符边界测试 |
| §2.1、§5.2 缓存与权限失效 | 部分；原 MCP 键含权限戳，缺 Strata 语义且仅验企业 evidence_items（§6） | adapter 包装 PG 权限门、Redis fence/CAS；为 Strata 定义独立 payload、键空间及全依赖复核 | 双用户/跨切面不能串用；撤权后 hit、miss、single-flight、元数据与关系均复核 |
| §4 可信 JWT、双只读工具、目标快照、结构化契约及 metrics | 部分；已有 JWT、单一 search_domain_docs，主要响应为企业 evidence/reason（mcp/server.py:186、domain/mcp.py:499） | auth.py 包装 resolver，config.py/models.py/mcp_server.py 自行实现 FastMCP 两工具与 readOnlyHint，绑定可信头/宿主；输出 target_commit、evidences、recall_reason、冲突/缺失说明、router/verifier tokens 和时延 | 拒绝工具参数伪造身份/切面，凭据异常或故障走 AUTH_OR_SERVICE_ERROR，老工具契约原样回归 |
| §4.1 探针及无权标题剔除 | 缺；PG list_published_in_domains 只筛域与 current（repositories/postgres/documents.py:147），无 probe_map | 自行实现 data/probe_map.yaml、pipeline/probe.py；经 adapter 只查授权切面的 PG 元数据，返回 matched_paths/title/stage/latest_milestone | T1 零向量、零 LLM，乙的整份响应无 3939 |
| §4.2、§5.2.1 auto/active/history、重写与回退 | 缺 Strata 路由；vendor 是 corrective RagCore（graphs/rag_core/subgraph.py:73） | 自行实现 pipeline/router.py；显式模式/开关关闭短路；auto 仅发送 question/symbols/file_paths，校验 intent/rewritten_queries/expand_1hop，超时或无效回退 | 固定输入、超时、坏 JSON、无权元数据不会进入模型 |
| §5.2.2 授权父段、关联/取代 | 部分；父段读取已有，原 selection 仅按检索身份，无关系解析（services/local_evidence/selection.py:15） | adapter + pipeline/budget.py；allowlist 上做 see_also 一跳，active 强制解析 superseded_by 至切面内现行项，路径记已访防环；隐藏目标及派生提示 | T2、T3；验证源和目标均可读，无法确认现行替代时不把被取代原文当现行 |
| §4.3、§5.2.3 预算、完整父段、OK/不足 | 部分；expand 可取整段，max_evidence 控数量，不计 Strata token（§3、§5） | pipeline/budget.py 原子计数，返回 1–3 段；空/低分/首段超限或无关 → INSUFFICIENT_EVIDENCE 和安全 missing_decision | 后段超限整段跳过，首段超限空正文；T5 |
| §4.3、§5.2.4 4A、相关性否决、现行冲突 | 缺；企业服务以本地充分性收尾（mcp/service.py:395）。history/target_version 与冲突证据对未建模 | pipeline/verifier.py：active 对授权的 implemented 且里程碑≤目标版本集合硬判；只有草案/失效 → EXPIRED_OR_DRAFT_ONLY 且 evidences=[]；history 附状态、范围与原文。后置复核仅接收授权现行父段，校验 answers_question/conflict_detected/conflict_summary/kept_parent_ids；无关 → 不足，冲突 → CONFLICT_DETECTED 与两份授权短摘录 | T4、T5；里程碑按版本分量比较；4A 优先；模型不得恢复被排除 ID、以分数裁决冲突或影响授权。观测五类状态与评测降级依 v0.3 §4.3 |

版本扩展需显式继承 ACL 语义。写入、读回字段选择及三处核验/修复当前均按 v2 名称比较（`providers/index/milvus.py:395`、`providers/index/milvus.py:423`、`services/indexing/verification.py:69`、`services/sync/verification.py:127`、`services/sync/current_repair.py:197`）。新模式需在这些点选择同一套带 ACL 的字段，且从 PG 权威元数据独立重建期望投影。版本加入 pipeline 指纹（`config/fingerprint.py:8`），原企业端点继续只接其支持的 schema。vendor 根回归锚点包括 `tests/stage13/test_m3_revalidation_and_service.py:286` 的冻结阈值和 `tests/stage13/test_m4_evidence_cache_and_revocation.py:164` 的命中复核。

## 10. P1.1 / P1.2 适配接口草案及验收推演

下表均为 **Strata 草案**，类型名表示待定义的契约。ReadContext 只能由服务端构造，携带已验证 PrincipalContext、可信代码 commit/ts/version、解析后的冻结观察、本次域 epoch 及已确定的读取策略（intent、允许角色）；涉及数据的操作都用同一上下文。WriterContext 表示受信离线导入任务，写权限与文档授权配置来自宿主，不暴露写 MCP 工具。

| 操作 | atlasrag_adapter.py 草案签名 | 输入约束、授权检查与预期观察 |
|---|---|---|
| P1.1 快照入库 | `async def ingest_snapshot(ctx: WriterContext, snapshot: FrozenSnapshot, sections: Sequence[KepSection]) -> IngestResult` | 校验 manifest/目标时序、blob、准入 KEP 子集和配置 ACL；sections 含父子、role、行号、关联。去重、验证向量后才发布，返回复用/新建计数。读取原始文件仅在受信导入端进行。 |
| P1.1 元数据探针 | `async def probe_metadata(ctx: ReadContext, kep_ids: Sequence[str]) -> tuple[ProbeItem, ...]` | 候选来自路径映射；PG 同时约束域、密级、ACL、current 与切面/里程碑状态，在返回前复核。只投影可见标题、stage/里程碑、状态，不加载正文。 |
| P1.2 混合检索 | `async def search_children(ctx: ReadContext, question: str, queries: Sequence[str], symbols: Sequence[str], roles: Sequence[str]) -> tuple[ScoredChild, ...]` | 两分支共用授权 pairs、ts、roles；区分切面准入与后续 active 闸门，保留已授权草案命中信号。RRF 后先复核再逐子段评分；输出带 D/R/parent/child 和真实分数，供编排使用，不对外发送原始候选。 |
| P1.2 父段回取 | `async def fetch_parents(ctx: ReadContext, refs: Sequence[ParentRef]) -> tuple[ParentEvidence, ...]` | refs 必须是当前 scope 下的物理身份；同主体同切面，复核后读取 PG 完整父段及冻结锚点，检验 parent type/identity，发布前仍复核；父缓存 hit 同样适用。 |
| P1.2 关联/替代回取 | `async def fetch_related(ctx: ReadContext, source: ParentRef, relation: Literal["see_also", "superseded_by"]) -> tuple[ParentEvidence, ...]` | 仅从已授权、在切面内的源解析冻结边。对目标按同一主体、切面、role/状态约束重做元数据/父段授权；调用方对 see_also 展开一跳，对 active 的替代追至现行或终止。源与所有输出目标一起进入发布/缓存检查，无授权目标不返回 ID。 |

**A · T1/T3。** 同一代码切面和 Job controller 路径同时映射 3329、3939。甲在 PG 授权两者，探针有两项；从 3329 沿 see_also 可回取 3939 完整授权小节。乙只授权 3329，探针只有 3329。即便内部边或查询符号提示另一篇，乙的正文选择、关系/取代数组、标题、摘要、探针、引用与缓存序列化都不输出 3939，不提示“另有一篇”。检查该用户响应全串及模型输入，关系的源授权不替代目标授权。无法安全交付含受限关联标识的段落时整段排除，避免改写原文。

**B · T4。** 选定 t，确认草案在 [from,to) 且甲可读，域、版本、ACL 和阈值皆通过。只命中这份草案时，active 在发给后置模型之前得 EXPIRED_OR_DRAFT_ONLY，evidences=[]。同一甲、同一 t、同一问题改 history，返回完整授权原文及 draft 状态、范围、blob/行号。只有无权/切面外材料时给通用不足，不能用专门的草案状态泄露其存在。检查模式分键、active 不给正文、不调用可推翻 4A 的模型。

**C · T6。** 甲第一次获得 3329+3939、写入后再查命中缓存。控制端在同一事务从 3939 的物理文档 ACL 移除甲的有效授权并递增域 epoch。甲的下次调用先从 PG 读取新 epoch，旧 key 不命中；即便正在同 key 上等待，发送前共享锁内重验 epoch、ACL 和版本（§6）。从当下的授权集重算，单文档撤权且凭证仍有效时只见 3329。单独检验授权域/角色随凭证撤销且推进 min_token_iat 的情况：旧 token 得认证/授权错误，新 token 才恢复其余允许结果。检查无旧标题、父段、边、冲突摘要或陈旧命中；PG 无法裁决时 fail closed。

## 附录 · 已有接口原签名

以下按锁定源码摘录声明头；方法按所属类标记。数据模型列出源码类声明，字段及调用语义见对应正文。

<details><summary>应用、图与企业服务</summary>

```python
# mcp/service.py:179  McpSearchDomainDocsService.__init__
    def __init__(
        self,
        *,
        config: McpConfig,
        revalidator: CanonicalAclRevalidator,
        local: LocalSearchComponents,
        cache: McpEvidenceCacheStore | None,
        pipeline_fp: str,
        retrieval_semantics_fp: str,
        ready: Callable[[], bool] = lambda: True,
        clock: Callable[[], float] = time,
    ) -> None:

# mcp/service.py:201  McpSearchDomainDocsService.search_domain_docs
    async def search_domain_docs(
        self,
        *,
        principal: PrincipalContext,
        request: SearchDomainDocsRequest,
        publication: AsyncExitStack | None = None,
    ) -> SearchDomainDocsResponse:

# application/retrieval.py:27  RetrievalRunner.__init__
    def __init__(self, services: RetrievalGraphServices) -> None:

# application/retrieval.py:53  RetrievalRunner.run
    async def run(self, request: UserTurnRequest) -> FinalResponse:

# application/retrieval.py:30  RetrievalRunner.run_with_facts
    async def run_with_facts(self, request: UserTurnRequest) -> RetrievalExecution:

# graphs/retrieval/graph.py:20  RetrievalGraphServices
class RetrievalGraphServices:
    cache: SessionQueryCache
    rag_core: RagCoreRunner

# graphs/retrieval/graph.py:25  build_retrieval_graph
def build_retrieval_graph(
    services: RetrievalGraphServices,
    *,
    execution_facts: dict[str, bool] | None = None,
    cache_facts: dict[str, str] | None = None,
) -> CompiledStateGraph[
    RetrievalGraphState, None, RetrievalGraphInput, RetrievalGraphOutput
]:

# application/rag_core.py:23  RagCoreRunner.__init__
    def __init__(self, services: RagCoreServices) -> None:

# application/rag_core.py:27  RagCoreRunner.run
    async def run(self, request: UserTurnRequest) -> RagCoreResult:

# application/rag_core.py:36  RagCoreRunner.run_with_facts
    async def run_with_facts(self, request: UserTurnRequest) -> RagCoreExecution:

# graphs/rag_core/subgraph.py:40  RagCoreServices
class RagCoreServices:
    query_construction: QueryConstructionService
    local_evidence: LocalEvidenceRunner
    routing: CorrectiveRoutingService
    web_evidence: WebEvidenceRunner
    answer_input: AnswerInputBuilder
    answer: AnswerRunner
    completion: CompletionAssessor
    observer: ProductionObserver = NULL_OBSERVER

# graphs/rag_core/subgraph.py:51  build_rag_core_subgraph
def build_rag_core_subgraph(
    services: RagCoreServices, *, expose_state: bool = False
) -> CompiledStateGraph[RagCoreState, None, RagCoreInput, RagCoreOutput | RagCoreState]:

```

</details>

<details><summary>构建、发布、物理身份与索引</summary>

```python
# application/document_build.py:139  DocumentBuildRunner.__init__
    def __init__(
        self,
        *,
        resources: BuildResources,
        pool: LeasePool[_Session],
        lock_manager_factory: Callable[[LeasePool[_Session]], BuildLockManager],
        metadata_repository_factory: Callable[[_Session], LeaseMetadata],
        max_concurrent_builds: int,
        pool_capacity: int,
        contention_poll_seconds: float = 0.05,
    ) -> None:

# application/document_build.py:168  DocumentBuildRunner.build
    async def build(self, request: BuildRequest) -> BuildResult:

# graphs/indexing/contracts.py:18  BuildRequest
class BuildRequest(FrozenModel):
    source: SourceFile
    expected_pipeline_fingerprint: StrictStr
    expected_revision_id: StrictStr | None = None

# services/indexing/build.py:89  BuildResources
class BuildResources:
    config: RuntimeConfig
    uow_factory: Callable[[], BuildUnitOfWork]
    parsers: ParserRouter
    embedding: EmbeddingProvider
    index: CandidateIndex
    clock: Clock
    chunking_profile: ChunkingProfile = field(default_factory=ChunkingProfile)
    index_batch_size: int = 1
    verification_batch_size: int = 1000

# services/indexing/build.py:176  DocumentBuildServices.build_chunks
    async def build_chunks(
        self, document: DocumentContainer
    ) -> tuple[ChunkRecord, ...]:

# providers/parsing/routing.py:27  ParserRouter.parser_for
    def parser_for(self, source: SourceFile) -> DocumentParser:

# services/ingestion/persistence.py:404  persist_chunked
async def persist_chunked(
    uow_factory: UnitOfWorkFactory[CandidateUnitOfWork],
    context: CandidateBuildContext,
    document: DocumentContainer,
    chunks: Iterable[ChunkRecord],
    *,
    chunker_behavior_version: str,
    profile_fingerprint: str,
    clock: Clock,
) -> StoredDocument:

# services/ingestion/validation.py:741  validate_chunk_set
def validate_chunk_set(
    document: DocumentContainer,
    chunks: Sequence[ChunkRecord],
) -> ValidationResult:

# services/indexing/publication.py:22  publish_revision
async def publish_revision(
    uow_factory: PublicationUnitOfWorkFactory,
    context: CandidateBuildContext,
    *,
    verification: CandidateVerificationAttempt,
    clock: Clock,
) -> PublishResult:

# application/index_sync.py:114  IndexSyncApplication.run
    async def run(self, request: SyncRequest) -> SyncResult:

# domain/ingestion/source.py:124  derive_document_id
def derive_document_id(relative_source_path: str) -> str:

# domain/ingestion/source.py:130  derive_revision_id
def derive_revision_id(
    document_id: str,
    content_hash: str,
    pipeline_fingerprint: str,
) -> str:

# services/ingestion/identity.py:49  content_hash
def content_hash(
    source: SourceFile,
    *,
    chunk_size: int = _DEFAULT_HASH_CHUNK_SIZE,
) -> str:

# domain/ingestion/chunks.py:322  derive_chunk_id
def derive_chunk_id(
    *,
    document_id: str,
    revision_id: str,
    chunk_type: ChunkType,
    chunking_strategy: ChunkingStrategy,
    provenance: ChunkProvenance,
    content_hash: str,
) -> str:

# domain/ingestion/chunks.py:409  ChunkRecord
class ChunkRecord(FrozenModel):
    chunk_id: StrictStr
    document_id: StrictStr
    revision_id: StrictStr
    chunk_type: _ChunkType
    retrieval_role: _RetrievalRole
    chunking_strategy: _ChunkingStrategy
    raw_content: StrictStr
    content_hash: StrictStr
    parent_id: StrictStr | None = None
    order: Annotated[StrictInt, Field(ge=0)]
    section_path: _SectionPath = ()
    provenance: ChunkProvenance
    table_slice: TableSlice | None = None

# providers/index/schema.py:130  build_collection_schema
def build_collection_schema(
    embedding_dimension: int,
    *,
    analyzer: str = "standard",
    schema_version: str = MILVUS_SCHEMA_VERSION_V2_ACL,
) -> CollectionSchema:

# providers/index/schema.py:223  build_index_params
def build_index_params() -> IndexParams:

# providers/index/projection.py:71  MilvusRevisionProjection
class MilvusRevisionProjection(FrozenModel):
    chunk_id: StrictStr
    document_id: StrictStr
    revision_id: StrictStr
    parent_id: StrictStr | None
    chunk_type: StrictStr
    source_type: StrictStr
    file_name: StrictStr
    content: StrictStr
    sparse_text: StrictStr
    structured_metadata: Annotated[
        Mapping[str, object],
        PlainValidator(_metadata),
        PlainSerializer(_thaw_json),
    ]
    domain_id: StrictStr = DEFAULT_RESTRICTED_DOMAIN
    classification_rank: Annotated[StrictInt, Field(ge=0, le=3)] = (
        DEFAULT_CLASSIFICATION_RANK
    )

# services/indexing/records.py:13  build_expected_projection
def build_expected_projection(
    document: DocumentContainer,
    chunk: ChunkRecord,
    representation: RetrievalRepresentation,
    *,
    domain_id: str = DEFAULT_RESTRICTED_DOMAIN,
    classification_rank: int = DEFAULT_CLASSIFICATION_RANK,
    include_acl: bool = True,
) -> MilvusRevisionProjection:

# services/indexing/records.py:86  map_retrieval_record_to_milvus
def map_retrieval_record_to_milvus(record: RetrievalRecord) -> MilvusChunkRecord:

# domain/evidence.py:45  SourceAnchor
class SourceAnchor(FrozenModel):
    page_number: Annotated[StrictInt, Field(ge=1)] | None = None
    heading: StrictStr | None = None
    sheet_name: StrictStr | None = None
    cell_range: StrictStr | None = None

# domain/evidence.py:118  EvidenceRef
class EvidenceRef(FrozenModel):
    evidence_type: _EvidenceTypeInput
    context_id: StrictStr
    document_id: StrictStr
    revision_id: StrictStr

# domain/evidence.py:138  LocalEvidence
class LocalEvidence(FrozenModel):
    evidence_type: _EvidenceTypeInput
    context_id: StrictStr
    document_id: StrictStr
    revision_id: StrictStr
    content: StrictStr
    provenance: LocalProvenance

```

</details>

<details><summary>主体、前置检索、交叉编码与父段</summary>

```python
# domain/mcp.py:138  PrincipalContext
class PrincipalContext(FrozenModel):
    principal_id: StrictStr
    issuer: StrictStr
    subject: StrictStr
    authorized_domains: Annotated[
        tuple[StrictStr, ...],
        BeforeValidator(validate_ordered_collection_input),
    ]
    classification_ceiling: _ClassificationLevelInput
    principal_roles: Annotated[
        tuple[StrictStr, ...],
        BeforeValidator(validate_ordered_collection_input),
    ] = ()
    token_id: StrictStr | None = None
    issued_at_epoch_seconds: Annotated[StrictInt, Field(gt=0)]
    expires_at_epoch_seconds: Annotated[StrictInt, Field(gt=0)]
    auth_method: StrictStr

# domain/mcp.py:252  EffectiveAuthorizationScope
class EffectiveAuthorizationScope(FrozenModel):
    principal_id: StrictStr
    effective_domains: Annotated[
        tuple[StrictStr, ...],
        BeforeValidator(validate_ordered_collection_input),
    ]
    classification_ceiling: _ClassificationLevelInput
    acl_principals: Annotated[
        tuple[StrictStr, ...],
        BeforeValidator(validate_ordered_collection_input),
    ]
    scope_hash: StrictStr

# domain/mcp.py:325  resolve_effective_scope
def resolve_effective_scope(
    principal: PrincipalContext,
    request: SearchDomainDocsRequest,
    *,
    reject_unauthorized_domains: bool = True,
) -> EffectiveAuthorizationScope:

# domain/requests.py:80  LocalRetrievalRequest
class LocalRetrievalRequest(FrozenModel):
    original_query: StrictStr
    retrieval_query: StrictStr
    filters: QueryFilters | None = None

# domain/requests.py:53  QueryFilters
class QueryFilters(FrozenModel):
    file_name: StrictStr | None = None
    source_type: _SourceTypeInput | None = None
    sheet_name: StrictStr | None = None

# services/local_evidence/scope.py:62  PublishedRevisionSet
class PublishedRevisionSet(FrozenModel):
    revisions: tuple[PublishedRevision, ...] = ()

# services/local_evidence/scope.py:143  RetrievalScopeBuilder.build
    def build(
        self,
        request: LocalRetrievalRequest,
        *,
        authorized_domains: tuple[str, ...] | None = None,
        classification_ceiling: ClassificationLevel | None = None,
    ) -> ResolvedRetrievalScope:

# services/local_evidence/scope.py:185  RetrievalFilterCompiler.compile
    def compile(
        self,
        scope: ResolvedRetrievalScope,
        published: PublishedRevisionSet,
    ) -> CompiledRetrievalFilter:

# services/local_evidence/retrieval.py:207  HybridRetrievalService.__init__
    def __init__(
        self,
        *,
        scope_builder: RetrievalScopeBuilder,
        snapshot: PublishedSnapshot,
        compiler: RetrievalFilterCompiler,
        dense: DenseRetriever,
        bm25: BM25Retriever,
    ) -> None:

# services/local_evidence/retrieval.py:222  HybridRetrievalService.retrieve
    async def retrieve(
        self,
        request: LocalRetrievalRequest,
        *,
        authorized_domains: tuple[str, ...] | None = None,
        classification_ceiling: ClassificationLevel | None = None,
        published: PublishedRevisionSet | None = None,
    ) -> HybridRetrieval:

# services/local_evidence/retrieval.py:117  DenseRetriever.retrieve
    async def retrieve(
        self,
        query: str,
        *,
        filter_expression: str,
        published: PublishedRevisionSet,
    ) -> RetrievalBranchResult:

# services/local_evidence/retrieval.py:175  BM25Retriever.retrieve
    async def retrieve(
        self,
        query: str,
        *,
        filter_expression: str,
        published: PublishedRevisionSet,
    ) -> RetrievalBranchResult:

# services/local_evidence/fusion.py:61  fuse
def fuse(
    dense: RetrievalBranchResult,
    bm25: RetrievalBranchResult,
    *,
    profile: LocalEvidenceProfile,
) -> CandidatePool:

# providers/reranker/base.py:38  RerankerProvider.score
    async def score(self, query: str, passages: Sequence[str]) -> tuple[float, ...]:

# providers/reranker/bge.py:161  BgeRerankerProvider.score
    async def score(self, query: str, passages: Sequence[str]) -> tuple[float, ...]:

# services/local_evidence/reranking.py:46  RerankerService.rerank
    async def rerank(
        self,
        pool: CandidatePool,
        *,
        original_query: str,
    ) -> CandidatePool:

# domain/retrieval.py:59  CandidateScores
class CandidateScores(FrozenModel):
    dense_score: StrictReal | None = None
    bm25_score: StrictReal | None = None
    fusion_score: StrictReal | None = None
    rerank_score: StrictReal | None = None

# domain/retrieval.py:68  RetrievalCandidate
class RetrievalCandidate(FrozenModel):
    chunk_id: StrictStr
    document_id: StrictStr
    revision_id: StrictStr
    chunk_type: _RetrievalChunkTypeInput
    parent_id: StrictStr | None = None
    retrieval_text: StrictStr
    scores: CandidateScores

# domain/retrieval.py:119  CandidatePool
class CandidatePool(FrozenModel):
    candidates: Annotated[
        tuple[RetrievalCandidate, ...],
        BeforeValidator(validate_ordered_collection_input),
    ]
    retrieval_mode: _RetrievalModeInput
    ordering: _CandidateOrderingInput
    degraded: StrictBool

# services/local_evidence/selection.py:15  UniqueEvidenceSelector.select
    def select(self, pool: CandidatePool) -> tuple[EvidenceRef, ...]:

# services/local_evidence/parent_context.py:86  ParentContextService.expand
    async def expand(self, refs: tuple[EvidenceRef, ...]) -> tuple[LocalEvidence, ...]:

```

</details>

<details><summary>裁决、缓存、撤权与认证</summary>

```python
# mcp/revalidation.py:105  CanonicalAclRevalidator
class CanonicalAclRevalidator:
    uow_factory: Callable[[], AbstractAsyncContextManager[AclReadUnit]]
    versions: Mapping[tuple[str, str], str]
    constraints: DocumentVersionConstraints | None = None
    issued_at: int | None = None

# mcp/revalidation.py:113  CanonicalAclRevalidator.for_request
    def for_request(
        self, constraints: DocumentVersionConstraints | None, *, issued_at: int
    ) -> CanonicalAclRevalidator:

# mcp/revalidation.py:118  CanonicalAclRevalidator.get_epochs
    async def get_epochs(self, domains: tuple[str, ...]) -> dict[str, int]:

# mcp/revalidation.py:184  CanonicalAclRevalidator.authorized_revisions
    async def authorized_revisions(
        self, scope: EffectiveAuthorizationScope, expected_epochs: Mapping[str, int]
    ) -> PublishedRevisionSet:

# mcp/revalidation.py:190  CanonicalAclRevalidator.revalidate_before_rerank
    async def revalidate_before_rerank(
        self,
        scope: EffectiveAuthorizationScope,
        candidates: Sequence[RetrievalCandidate],
        expected_epochs: Mapping[str, int],
    ) -> None:

# mcp/revalidation.py:199  CanonicalAclRevalidator.revalidate_before_parent_expansion
    async def revalidate_before_parent_expansion(
        self,
        scope: EffectiveAuthorizationScope,
        selected_candidates: Sequence[EvidenceRef],
        expected_epochs: Mapping[str, int],
    ) -> dict[str, AuthorizedDocument]:

# mcp/revalidation.py:214  CanonicalAclRevalidator.revalidate_before_cache_hit
    async def revalidate_before_cache_hit(
        self,
        scope: EffectiveAuthorizationScope,
        cached_response: SearchDomainDocsResponse,
        expected_epochs: Mapping[str, int],
    ) -> bool:

# mcp/revalidation.py:228  CanonicalAclRevalidator.revalidate_before_cache_write
    async def revalidate_before_cache_write(
        self,
        scope: EffectiveAuthorizationScope,
        response: SearchDomainDocsResponse,
        expected_epochs: Mapping[str, int],
        write_fence: str,
        *,
        cache: McpEvidenceCacheStore,
    ) -> AsyncIterator[None]:

# mcp/revalidation.py:246  CanonicalAclRevalidator.revalidate_before_publication
    async def revalidate_before_publication(
        self,
        scope: EffectiveAuthorizationScope,
        items: Sequence[McpEvidenceItem],
        expected_epochs: Mapping[str, int],
        *,
        cache: McpEvidenceCacheStore | None = None,
        write_fence: str | None = None,
        publication: AsyncExitStack | None = None,
    ) -> None:

# repositories/postgres/documents.py:147  DocumentRepository.list_published_in_domains
    async def list_published_in_domains(
        self, domains: Sequence[str], document_ids: Sequence[str] | None
    ) -> tuple[StoredDocument, ...]:

# repositories/postgres/documents.py:169  DocumentRepository.update_security_metadata
    async def update_security_metadata(
        self,
        document_id: str,
        *,
        domain_id: str,
        classification_rank: int,
        acl_principals: Sequence[str],
        updated_at: datetime,
    ) -> StoredDocument:

# repositories/postgres/domain_security.py:59  DomainSecurityRepository.get_states
    async def get_states(
        self, domain_ids: Sequence[str], *, for_share: bool = False
    ) -> tuple[DomainSecurityState, ...]:

# repositories/postgres/domain_security.py:135  DomainSecurityRepository.bump_epochs
    async def bump_epochs(
        self, domain_ids: Sequence[str], *, min_token_iat: int | None = None
    ) -> dict[str, int]:

# providers/cache/keys.py:55  parent_cache_key
def parent_cache_key(revision_id: str, parent_id: str) -> str:

# providers/cache/keys.py:61  query_cache_key
def query_cache_key(
    session_id: str,
    runtime_fingerprint: str,
    request_hash: str,
) -> str:

# providers/cache/keys.py:74  mcp_evidence_cache_key
def mcp_evidence_cache_key(
    auth_scope_digest: str,
    principal_acl_digest: str,
    domain_epochs_digest: str,
    pipeline_fp: str,
    retrieval_semantics_fp: str,
    canonical_req_hash: str,
) -> str:

# mcp/cache.py:31  evidence_key
def evidence_key(
    scope: EffectiveAuthorizationScope,
    epochs: Mapping[str, int],
    pipeline_fp: str,
    retrieval_semantics_fp: str,
    request: SearchDomainDocsRequest,
) -> str:

# mcp/cache.py:109  RedisMcpEvidenceCache.get_write_fence
    async def get_write_fence(self) -> str | None:

# mcp/cache.py:112  RedisMcpEvidenceCache.get
    async def get(self, key: str, write_fence: str) -> SearchDomainDocsResponse | None:

# mcp/cache.py:138  RedisMcpEvidenceCache.put
    async def put(
        self,
        key: str,
        response: SearchDomainDocsResponse,
        write_fence: str,
        ttl_seconds: int,
    ) -> bool:

# mcp/cache.py:219  ScopedMcpSingleFlight.run
    async def run(
        self,
        key: str,
        compute: Callable[[], Awaitable[SearchDomainDocsResponse]],
        *,
        write_fence: str | None = None,
    ) -> SearchDomainDocsResponse:

# mcp/auth.py:225  JwtPrincipalResolver.__init__
    def __init__(
        self,
        config: McpConfig,
        *,
        signature_verifier: SignatureVerifier | None = None,
    ) -> None:

# mcp/auth.py:243  JwtPrincipalResolver.resolve
    async def resolve(
        self,
        authorization_header: str | None,
        *,
        now_epoch: int | None = None,
    ) -> PrincipalContext:

# mcp/auth.py:116  HmacSha256Verifier.__init__
    def __init__(self, secret: SecretStr) -> None:

# mcp/auth.py:379  McpAuthMiddleware.__init__
    def __init__(
        self,
        app: ASGIApp,
        *,
        resolver: PrincipalResolver,
        mount_path: str = "/mcp",
    ) -> None:

# mcp/auth.py:61  get_current_principal
def get_current_principal() -> PrincipalContext:

```

</details>
