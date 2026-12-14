# Strata P1.2 实施设计稿（v2）：确定性检索管线与 T1–T5

- **阶段**：Stage 1 / 子阶段 P1.2（确定性检索管线、鉴权上下文、探针、原子预算、4A 硬闸门与 T1–T5 验收）
- **修订说明（v1 → v2，完整吸收 `advisor-r1.md` 全部意见）**：
  1. **Q1 定案（方案 B）**：基于源观察原始关系边与当前授权切面求差，在送 BGE 前剔除含受限引用的子段、在预算/复核/交付前整段剔除含受限引用的完整父段（`active`/`auto`/`history` 统一生效，绝不改写原文）。
  2. **Q2 定案**：在剥离不可见边之前，以源观察原始 `superseded_by` 非空判定“已被取代”，使被取代原件（即便 `kep_status == "implemented"`）退出探针、直接命中与一跳目标的现行集合；`superseded_by` 链持续沿授权且切面内节点追查至合格终点，环/超深/断链终止该分支，绝不回退原件。
  3. **Q3 定案**：直接命中、`see_also` 1-hop 与 `superseded_by` 统一复用原问题 BGE 打分、`>= 0.35` 阈值与 `(-score, doc_id, parent_id)` 排序；`fetch_parents` 与 `fetch_related` 统一返回带分 `RankedParentEvidence`；同父段多路命中去重仅占 1 个预算位，优先标签仅反映来源不加权。
  4. **Q4 定案**：保留全局 `corpus_generation` 校验以防新观察改变空结果语义，代次变化直接 fail-closed 返回 `AUTH_OR_SERVICE_ERROR`；`query.file_paths` 复用 probe 的规范相对 POSIX 路径校验，仅作可选路由上下文，不在检索层按 `probe_map` 硬过滤。
  5. **P0 授权事务与持锁交付**：重构 `authorized_at` 拆出复用连接查询；所有安全门按固定锁序（`domain_security_state FOR SHARE` → `strata_corpus_state FOR SHARE`）拿锁后再读时钟校验 `now < exp`、`iat > min_token_iat`、`epochs`、`corpus_generation` 与依赖三元组；外置 `llm_verifier` 调用前增加专门复核门；最终发布门通过 `publication: AsyncExitStack` 跨响应发送持锁（供 P1.3 传输层复用）。
  6. **P0 负结果与内部依赖交接**：服务内部产出含去重 `ObservationDependency` 与安全戳的 `ExecutionReceipt`，覆盖返回项、探针项、导致 `EXPIRED_OR_DRAFT_ONLY` / 首段超限 / 复核否决的命中及关系遍历源与中间节点，供最终发布门及 P1.3 缓存复用。
  7. **P1 多查询融合、精确符号、冲突与错误边界**：去重重写后多路 dense RRF 合并为一路 `DENSE`；词法分支每个授权范围仅查一次 BM25 + 一次 PG 精确字面标识符匹配（不伪造 `bm25_score`），先判故障再判空池，再调一次 `fuse()`；`CONFLICT_DETECTED` 严格绑定 2 个不同已选现行父段且带原文摘录与冲突点；已启用 `llm_verifier` 故障、裸 PG 异常及未初始化模型全部 fail-closed 为 `AUTH_OR_SERVICE_ERROR`（所有内容/摘要/缺失字段均为空）。
  8. **简化**：按 `(source_observation_id, relation)` 去重展开；移除读侧闲置 `STRATA_KEP_SUBSET` 配置（仅保留 P1.1 入库选择器语义）；M1 默认 `jwt_clock_skew_sec = 0`（拒绝未来 `iat`）。

---

## 1. 目标与边界

P1.2 在 **不修改 `vendor/AtlasRAG`** 的前提下，交付 Strata 只读服务端编排层与适配层读路径，并在宿主机真实 Postgres 17.8 + Milvus 2.6.20 + Qwen3-Embedding-0.6B + BAAI/bge-reranker-v2-m3（CUDA FP16）上端到端通过 **T1–T5** 与撤权锁屏障集成测试。

**明确不在 P1.2 范围内**：FastMCP Streamable HTTP、ASGI 认证中间件、`StrataEvidenceCacheStore` Redis 缓存与 T6、Docker 部署与 `AGENTS.md` / Codex CLI 联调（属 P1.3）；真实远端 LLM HTTP 客户端（属 Stage 3；P1.2 仅提供注入协议 + 确定性短路/校验/回退）。

交付文件清单：
- `data/probe_map.yaml`
- `src/strata/config.py`
- `src/strata/auth.py`
- `src/strata/models.py`（扩展）
- `src/strata/adapters/atlasrag_adapter.py`（读侧扩展）
- `src/strata/pipeline/probe.py`
- `src/strata/pipeline/router.py`
- `src/strata/pipeline/budget.py`
- `src/strata/pipeline/verifier.py`
- `src/strata/pipeline/service.py`
- `tests/test_probe_and_acl.py`、`tests/test_router_and_verifier.py`（离线 G1）
- `tests/test_retrieval_integration.py`（宿主机真实服务 G3：T1–T5 + 撤权并发屏障）

---

## 2. 已核实的前置事实

1. **真实冻结语料父段 Token 实测**（固定本地 `Qwen/Qwen3-Embedding-0.6B` revision `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3`，`add_special_tokens=False`，`local_files_only=True`，必须传显式 `allow_patterns=["tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt", "special_tokens_map.json", "added_tokens.json"]`）：
   - `KEP-3329` `Design Details > JobSpec API`（`L1354–1535`）：**1762 tokens**（≤ 1800；仅对 `content` 计数，不可叠加元数据或使用 `chars//4`）。
   - `KEP-3329` `Design Details > Evaluation`（`L1537–1567`，L1547 含 `../3939-allow-replacement-when-fully-terminated/`）：**362 tokens**。
   - `KEP-3939` `Design Details > Job API Definition > Defaulting and validation`（`L400–408`）：**91 tokens**。
   - `KEP-9901` `Design Details > Preemption Retry Matrix`（`L15–25`，`provisional`/`alpha`/`v1.37`）：**96 tokens**。
2. **底座锁序与无死锁证明**：
   - 写侧 `_publish` 事务锁序：`strata_kep_acl` → `strata_content_versions` → `documents`（触发器锁 `domain_security_state`）→ `strata_corpus_state`。
   - 写侧 `set_kep_acl` 事务锁序：`strata_kep_acl` → `documents`（触发器锁 `domain_security_state`）。
   - 读侧所有安全门统一锁序：**先 `domain_security_state` (`FOR SHARE`, `ORDER BY domain_id`) → 后 `strata_corpus_state` (`id=1 FOR SHARE`)**，不锁 `strata_kep_acl` 或 `strata_content_versions`。读写锁序完全兼容，无环路死锁。

---

## 3. 模块详细设计

### 3.1 `src/strata/config.py`

- `TargetSnapshotContext(FrozenModel)`：`repo: Nonblank`, `tag: Nonblank | None = None`, `commit_sha: GitSha`, `commit_ts: Timestamp`, `version: Nonblank`（校验 `parse_milestone_version(version) is not None`）。
- `StrataConfig(FrozenModel)`：
  - `token_budget: int = 1800`（`>= 1`，`STRATA_TOKEN_BUDGET`）
  - `rerank_min_score: float = 0.35`（`0.0 <= x <= 1.0`，`STRATA_RERANK_MIN_SCORE`）
  - `include_alternatives: bool = True`（`STRATA_INCLUDE_ALTERNATIVES`）
  - `enable_llm_router: bool = False`（`STRATA_ENABLE_LLM_ROUTER`）
  - `enable_llm_verifier: bool = False`（`STRATA_ENABLE_LLM_VERIFIER`）
  - `llm_base_url: str | None = None`, `llm_api_key: SecretStr | None = None`, `llm_model: str | None = None`, `llm_timeout_sec: float = 4.0`（`> 0`）
  - `snapshot_manifest: Path = Path("data/snapshots/manifest.json")`（`STRATA_SNAPSHOT_MANIFEST`）
  - `probe_map_path: Path = Path("data/probe_map.yaml")`（`STRATA_PROBE_MAP_PATH`）
  - `jwt_secret: SecretStr`（`STRATA_JWT_SECRET`，交由 AtlasRAG `McpConfig` 强密钥校验）
  - `jwt_issuer: Nonblank = "strata-local"`（`STRATA_JWT_ISSUER`）
  - `jwt_audience: Nonblank = "strata-mcp"`（`STRATA_JWT_AUDIENCE`）
  - `jwt_clock_skew_sec: int = 0`（`0 <= x <= 300`，M1 默认 `0` 以严格拒绝未来 `iat`）
  - `jwt_max_ttl_sec: int = 3600`（`1 <= x <= 86400`）
  - `target: TargetSnapshotContext`（默认取自 `manifest.default_target_code`，允许可信宿主 env `STRATA_TARGET_COMMIT` / `STRATA_TARGET_COMMIT_TS` / `STRATA_TARGET_VERSION` / `STRATA_TARGET_REPO` 覆盖；绝不来自工具参数）
  - `postgres_dsn: str`, `milvus_uri: str = "http://127.0.0.1:29530"`, `redis_url: str = "redis://127.0.0.1:16379/0"`, `embedding_device: str = "cuda"`, `reranker_device: str = "cuda"`
  - 注：不放闲置的读侧 `kep_subset` 字段（`STRATA_KEP_SUBSET` 仅作 P1.1 入库选择器）。
- `load_strata_config(environ: Mapping[str, str] | None = None, *, workspace: Path | None = None) -> StrataConfig`。

### 3.2 `src/strata/auth.py`

- `StrataAuthenticator`:
  - 构造 AtlasRAG `McpConfig(enabled=True, auth_mode=McpAuthMode.HS256_SHARED_SECRET, issuer=..., audience=..., hs256_secret=..., clock_skew_seconds=config.jwt_clock_skew_sec, max_token_ttl_seconds=config.jwt_max_ttl_sec)` 与 `JwtPrincipalResolver`。
  - `async def authenticate(self, authorization_header: str | None, *, now_epoch: int | None = None) -> PrincipalContext`：验签、验 `iss`/`aud`/`sub`/`exp`/`iat`/`nbf`/TTL/域/密级/角色，并检查 `now < expires_at_epoch_seconds`（当 `now_epoch` 为 `None` 时用注入时钟 `int(self._clock())`）。
  - `def resolve_scope(self, principal: PrincipalContext) -> EffectiveAuthorizationScope`：
    - 验证 `principal = PrincipalContext.model_validate(principal)`；要求 `KEP_DOMAIN ("strata-sig-apps")` 在 `principal.authorized_domains` 中，否则抛 `McpScopeDeniedError(AUTHORIZATION_DENIED, ...)`。
    - 显式传入 `principal_id=principal.principal_id`、`effective_domains=(KEP_DOMAIN,)`、`classification_ceiling=principal.classification_ceiling`、`acl_principals=principal.acl_principals`、`scope_hash=compute_acl_scope_hash(...)`。
  - `def require_not_expired(self, principal: PrincipalContext, *, now: float | None = None) -> None`：校验 `current < principal.expires_at_epoch_seconds`，否则抛 `McpAuthenticationError`。
- `ReadContext(FrozenModel)`：`principal: PrincipalContext`, `scope: EffectiveAuthorizationScope`, `target: TargetSnapshotContext`, `epochs: dict[str, int]`（或不可变 `tuple[tuple[str, int], ...]` + `epochs_map` 属性）, `corpus_generation: int`。
- 不在 `src/strata/auth.py` 暴露 JWT 签发函数。

### 3.3 `src/strata/models.py` 扩展

- **公共工具契约（`extra="forbid"`, `frozen=True`）**：
  - `StrataStatus(StrEnum)`：`OK`, `INSUFFICIENT_EVIDENCE`, `CONFLICT_DETECTED`, `EXPIRED_OR_DRAFT_ONLY`, `AUTH_OR_SERVICE_ERROR`。
  - `QueryMode = Literal["auto", "active", "history"]`
  - `RecallReason = Literal["direct_match", "see_also_1hop", "superseded_by"]`
  - 共享相对 POSIX 路径校验函数 `normalize_relative_posix_path(path: str) -> str`：去除前导 `./`，拒绝空串、空白、NUL/控制字符、绝对路径、反斜杠、`..` 穿越段。
  - `ProbeDesignConstraintsRequest(FrozenModel)`：`file_paths: Annotated[tuple[Nonblank, ...], Field(max_length=64)]`（每项过 `normalize_relative_posix_path`）。
  - `ProbeConstraintItem(FrozenModel)`：`kep_id: KepId`, `title: Nonblank`, `stage: Nonblank`, `latest_milestone: Nonblank`, `matched_paths: tuple[Nonblank, ...]`。
  - `ProbeDesignConstraintsResponse(FrozenModel)`：`status: Literal["OK", "AUTH_OR_SERVICE_ERROR"]`, `target_commit: GitSha`, `constraints: tuple[ProbeConstraintItem, ...] = ()`（`AUTH_OR_SERVICE_ERROR` 时强制 `constraints == ()`）。
  - `QueryDesignContextRequest(FrozenModel)`：
    - `decision_question: Annotated[Nonblank, Field(max_length=4096)]`
    - `symbols: Annotated[tuple[Annotated[Nonblank, Field(max_length=128)], ...], Field(max_length=32)] = ()`
    - `file_paths: Annotated[tuple[Nonblank, ...], Field(max_length=32)] = ()`（每项过 `normalize_relative_posix_path`）
    - `mode: QueryMode = "auto"`
  - `EvidenceItem(FrozenModel)`：精确 14 字段（`doc_id`, `repo`, `doc_commit_sha`, `file_path`, `blob_sha`, `section_path`, `section_role`, `line_start`, `line_end`, `kep_status`, `stage`, `latest_milestone`, `recall_reason`, `content`）。
  - `QueryMetrics(FrozenModel)`：`router_used: bool = False`, `router_tokens: int = 0`, `verifier_tokens: int = 0`, `latency_ms: int = 0`（均 `>= 0`）。
  - `QueryDesignContextResponse(FrozenModel)`：
    - `status: StrataStatus`, `target_commit: GitSha`, `evidences: Annotated[tuple[EvidenceItem, ...], Field(max_length=3)] = ()`, `conflict_summary: Nonblank | None = None`, `missing_decision: Nonblank | None = None`, `metrics: QueryMetrics`。
    - 状态矩阵校验：
      - `OK`：`1 <= len(evidences) <= 3`，`conflict_summary is None`，`missing_decision is None`。
      - `CONFLICT_DETECTED`：**`len(evidences) == 2`**，`conflict_summary is not None`，`missing_decision is None`。
      - `EXPIRED_OR_DRAFT_ONLY`：`evidences == ()`，`missing_decision is not None`，`conflict_summary is None`。
      - `INSUFFICIENT_EVIDENCE`：`evidences == ()`，`missing_decision is not None`，`conflict_summary is None`。
      - `AUTH_OR_SERVICE_ERROR`：`evidences == ()`，`conflict_summary is None`，`missing_decision is None`。
- **内部读侧与交接模型**：
  - `ObservationDependency(FrozenModel)`：`doc_id: KepId`, `physical_document_id: str`, `physical_revision_id: str`, `observation_id: str`。
  - `ProbeMetadataRecord(FrozenModel)`：`doc_id: KepId`, `title: Nonblank`, `kep_status: KepStatus`, `stage: Nonblank`, `latest_milestone: Nonblank`, `is_superseded: bool`, `dependency: ObservationDependency`。
  - `ScoredChild(FrozenModel)`：`chunk_id: str`, `document_id: str`, `revision_id: str`, `parent_id: str`, `observation_id: str`, `doc_id: KepId`, `kep_status: KepStatus`, `stage: Nonblank`, `latest_milestone: Nonblank`, `is_superseded: bool`, `section_role: SectionRole`, `rerank_score: float`, `dense_score: float | None = None`, `bm25_score: float | None = None`, `fusion_score: float | None = None`。
  - `ParentRef(FrozenModel)`：`document_id: str`, `revision_id: str`, `parent_id: str`, `observation_id: str`。
  - `RankedParentEvidence(FrozenModel)`：`ref: ParentRef`, `item: EvidenceItem`, `score: float`, `is_superseded: bool`, `dependency: ObservationDependency`, `authorized_see_also: tuple[KepId, ...] = ()`, `authorized_superseded_by: tuple[KepId, ...] = ()`（仅存当前授权且切面内 ID，严禁含未授权 ID！）。
  - `ReadContextStamp(FrozenModel)`：`scope_hash: str`, `target_commit: GitSha`, `target_commit_ts: Timestamp`, `target_version: Nonblank`, `epochs: tuple[tuple[str, int], ...]`, `corpus_generation: int`, `request_mode: QueryMode | None = None`, `display_policy: Literal["active", "history"] | None = None`。
  - `ProbeExecution(FrozenModel)`：`response: ProbeDesignConstraintsResponse`, `dependencies: tuple[ObservationDependency, ...]`, `stamp: ReadContextStamp | None = None`。
  - `QueryExecution(FrozenModel)`：`response: QueryDesignContextResponse`, `dependencies: tuple[ObservationDependency, ...]`, `stamp: ReadContextStamp | None = None`。
- **语义里程碑与现行判定（含 Q2 规则）**：
  - `parse_milestone_version(value: str) -> tuple[int, int, int] | None`：匹配 `^v?([0-9]+)\.([0-9]+)(?:\.([0-9]+))?$`，按整型分量比较。
  - `is_active_kep(*, kep_status: str, latest_milestone: str, target_version: str, is_superseded: bool) -> bool`：
    当且仅当 `kep_status == "implemented"`、`not is_superseded`、且 `parse_milestone_version(latest_milestone) <= parse_milestone_version(target_version)` 时返回 `True`。
- **受限引用检测（Q1 方案 B）**：
  - `contains_restricted_kep_reference(text: str, restricted_kep_ids: Collection[str]) -> bool`：
    仅针对某已授权观察的 `restricted_kep_ids = (raw see_also | supersedes | superseded_by) - authorized_in_slice_doc_ids`（提取数字部分 `num`），检查 `text` 是否出现：
    1. `(?<![A-Za-z0-9_])KEP-{num}(?![A-Za-z0-9_])`（不区分大小写），或
    2. `(?<![A-Za-z0-9_]){num}-[a-z0-9][a-z0-9-]*`（匹配 KEP 目录名、相对链接如 `../3939-allow-replacement-when-fully-terminated/` 及 GitHub KEP URL），或
    3. `(?:/|\.\./)keps/[^/\s)]+/{num}(?![0-9])`。
    - 仅作整段/整子段排除判定，**绝不改写或涂黑原文**。

### 3.4 `data/probe_map.yaml` 与 `src/strata/pipeline/probe.py`

- `data/probe_map.yaml`：严格按 `v0.3` §3.4 写入 `pkg/controller/job/` 与 `pkg/apis/batch/v1/` → `["KEP-3329", "KEP-3939"]` 及 `rationale`。
- `ProbeMap` 加载时校验每条 `path_prefix`（允许末尾 `/` 表示目录前缀，主体过规范相对 POSIX 路径检查）与 `kep_id`；匹配规则：`prefix` 尾随 `/` 时 `path.startswith(prefix)`，否则 `path == prefix or path.startswith(prefix + "/")`。
- `probe_design_constraints_with_receipt(...)`：
  1. 校验请求 + JWT + `open_read_context`（固定锁序读 `epochs` 与 `corpus_generation`）。
  2. 静态匹配得 `kep_id -> sorted matched_paths`；若为空，仍过最终发布门校验安全状态与代次后返回 `OK, constraints=()`。
  3. 调 `adapter.probe_metadata(ctx, candidate_kep_ids)`（**纯 PG，零向量/embedding/reranker/LLM**）。
  4. 过滤仅保留 `is_active_kep(kep_status=..., latest_milestone=..., target_version=ctx.target.version, is_superseded=rec.is_superseded)` 的记录；无权、切面外或非现行（含草案/未来里程碑/已取代）静默剔除，但将已授权、进入判定的记录依赖纳入 `dependencies`（确保状态变化或撤权被复核）。
  5. 经 `adapter.revalidate_before_publication(ctx, dependencies=..., publication=publication)`，返回按 `kep_id` 升序排列的 `ProbeExecution`。

### 3.5 `src/strata/adapters/atlasrag_adapter.py` 读侧扩展

保留 P1.1 全部写入与 `authorized_at` 公开签名兼容；`__init__` 新增可选只读依赖参数：`reranker: RerankerProvider | None = None`、`evidence_profile: LocalEvidenceProfile | None = None`、`parent_context: ParentContextService | None = None`、`clock: Callable[[], float] = time`。

内部共享连接原语：
- `async def _read_security_and_authorized(conn, scope, *, issued_at, expires_at, target_commit_ts, lock_security, expected_epochs=None, expected_generation=None, clock) -> tuple[AuthorizedObservations, int]`：
  1. 若 `lock_security=True`，按固定锁序先 `DomainSecurityRepository(conn).get_states(scope.effective_domains, for_share=True)`，再 `SELECT generation FROM strata_corpus_state WHERE id=1 FOR SHARE`（非锁读则普通 `SELECT`）。
  2. **拿锁后**取 `now = clock()`：校验 `now < expires_at`（否则抛 `McpAuthenticationError`）、域完整性（否则抛 `McpEpochUnavailableError`）、严格 `issued_at > state.min_token_iat`（否则抛 `McpScopeDeniedError`）。
  3. 若传入 `expected_epochs` / `expected_generation` 且与当前值不同，抛 `McpEpochRevokedError`。
  4. 执行原 `authorized_at` 的 PG 授权切面查询（联表 `strata_observations`, `strata_kep_acl`, `strata_content_versions` + `DocumentRepository.list_published_in_domains`）。

新增 7 个读侧方法：
1. `open_read_context(principal, scope, target) -> ReadContext`：在 fresh 事务中拿共享锁，校验 `now < exp`、`iat > min_token_iat`，固定 `(epochs, corpus_generation)`。
2. `probe_metadata(ctx, kep_ids) -> tuple[ProbeMetadataRecord, ...]`：在 fresh 事务中复核安全态与代次，投影匹配 `kep_ids` 的授权切面元数据（带 `is_superseded = bool(obs.superseded_by)`，不读 `chunks`）。
3. `search_children(ctx, *, question, queries, symbols, roles, logical_doc_ids=None) -> tuple[ScoredChild, ...]`:
   - 预选：调 `_read_security_and_authorized` 复核 `epochs` & `corpus_generation`。记录全量 `authorized_doc_ids = {obs.doc_id for obs in auth.observations.values()}`（用于 Q1 计算每篇观察的受限引用集！）。若指定 `logical_doc_ids`，在内存求交重建过滤后的 `PublishedRevisionSet`；空集直接返回 `()`。
   - 编译共享范围：`StrataScopeFilter(target_commit_ts=ctx.target.commit_ts, section_roles=tuple(roles), logical_doc_ids=...)`（不设 `kep_statuses` 以保留草案/失效与被取代信号）。
   - **Dense 路**：对去重保序后的 `queries`（至少 1 条）逐一调 `DenseRetriever.retrieve(q, ...)`（经 `QueryEmbeddingProvider.embed_query`）；**任一调用 `UNAVAILABLE` 立即抛 `DependencyUnavailableError`**；多 query 时对各 `OK` 列表按 `sum(1/(rrf_k + rank))`（平局 `(best_rank, chunk_id)`，校验重名身份一致）合并为一个去重 `RetrievalBranchResult(branch=DENSE)`。
   - **词法路（BM25 + PG 精确符号）**：每个授权范围只调一次 `BM25Retriever.retrieve(bm25_query, ...)`，其中 `bm25_query` 保留 `question` 与原样 `symbols`；若 `UNAVAILABLE` 立即抛 `DependencyUnavailableError`。当 `symbols` 非空时，在同一授权 `published.pairs`、`chunk_type='TEXT_CHILD'`、`section_role = ANY(roles)` 范围内从 PG `chunks JOIN strata_chunk_provenance` 读取规范子段文本，以 `re.escape(sym)` + 区分大小写 + 标识符边界（仅首/尾为 `[A-Za-z0-9_]` 时加对应边界）匹配，按 `(-distinct_syms, -total_hits, chunk_id)` 排序截取至 `bm25_top_k`，**优先并入词法分支去重且不伪造 `bm25_score`**（精确独占命中 `bm25_score=None`，若同时被 BM25 命中则保留真实 `bm25_score`）。
   - **融合与故障优先**：调一次 `fuse(dense_branch, bm25_branch, profile=profile)`；若 `pool.degraded` 抛 `DependencyUnavailableError`；若 `not pool.candidates` 直接返回 `()`。
   - **Q1 子段受限引用过滤（送 BGE 前）**：对每个候选，用其观察的 `restricted_kep_ids = (raw_relations - authorized_doc_ids)` 调用 `contains_restricted_kep_reference(candidate.retrieval_text, restricted_kep_ids)`，剔除含受限引用的子段；若剔除后为空直接返回 `()`。
   - **`before_rerank` 门**：在 fresh 事务拿共享锁复核 `now < exp`、`iat > min_token_iat`、`epochs`、`corpus_generation` 及全部候选的 `(D, R, observation_id)` 仍在授权切面内。
   - **Rerank**：检查 `self._reranker is not None`，调 `RerankerService(provider=self._reranker, profile=profile).rerank(pool, original_query=question)`；若 `pool.degraded` 或 `pool.ordering is not CandidateOrdering.RERANKER` → 抛 `DependencyUnavailableError`。
   - **丢弃未评分尾部**：严格只保留 `candidate.scores.rerank_score is not None` 的子段，联结 `strata_chunk_provenance`（子段 `section_role`）与观察元数据输出 `tuple[ScoredChild, ...]`。
4. `fetch_parents(ctx, refs_with_scores, *, allowed_roles, recall_reason) -> tuple[RankedParentEvidence, ...]`:
   - `refs_with_scores` 为 `Sequence[tuple[ParentRef, float]]`（按 `(D, R, parent_id)` 去重校验）。
   - **`before_parent_expansion` 门**：fresh 事务拿共享锁复核安全态、代次及每个 `ref` 的 `(D, R, observation_id)`；记录全量 `authorized_doc_ids`。
   - 调 `ParentContextService.expand(...)` 取得 `LocalEvidence.content` 并执行底座 `current_revision` 与 chunk header 完整性校验。
   - 联结 `strata_chunk_provenance` 父段行，核对 `chunk_type='parent'`、`blob_sha == obs.blob_sha`、`section_role in allowed_roles`。
   - **Q1 父段受限引用过滤（预算/复核/交付前）**：对每个完整父段 `content` 执行 `contains_restricted_kep_reference(content, restricted_kep_ids)`，命中则整段剔除！
   - 构造 `RankedParentEvidence`（`authorized_see_also`/`authorized_superseded_by` 仅保留 `authorized_doc_ids` 交集）。
5. `fetch_related(ctx, *, source_obs_ref: ObservationDependency, relation: Literal["see_also", "superseded_by"], question, queries, symbols, roles, rerank_min_score, active_only) -> RelatedExpansionResult`:
   - 返回 `RelatedExpansionResult(parents: tuple[RankedParentEvidence, ...], traversed_dependencies: tuple[ObservationDependency, ...])`。
   - 先在 fresh 事务拿共享锁核验 `source_obs_ref` 仍在授权切面，读其原始边（与全量 `authorized_observations` 匹配）。
   - **`relation == "see_also"`**：取 `raw see_also` 与当前授权切面 `doc_id` 求交（排除源本身）；若 `active_only=True`，进一步过滤目标满足 `is_active_kep`（含 `not target.is_superseded`！）。无目标直接返回空结果。否则调用 `search_children(..., logical_doc_ids=targets)` → 过滤 `rerank_score >= rerank_min_score` → 按 `(D, R, parent_id)` 取每父段最高分 → `fetch_parents(..., recall_reason="see_also_1hop")`。
   - **`relation == "superseded_by"`**：在当前授权切面观察图上从 `source_obs_ref` 沿原始 `superseded_by` BFS 追踪（维护 `visited` 防环，最大深度 5），记录所有经过的授权中间节点到 `traversed_dependencies`：
     - `active_only=True` 时：遇到 `is_active_kep` 为真的合格终点（`implemented` + 里程碑达标 + 自身原始 `superseded_by` 为空）即收集为目标终点；若中间节点即便 `implemented` 但仍有非空 `superseded_by` 则继续前进；遇到环、深度上限、未授权或切面外缺失节点则终止该分支（**绝不回退到源或中间被取代节点**）。
     - 对收集到的终点目标集调用 `search_children(..., logical_doc_ids=terminal_targets)` → 过滤 `>= rerank_min_score` → `fetch_parents(..., recall_reason="superseded_by")`。
6. `revalidate_before_verifier(ctx, *, dependencies) -> None`：在外部可选 `llm_verifier` 接收父段正文前执行一次完整共享锁安全门校验（避免派发已撤权正文给模型）。
7. `revalidate_before_publication(ctx, *, dependencies, publication=None) -> None`：在 fresh 事务按固定锁序拿 `FOR SHARE` 锁，锁后校验 `now < exp`、`iat > min_token_iat`、`epochs`、`corpus_generation` 与全部 `dependencies` 的精确授权与观察绑定；若传入 `publication: AsyncExitStack`，将事务上下文注册到 `publication` 持锁直到传输层交付完成。

### 3.6 `src/strata/pipeline/router.py`

- `RouteDecision(FrozenModel)`：`intent: Literal["active", "history"]`, `rewritten_queries: tuple[Nonblank, ...]`, `expand_1hop: bool`, `router_used: bool`, `router_tokens: int`。
- `LlmRouterClient(Protocol)`：`async def route(self, *, decision_question: str, symbols: tuple[str, ...], file_paths: tuple[str, ...], timeout_sec: float) -> tuple[Mapping[str, Any], int]`（只接收请求三要素）。
- `route_query(request, config, *, llm_client=None)`:
  - `not config.enable_llm_router` 或 `request.mode != "auto"` 或 `llm_client is None` → 确定性短路：`intent = "history" if request.mode == "history" else "active"`, `rewritten_queries = (request.decision_question,)`, `expand_1hop = True`, `router_used = False`, `router_tokens = 0`。
  - 开启时限时调用并严格校验（`intent` 枚举、`rewritten_queries` 1–3 条非空串且去重保序、`expand_1hop` 严格 bool、`tokens >= 0`）；任何超时、异常或非法结构安全回退至确定性默认值（`router_used=False`, `router_tokens=0`）。

### 3.7 `src/strata/pipeline/budget.py`

- `TokenCounter(Protocol)`：`def count_tokens(self, text: str) -> int`。
- `QwenLocalTokenCounter`：延迟单例加载本地固定 `QWEN_MODEL_ID` + `QWEN_REVISION`（`local_files_only=True` + 显式 `allow_patterns`），用 `len(tokenizer.encode(text, add_special_tokens=False))` 仅对 `parent.item.content` 计数。
- `select_parent_refs(scored_children, *, min_score) -> tuple[tuple[ParentRef, float], ...]`：过滤 `rerank_score >= min_score`，按 `(document_id, revision_id, parent_id)` 取最高分并按 `(-score, doc_id, parent_id)` 排序。
- `merge_and_rank_parents(parents: Sequence[RankedParentEvidence]) -> tuple[RankedParentEvidence, ...]`：
  - 按 `(ref.document_id, ref.revision_id, ref.parent_id)` 去重：保留最高 `score`，同父段多路命中时 `recall_reason` 优先级为 `direct_match > superseded_by > see_also_1hop`（仅决定来源标签，绝不抬高分数）。
  - 统一按 `(-score, item.doc_id, ref.parent_id)` 排序。
- `assemble_atomic_budget(parents, *, token_budget, token_counter, max_parents=3) -> BudgetAssemblyResult`：
  - 不可拆分父段原子计数；若第 1 段 `tokens > token_budget` → 立即返回 `selected=(), first_parent_exceeded=True, rejected_first=parents[0]`（严禁跳过第 1 段、严禁截断）；后续段超限整段跳过继续尝试至多选满 3 段。

### 3.8 `src/strata/pipeline/verifier.py` 与 `src/strata/pipeline/service.py`

- **`LlmVerifierClient(Protocol)`**：
  `async def verify(self, *, decision_question: str, parents: tuple[RankedParentEvidence, ...], timeout_sec: float) -> tuple[Mapping[str, Any], int]`
  仅在 `config.enable_llm_verifier and llm_verifier is not None and not allow_history_body` 时启用，且调用前必须先通过 `adapter.revalidate_before_verifier(ctx, dependencies=...)`。
- **后置复核结果严格校验（`validate_verifier_output`）**：
  - 校验 `answers_question: StrictBool`, `conflict_detected: StrictBool`, `conflict_summary: str | None`, `kept_parent_ids: list[str]`（禁止重复 ID、禁止输入集之外的任意 ID）。
  - 若 `answers_question is False` 或 `not kept_parent_ids`（且 `not conflict_detected`）→ `INSUFFICIENT_EVIDENCE`（`evidences=()`）。
  - 若 `conflict_detected is True`：
    - 严格要求 `kept_parent_ids` 为 **恰好 2 个不同的**、属于本次已选现行父段的 `parent_id`，且 `conflict_summary` 非空；若载荷另含 `conflict_excerpts`（长度为 2 的非空串序列），验证每条摘录分别为对应父段 `content` 的逐字子串，并在最终 `conflict_summary` 中呈现两份校验摘录与冲突点（未显式提供时从两段已选现行父段提取有界原文短摘录附入 `conflict_summary`）。
    - 输出 `CONFLICT_DETECTED`，`evidences` 精确为这两份现行父段完整 `EvidenceItem`（保留完整溯源锚点）。
  - 任何超时、异常、重复/域外 ID、伪造摘录或非法结构 → 抛 `VerifierUnavailableError`，由服务门面映射为 **`AUTH_OR_SERVICE_ERROR`**（`evidences=(), conflict_summary=None, missing_decision=None`）。
- **`StrataService`（`src/strata/pipeline/service.py`）**：
  - 提供：
    - `probe_design_constraints(authorization_header, request, *, publication=None) -> ProbeDesignConstraintsResponse`
    - `probe_design_constraints_with_receipt(...) -> ProbeExecution`
    - `query_design_context(authorization_header, request, *, publication=None) -> QueryDesignContextResponse`
    - `query_design_context_with_receipt(...) -> QueryExecution`
  - `query_design_context_with_receipt` 完整编排：
    1. 计时开始；验 JWT、派生 `scope`、`open_read_context`。
    2. `route_query` → `decision`；`allow_history_body = (request.mode == "history")`（**4A 铁律**）。
    3. `allowed_roles = ("normative", "rejected_alternatives") if config.include_alternatives else ("normative",)`。
    4. `search_children` → `select_parent_refs(min_score=config.rerank_min_score)` → `fetch_parents(recall_reason="direct_match")`；将所有召回父段依赖计入 `dependencies`。
    5. **4A 分流与按观察去重展开**：
       - `not allow_history_body`（`auto`/`active`）：
         - 按 `is_active_kep(..., is_superseded=p.is_superseded)` 划分 `active_parents` 与 `non_active_parents`。
         - 按 `source_obs_id` 去重，对所有 `p.is_superseded` 的直接命中观察调 `fetch_related(relation="superseded_by", active_only=True)`，将追查到的现行替代并入 `active_parents`，并将 `traversed_dependencies` 与结果依赖加入 `dependencies`。
         - 若 `not active_parents`：
           - 若 `non_active_parents` 非空 → 过 `revalidate_before_publication` → 返回 **`EXPIRED_OR_DRAFT_ONLY`**（`evidences=()`，通用安全 `missing_decision`）。
           - 否则 → 过 `revalidate_before_publication` → 返回 **`INSUFFICIENT_EVIDENCE`**（`evidences=()`，通用安全 `missing_decision`）。
         - 若 `decision.expand_1hop` 为真：按 `source_obs_id` 去重，对 `active_parents` 中 `authorized_see_also` 非空的观察调 `fetch_related(relation="see_also", active_only=True)`，并入 `active_parents` 与 `dependencies`。
         - `eligible = merge_and_rank_parents(active_parents)`。
       - `allow_history_body`（仅显式 `history`）：
         - 若直接命中父段为空 → 过 `revalidate_before_publication` → 返回 **`INSUFFICIENT_EVIDENCE`**。
         - 若 `decision.expand_1hop` 为真，按 `source_obs_id` 去重对 `authorized_see_also` 非空的观察调 `fetch_related(relation="see_also", active_only=False)`，并入候选与 `dependencies`。
         - `eligible = merge_and_rank_parents(all_parents)`。
    6. **原子预算组装**：`assemble_atomic_budget(eligible, token_budget=config.token_budget, token_counter=token_counter, max_parents=3)`。若 `first_parent_exceeded` 或 `not selected` → 过 `revalidate_before_publication` → 返回 **`INSUFFICIENT_EVIDENCE`**。
    7. **可选后置复核**：若启用，先 `revalidate_before_verifier(ctx, dependencies=...)`，再调 `llm_verifier` 并严格校验，得出 `OK` / `INSUFFICIENT_EVIDENCE` / `CONFLICT_DETECTED`。
    8. **最终发布门**：调用 `revalidate_before_publication(ctx, dependencies=sorted_unique_deps, publication=publication)`，组装 `latency_ms` 返回 `QueryExecution`。
  - **统一 Fail-Closed 异常捕获**：认证失败、域/密级/水位拒绝、epoch/代次漂移、锁等待期间 JWT 过期、Milvus/Qwen/BGE 未初始化或不可用、裸 `psycopg.Error`、已启用 `llm_verifier` 故障、任何 `AtlasRAGError`/`OSError` → 一律返回 `AUTH_OR_SERVICE_ERROR`（`evidences=(), conflict_summary=None, missing_decision=None` / `constraints=()`），绝不泄漏内部错误细节或部分正文。

---

## 4. 验收门禁与测试矩阵

1. **G1 离线单元测试**（不依赖 DB/GPU/网络/HF 缓存）：
   - `tests/test_probe_and_acl.py`：
     - 路径前缀边界匹配、未映射合法 `file_paths` 正常检索、T1 双用户探针与非现行/被取代过滤；
     - HS256 固定算法、`iss`/`aud`/域/密级校验、未来 `iat` 拒绝（`clock_skew=0`）、`iat <= min_token_iat` 拒绝、工具参数伪造字段拒绝；
     - Q1 受限引用在子段（BGE 前）与父段（预算/复核/交付前）整段排除（含 `history` 模式），保留其他安全小节原文；
     - 多 query 去重与 RRF 合并、精确大小写字面量符号匹配（含标点符号、大小写、超串、精确独占命中进 BGE、无权命中剔除、不伪造 `bm25_score`）、未评分尾部 `None` 剔除；
     - 故障发生在读取/模型未初始化/外置 verifier/最终发布门三处的全链路 `AUTH_OR_SERVICE_ERROR`（全空字段）。
   - `tests/test_router_and_verifier.py`：
     - `router` 短路/超时/坏 JSON 回退；**4A 铁律**（`mode="auto"` + 路由预测 `history` 仍拦截）；
     - 阈值 `0.349`/`0.35`/`0.40`/`None` 边界；原子预算（1–3 段、中段超限整段跳过、首段超限返回 `INSUFFICIENT_EVIDENCE` 无截断）；
     - Q2 `superseded_by` 链（`implemented(superseded) -> implemented(superseded) -> terminal active`、环、深度超限、无权中间/终点不回退原件）与 `see_also` 按观察去重展开；
     - 语义里程碑比较（`v1.9 < v1.10`, `v1.31 <= v1.36 < v1.37`, 非法字符串 fail-closed）；
     - mock 后置复核（相关性否决、严格 2 段冲突 + 原文摘录校验、重复/域外 ID 拒绝、伪造摘录拒绝、启用 verifier 超时/非法结构映射 `AUTH_OR_SERVICE_ERROR`、`before_verifier` 撤权拦截）；
     - 内部 `ExecutionReceipt.dependencies` 完备性验证（含 `EXPIRED_OR_DRAFT_ONLY`、首段超限、复核否决与关系遍历中间节点）。
   - 既有 P1.1 离线单测 + `ruff check` + `mypy src` 0 告警。
2. **G2 底座无回归**：`git -C vendor/AtlasRAG status` clean（0 修改）。
3. **G3 宿主机真实服务集成测试**（`tests/test_retrieval_integration.py`，Postgres 17.8 + Milvus 2.6.20 + CUDA Qwen3 + CUDA BGE-reranker-v2-m3 + 本地固定 Qwen3 tokenizer）：
   - **T1**：`probe_design_constraints(["pkg/controller/job/pod_failure_policy.go"])`，甲返回 3329+3939 且零 embedding/Milvus/BGE 调用；乙仅返回 3329 且整份 JSON 零 `"3939"`；含 9901 的测试映射中 9901 被剔除。
   - **T2**：退出码 0 排除规则查询 → `OK`，命中 KEP-3329 `Design Details > JobSpec API`，`blob_sha`、`line_start=1354`、`line_end=1535`、`doc_commit_sha` 与冻结原文逐行一致且包含 `L1388–1393`。
   - **T3**：
     - 真实跨模块交互问题（默认排序）记录 3329 源观察、授权 3939 目标与真实 BGE 分数；
     - 受控首轮仅命中 3329 对照（关一跳 `expand_1hop=False` 无 3939；开一跳 `expand_1hop=True` 返回 `KEP-3939` 且 `recall_reason="see_also_1hop"`）；
     - 正/反双用户对照：甲可见 3329 `### Evaluation` 原链接；乙两次查询整份响应 JSON 均零 `"3939"` 且无任何关联/取代元数据泄漏；
     - 合成 `superseded_by` 链实测（`implemented(superseded) -> implemented(superseded) -> terminal active`、环、无权中间节点）。
   - **T4**：查询 KEP-9901（`preemptionRetryBudget`）——甲在 `active`/`auto` 得 `EXPIRED_OR_DRAFT_ONLY`（`evidences=[]`）；甲在 `history` 得 `OK` 且完整保留管道表格 + 表后 Note 与 `provisional`/`v1.37`/行号；未授权用户乙在 `active`/`history` 均得 `INSUFFICIENT_EVIDENCE`。
   - **T5**：固定首选 `JobSpec API`（1762 tokens），`STRATA_TOKEN_BUDGET=1762` → `OK`，`STRATA_TOKEN_BUDGET=1761` → `INSUFFICIENT_EVIDENCE`（零截断）；真实无关工程问题经 BGE `< 0.35` 拦截 → `INSUFFICIENT_EVIDENCE`。
   - **附加实测**：`STRATA_INCLUDE_ALTERNATIVES=false` 过滤 `rejected_alternatives`；双连接撤权并发屏障（撤权先提交 → 拒绝；发布门先拿 `FOR SHARE` 锁持栈 → 并发撤权阻塞至交付退出；锁等待期间 JWT 过期 → `AUTH_OR_SERVICE_ERROR`）；撤权后旧 JWT 命中 `min_token_iat` 得 `AUTH_OR_SERVICE_ERROR`，续签新 JWT 仅见剩余授权 KEP。
