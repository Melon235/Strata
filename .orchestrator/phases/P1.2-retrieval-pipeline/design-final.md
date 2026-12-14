# Strata P1.2 实施设计稿（v3）：确定性检索管线与 T1–T5

- **阶段**：Stage 1 / 子阶段 P1.2（确定性检索管线、鉴权上下文、探针、原子预算、4A 硬闸门与 T1–T5 验收）
- **修订说明（v2 → v3，完整闭合 `advisor-r2.md` 全部 6 项残余缺口）**：
  1. **P0 · `hold_verifier_gate` 异步上下文锁覆盖派发**：将外置 `llm_verifier` 校验改为 `@asynccontextmanager hold_verifier_gate(ctx, dependencies=...)`，在固定锁序共享锁事务内限时 `await asyncio.wait_for(llm_verifier.verify(...), timeout=...)`，消除校验与正文派发之间的撤权窗口，取消或超时自动退出释放锁；新增双连接屏障测试。
  2. **P1 · 全提前返回路径共享 `publication` + 引用放行依赖入回执**：所有业务状态（`OK` / `INSUFFICIENT_EVIDENCE` / `EXPIRED_OR_DRAFT_ONLY` / `CONFLICT_DETECTED`）统一将同一 `publication: AsyncExitStack | None` 传入 `revalidate_before_publication`；Q1 引用判定中，使源文链接得以放行的**已授权目标观察**计入 `ExecutionReceipt.dependencies`，被排除的未授权目标 ID 绝不写入回执；仅可缓存业务状态携带 `stamp`，`AUTH_OR_SERVICE_ERROR` 的 `stamp=None`。
  3. **P1 · Verifier 缺失 client 强失败 + 服务端构造受限冲突摘要**：`enable_llm_verifier=True` 进入复核分支但 `llm_verifier is None` 时返回全空 `AUTH_OR_SERVICE_ERROR`；模型仅接收已选父段 ID 与必要正文；`conflict_detected=True` 时除验证 2 个不同已选 ID 与逐字摘录外，还校验冲突点中不出现两份已选父段之外的任何 KEP 引用，对外 `conflict_summary` 由服务端用校验过的有界摘录与合法冲突点构造。
  4. **P1 · `EvidenceItem.is_current_at_target` + 版本解析空值保护**：为 `EvidenceItem` 增加 `is_current_at_target: bool`（保留原始 `kep_status`/正文，不披露替代 ID 或原因，显式 `history` 下可清楚标示已被取代的旧 `implemented` KEP 为 `is_current_at_target=False`）；明确 `parse_milestone_version` 任一侧为 `None` 时 `is_active_kep` 直接返回 `False`。
  5. **P1 · M1 固定 `jwt_clock_skew_sec = 0`**：所有 M1 配置固定 `clock_skew_seconds=0`，确保严格拒绝任何未来 `iat`。
  6. **P1 · T3 真实组与受控组断言对齐**：真实组断言甲返回 `OK` 且最终 `evidences` 含经 3329 一跳找到的 3939 父段（与直接路径重合时按父段身份核对轨迹）；受控组关一跳时甲核对 `evidences` 中无 `doc_id == "KEP-3939"`（允许甲见 3329 `Evaluation` 原链接），乙则在两组全串断言零 `"3939"`。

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

## 2. 已核实的前置事实与锁序证明

1. **真实冻结语料父段 Token 实测**（固定本地 `Qwen/Qwen3-Embedding-0.6B` revision `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3`，`add_special_tokens=False`，`local_files_only=True`，必须传显式 `allow_patterns=["tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt", "special_tokens_map.json", "added_tokens.json"]`）：
   - `KEP-3329` `Design Details > JobSpec API`（`L1354–1535`）：**1762 tokens**（≤ 1800；仅对 `content` 计数，不可叠加元数据或使用 `chars//4`）。
   - `KEP-3329` `Design Details > Evaluation`（`L1537–1567`，L1547 含 `../3939-allow-replacement-when-fully-terminated/`）：**362 tokens**。
   - `KEP-3939` `Design Details > Job API Definition > Defaulting and validation`（`L400–408`）：**91 tokens**。
   - `KEP-9901` `Design Details > Preemption Retry Matrix`（`L15–25`，`provisional`/`alpha`/`v1.37`）：**96 tokens**。
2. **读写锁序与无死锁**：
   - 写侧 `_publish`：`strata_kep_acl` → `strata_content_versions` → `documents`（触发器锁 `domain_security_state`）→ `strata_corpus_state`。
   - 写侧 `set_kep_acl`：`strata_kep_acl` → `documents`（触发器锁 `domain_security_state`）。
   - 读侧所有安全门（入口、rerank 前、父段展开前、关系展开前、verifier 派发门、最终发布门）：统一锁序 **先 `domain_security_state` (`FOR SHARE`, `ORDER BY domain_id`) → 后 `strata_corpus_state` (`id=1 FOR SHARE`)**，其余表普通 `SELECT`。读写无相反锁序。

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
  - `jwt_clock_skew_sec: Literal[0] = 0`（M1 固定为 `0`，确保所有 M1 配置均严格拒绝未来 `iat`）
  - `jwt_max_ttl_sec: int = 3600`（`1 <= x <= 86400`）
  - `target: TargetSnapshotContext`（默认取自 `manifest.default_target_code`，允许可信宿主 env `STRATA_TARGET_COMMIT` / `STRATA_TARGET_COMMIT_TS` / `STRATA_TARGET_VERSION` / `STRATA_TARGET_REPO` 覆盖；绝不来自工具参数）
  - `postgres_dsn: str`, `milvus_uri: str = "http://127.0.0.1:29530"`, `redis_url: str = "redis://127.0.0.1:16379/0"`, `embedding_device: str = "cuda"`, `reranker_device: str = "cuda"`
  - 不设读侧闲置 `kep_subset` 字段（`STRATA_KEP_SUBSET` 仅作 P1.1 入库选择器）。
- `load_strata_config(environ: Mapping[str, str] | None = None, *, workspace: Path | None = None) -> StrataConfig`。

### 3.2 `src/strata/auth.py`

- `StrataAuthenticator`:
  - 构造 AtlasRAG `McpConfig(enabled=True, auth_mode=McpAuthMode.HS256_SHARED_SECRET, issuer=..., audience=..., hs256_secret=..., clock_skew_seconds=0, max_token_ttl_seconds=config.jwt_max_ttl_sec)` 与 `JwtPrincipalResolver`。
  - `async def authenticate(self, authorization_header: str | None, *, now_epoch: int | None = None) -> PrincipalContext`：验签、固定 HS256、验 `iss`/`aud`/`sub`/`exp`/`iat`/`nbf`/TTL/域/密级/角色，并检查 `now < expires_at_epoch_seconds`（当 `now_epoch` 为 `None` 时用注入时钟 `int(self._clock())`）。
  - `def resolve_scope(self, principal: PrincipalContext) -> EffectiveAuthorizationScope`：要求 `KEP_DOMAIN` 在 `principal.authorized_domains` 内（否则抛 `McpScopeDeniedError(AUTHORIZATION_DENIED, ...)`），显式传入 `principal_id=principal.principal_id`、`effective_domains=(KEP_DOMAIN,)`、`classification_ceiling=principal.classification_ceiling`、`acl_principals=principal.acl_principals`、`scope_hash=compute_acl_scope_hash(...)`。
  - `def require_not_expired(self, principal: PrincipalContext, *, now: float | None = None) -> None`：校验 `current < principal.expires_at_epoch_seconds`，否则抛 `McpAuthenticationError`。
- `ReadContext(FrozenModel)`：`principal: PrincipalContext`, `scope: EffectiveAuthorizationScope`, `target: TargetSnapshotContext`, `epochs: tuple[tuple[str, int], ...]`（配 `epochs_map` 属性）, `corpus_generation: int`。
- 不在 `src/strata/auth.py` 暴露 JWT 签发函数。

### 3.3 `src/strata/models.py` 扩展

- **公共工具契约（`extra="forbid"`, `frozen=True`）**：
  - `StrataStatus(StrEnum)`：`OK`, `INSUFFICIENT_EVIDENCE`, `CONFLICT_DETECTED`, `EXPIRED_OR_DRAFT_ONLY`, `AUTH_OR_SERVICE_ERROR`。
  - `QueryMode = Literal["auto", "active", "history"]`
  - `RecallReason = Literal["direct_match", "see_also_1hop", "superseded_by"]`
  - 共享相对 POSIX 路径校验 `normalize_relative_posix_path(path: str) -> str`：去除前导 `./`，拒绝空串、空白、NUL/控制字符、绝对路径、反斜杠、`..` 穿越段。
  - `ProbeDesignConstraintsRequest(FrozenModel)`：`file_paths: Annotated[tuple[Nonblank, ...], Field(max_length=64)]`（每项过 `normalize_relative_posix_path`）。
  - `ProbeConstraintItem(FrozenModel)`：`kep_id: KepId`, `title: Nonblank`, `stage: Nonblank`, `latest_milestone: Nonblank`, `matched_paths: tuple[Nonblank, ...]`。
  - `ProbeDesignConstraintsResponse(FrozenModel)`：`status: Literal["OK", "AUTH_OR_SERVICE_ERROR"]`, `target_commit: GitSha`, `constraints: tuple[ProbeConstraintItem, ...] = ()`（`AUTH_OR_SERVICE_ERROR` 时强制 `constraints == ()`）。
  - `QueryDesignContextRequest(FrozenModel)`：
    - `decision_question: Annotated[Nonblank, Field(max_length=4096)]`
    - `symbols: Annotated[tuple[Annotated[Nonblank, Field(max_length=128)], ...], Field(max_length=32)] = ()`
    - `file_paths: Annotated[tuple[Nonblank, ...], Field(max_length=32)] = ()`（每项过 `normalize_relative_posix_path`）
    - `mode: QueryMode = "auto"`
  - `EvidenceItem(FrozenModel)`：15 字段——`v0.3` §4.2 全部 14 字段（`doc_id`, `repo`, `doc_commit_sha`, `file_path`, `blob_sha`, `section_path`, `section_role`, `line_start`, `line_end`, `kep_status`, `stage`, `latest_milestone`, `recall_reason`, `content`）+ 派生适用状态 **`is_current_at_target: bool`**（在 `active`/`auto` 恒为 `True`；在显式 `history` 保留原始 `kep_status` 与正文，并以 `is_current_at_target=False` 客观标注已被取代、草案或未来里程碑的旧件，不披露替代 ID 或原因）。
  - `QueryMetrics(FrozenModel)`：`router_used: bool = False`, `router_tokens: int = 0`, `verifier_tokens: int = 0`, `latency_ms: int = 0`（均 `>= 0`）。
  - `QueryDesignContextResponse(FrozenModel)`：
    - `status: StrataStatus`, `target_commit: GitSha`, `evidences: Annotated[tuple[EvidenceItem, ...], Field(max_length=3)] = ()`, `conflict_summary: Nonblank | None = None`, `missing_decision: Nonblank | None = None`, `metrics: QueryMetrics`。
    - 状态矩阵校验：
      - `OK`：`1 <= len(evidences) <= 3`，`conflict_summary is None`，`missing_decision is None`。
      - `CONFLICT_DETECTED`：`len(evidences) == 2`，`conflict_summary is not None`，`missing_decision is None`。
      - `EXPIRED_OR_DRAFT_ONLY`：`evidences == ()`，`missing_decision is not None`，`conflict_summary is None`。
      - `INSUFFICIENT_EVIDENCE`：`evidences == ()`，`missing_decision is not None`，`conflict_summary is None`。
      - `AUTH_OR_SERVICE_ERROR`：`evidences == ()`，`conflict_summary is None`，`missing_decision is None`。
- **内部读侧与回执模型**：
  - `ObservationDependency(FrozenModel)`：`doc_id: KepId`, `physical_document_id: str`, `physical_revision_id: str`, `observation_id: str`。
  - `ProbeMetadataRecord(FrozenModel)`：`doc_id: KepId`, `title: Nonblank`, `kep_status: KepStatus`, `stage: Nonblank`, `latest_milestone: Nonblank`, `is_superseded: bool`, `dependency: ObservationDependency`。
  - `ScoredChild(FrozenModel)`：`chunk_id: str`, `document_id: str`, `revision_id: str`, `parent_id: str`, `observation_id: str`, `doc_id: KepId`, `kep_status: KepStatus`, `stage: Nonblank`, `latest_milestone: Nonblank`, `is_superseded: bool`, `section_role: SectionRole`, `rerank_score: float`, `dense_score: float | None = None`, `bm25_score: float | None = None`, `fusion_score: float | None = None`。
  - `SearchChildrenResult(FrozenModel)`：`children: tuple[ScoredChild, ...]`, `reference_dependencies: tuple[ObservationDependency, ...] = ()`（记录子段引用判定涉及的已授权源及放行目标依赖，不含任何未授权 ID）。
  - `ParentRef(FrozenModel)`：`document_id: str`, `revision_id: str`, `parent_id: str`, `observation_id: str`。
  - `RankedParentEvidence(FrozenModel)`：`ref: ParentRef`, `item: EvidenceItem`, `score: float`, `is_superseded: bool`, `dependency: ObservationDependency`, `authorized_see_also: tuple[KepId, ...] = ()`, `authorized_superseded_by: tuple[KepId, ...] = ()`。
  - `FetchParentsResult(FrozenModel)`：`parents: tuple[RankedParentEvidence, ...]`, `reference_dependencies: tuple[ObservationDependency, ...] = ()`（含使父段内引用得以放行的已授权目标观察，以及被整段剔除父段的已授权源观察；绝不含未授权目标 ID）。
  - `RelatedExpansionResult(FrozenModel)`：`parents: tuple[RankedParentEvidence, ...]`, `dependencies: tuple[ObservationDependency, ...] = ()`（含源观察、沿途授权中间节点、引用放行依赖与结果父段依赖）。
  - `ReadContextStamp(FrozenModel)`：`scope_hash: str`, `target_commit: GitSha`, `target_commit_ts: Timestamp`, `target_version: Nonblank`, `epochs: tuple[tuple[str, int], ...]`, `corpus_generation: int`, `request_mode: QueryMode | None = None`, `display_policy: Literal["active", "history"] | None = None`。
  - `ProbeExecution(FrozenModel)`：`response: ProbeDesignConstraintsResponse`, `dependencies: tuple[ObservationDependency, ...]`, `stamp: ReadContextStamp | None = None`（`AUTH_OR_SERVICE_ERROR` 时强制 `stamp is None` 且 `dependencies == ()`）。
  - `QueryExecution(FrozenModel)`：`response: QueryDesignContextResponse`, `dependencies: tuple[ObservationDependency, ...]`, `stamp: ReadContextStamp | None = None`（`AUTH_OR_SERVICE_ERROR` 时强制 `stamp is None` 且 `dependencies == ()`）。
- **语义里程碑与现行判定（含显式 `None` 保护与 Q2）**：
  - `parse_milestone_version(value: str) -> tuple[int, int, int] | None`：匹配 `^v?([0-9]+)\.([0-9]+)(?:\.([0-9]+))?$`。
  - `is_active_kep(*, kep_status: str, latest_milestone: str, target_version: str, is_superseded: bool) -> bool`：
    ```python
    if kep_status != "implemented" or is_superseded:
        return False
    milestone = parse_milestone_version(latest_milestone)
    target = parse_milestone_version(target_version)
    if milestone is None or target is None:
        return False
    return milestone <= target
    ```
- **受限/放行引用识别（Q1 方案 B）**：
  - `find_referenced_kep_ids(text: str, candidate_kep_ids: Collection[str]) -> frozenset[str]`：
    从 `candidate_kep_ids`（某观察原始 `see_also | supersedes | superseded_by` 集合）中识别在 `text` 中被显式引用的 KEP ID（逐个提取数字 `num`，匹配 `(?<![A-Za-z0-9_])KEP-{num}(?![A-Za-z0-9_])`（不区分大小写）、`(?<![A-Za-z0-9_]){num}-[a-z0-9][a-z0-9-]*`（不区分大小写）或 `(?:/|\.\./)keps/[^/\s)]+/{num}(?![0-9])`）。
  - 判定规则：
    - 若命中的 `referenced` 集合与 `restricted = raw_relations - authorized_doc_ids` 有交集 → **整子段/整父段排除**（不改写原文），仅记录已授权源观察到 `reference_dependencies`，绝不写入未授权目标 ID。
    - 否则（允许放行）→ 若 `referenced & authorized_doc_ids` 非空，将这些使文本链接得以放行的**已授权目标观察**记录到 `reference_dependencies`！
  - 另提供 `extract_all_kep_references(text: str) -> frozenset[str]`（用于 `verifier.py` 校验 `conflict_summary` 中出现的任意 KEP 引用，仅允许指向两份已选父段自身 `doc_id`）。

### 3.4 `data/probe_map.yaml` 与 `src/strata/pipeline/probe.py`

- `data/probe_map.yaml`：按 `v0.3` §3.4 写入 `pkg/controller/job/` 与 `pkg/apis/batch/v1/` → `["KEP-3329", "KEP-3939"]` 及 `rationale`。
- 路径边界前缀匹配：加载时校验每条 `path_prefix`（主体规范相对 POSIX 路径，允许尾随 `/`）与 `kep_id`；匹配时 `prefix` 尾随 `/` 判 `path.startswith(prefix)`，否则判 `path == prefix or path.startswith(prefix + "/")`。
- `probe_design_constraints_with_receipt(...)`：
  1. 校验请求 + JWT + `open_read_context`。
  2. 静态匹配得 `kep_id -> sorted matched_paths`；为空时同样过 `revalidate_before_publication(ctx, dependencies=(), publication=publication)` 返回 `OK, constraints=()`。
  3. 调 `adapter.probe_metadata(ctx, candidate_kep_ids)`（**纯 PG，零向量/embedding/reranker/LLM**）。
  4. 按 `is_active_kep(..., is_superseded=rec.is_superseded)` 过滤；无权、切面外或非现行静默剔除，但将已授权、参与判定的观察依赖全部纳入 `dependencies`。
  5. 调用 `adapter.revalidate_before_publication(ctx, dependencies=deps, publication=publication)`，返回按 `kep_id` 升序的 `ProbeExecution`（带 `ReadContextStamp`）。

### 3.5 `src/strata/adapters/atlasrag_adapter.py` 读侧扩展

保留 P1.1 全部写入与 `authorized_at` 公开签名兼容；`__init__` 新增可选只读依赖：`reranker: RerankerProvider | None = None`、`evidence_profile: LocalEvidenceProfile | None = None`、`parent_context: ParentContextService | None = None`、`clock: Callable[[], float] = time`。

内部共享连接原语 `_read_security_and_authorized(conn, scope, *, issued_at, expires_at, target_commit_ts, lock_security, expected_epochs=None, expected_generation=None, clock)`:
1. 若 `lock_security=True`，固定先 `DomainSecurityRepository(conn).get_states(scope.effective_domains, for_share=True)`，再 `SELECT generation FROM strata_corpus_state WHERE id=1 FOR SHARE`。
2. **拿锁后**读取 `now = clock()`：校验 `now < expires_at`（否则抛 `McpAuthenticationError`）、域完整性（否则抛 `McpEpochUnavailableError`）、严格 `issued_at > state.min_token_iat`（否则抛 `McpScopeDeniedError`）。
3. 若传入 `expected_epochs` / `expected_generation` 不一致，抛 `McpEpochRevokedError`。
4. 在同一连接执行授权切面查询并跨表校验 `DocumentRepository.list_published_in_domains`。

新增 7 个读侧方法：
1. `open_read_context(principal, scope, target) -> ReadContext`：fresh 事务拿共享锁校验 `now < exp`、`iat > min_token_iat`，锁定 `(epochs, corpus_generation)`。
2. `probe_metadata(ctx, kep_ids) -> tuple[ProbeMetadataRecord, ...]`：fresh 事务共享锁复核后投影匹配 `kep_ids` 的授权切面元数据（带 `is_superseded`）。
3. `search_children(ctx, *, question, queries, symbols, roles, logical_doc_ids=None) -> SearchChildrenResult`:
   - 预选并获取全量 `authorized_obs_by_doc_id`；若指定 `logical_doc_ids` 则求交过滤（空集直接返回空 `SearchChildrenResult`）。
   - 编译共享 `StrataScopeFilter(target_commit_ts=..., section_roles=..., logical_doc_ids=...)`（不设 `kep_statuses`）。
   - **Dense 路**：去重保序的每条 `q` 调 `DenseRetriever.retrieve(q, ...)`（走 `QueryEmbeddingProvider.embed_query`）；任一 `UNAVAILABLE` 立即抛 `DependencyUnavailableError`；多条 `q` 按 `sum(1/(rrf_k + rank))`（平局 `(best_rank, chunk_id)`，核验身份一致）合为一路去重 `DENSE`。
   - **词法路**：每个授权范围调用一次 `BM25Retriever.retrieve(bm25_query, ...)`（保留 `question` + 原样 `symbols`；`UNAVAILABLE` 立即抛 `DependencyUnavailableError`）；`symbols` 非空时在同一授权 `published.pairs`、`TEXT_CHILD`、`section_role = ANY(roles)` 范围查 PG `chunks JOIN strata_chunk_provenance` 规范文本做区分大小写 + 标识符边界的 `re.escape` 字面量匹配，按 `(-distinct_syms, -total_hits, chunk_id)` 截取 `bm25_top_k` 并优先并入词法路去重（不伪造 `bm25_score`）。
   - 调一次 `fuse(dense_branch, bm25_branch, profile=profile)`；先判 `pool.degraded` 抛 `DependencyUnavailableError`，再判空池直接返回。
   - **Q1 子段引用判定（送 BGE 前）**：逐子段调 `find_referenced_kep_ids(candidate.retrieval_text, raw_relations)`，命中未授权引用则剔除该子段并记录源依赖；放行则记录命中的已授权引用目标依赖。若剔除后为空直接返回（携带 `reference_dependencies`）。
   - **`before_rerank` 门**：fresh 事务共享锁复核 `now < exp`、`iat > min_token_iat`、`epochs`、`corpus_generation` 与全部剩余候选 `(D, R, observation_id)` 及 `reference_dependencies`。
   - **Rerank**：检查 `self._reranker is not None`，调 `RerankerService.rerank(pool, original_query=question)`；`pool.degraded` 或 `pool.ordering is not CandidateOrdering.RERANKER` → 抛 `DependencyUnavailableError`；丢弃 `rerank_score is None` 的未评分尾部，返回 `SearchChildrenResult`。
4. `fetch_parents(ctx, refs_with_scores, *, allowed_roles, recall_reason) -> FetchParentsResult`:
   - **`before_parent_expansion` 门**：fresh 事务共享锁复核安全态、代次与每个 `ref` 的 `(D, R, observation_id)`，记录全量 `authorized_obs_by_doc_id`。
   - 调 `ParentContextService.expand(...)` 取得 `LocalEvidence.content` 并做底座完整性校验；联结 `strata_chunk_provenance` 父段行核验 `chunk_type='parent'`、`blob_sha`、`section_role in allowed_roles`。
   - **Q1 父段引用判定（预算/复核/交付前，所有模式生效）**：逐父段调 `find_referenced_kep_ids(content, raw_relations)`：
     - 命中未授权引用 → 整段排除，记录该已授权源观察到 `reference_dependencies`（绝不记未授权目标 ID）。
     - 放行 → 记录所有使文中引用放行的已授权目标观察到 `reference_dependencies`，计算 `is_current_at_target = is_active_kep(...)`，构造 `RankedParentEvidence`（`authorized_see_also` / `authorized_superseded_by` 仅留授权切面交集）。
5. `fetch_related(ctx, *, source_obs_ref, relation, question, queries, symbols, roles, rerank_min_score, active_only) -> RelatedExpansionResult`:
   - fresh 事务共享锁核验 `source_obs_ref` 仍在授权切面并读其原始边与全量授权切面观察。
   - `see_also`：取 `raw see_also` 与授权切面求交（排源）；`active_only=True` 时要求目标满足 `is_active_kep`（含 `not target.is_superseded`）；调 `search_children(..., logical_doc_ids=targets)` → `>= rerank_min_score` → `fetch_parents(..., recall_reason="see_also_1hop")`。
   - `superseded_by`：在授权切面观察图上从 `source_obs_ref` 沿原始 `superseded_by` BFS 追踪（`visited` 防环、深度上限 5），记录源及全部经过的授权中间节点到 `dependencies`；`active_only=True` 时，中间节点即便 `implemented` 只要自身 `is_superseded` 仍继续走，仅将合格终点（`is_active_kep == True`）收集入 `terminal_targets`，环/超深/断链终止该分支且不回退原件；对 `terminal_targets` 调 `search_children` → `>= rerank_min_score` → `fetch_parents(..., recall_reason="superseded_by")`。
6. **`@asynccontextmanager hold_verifier_gate(ctx, *, dependencies) -> AsyncIterator[None]`（P0 闭合）**：
   - 进入上下文时开启 fresh PG 事务并按固定锁序拿 `FOR SHARE` 锁，锁后校验 `now < exp`、`iat > min_token_iat`、`epochs`、`corpus_generation` 及全部 `dependencies`（含送入 verifier 的父段与引用放行目标依赖）。
   - `yield` 期间保持事务与共享锁不释放，覆盖向外部 verifier 发出请求正文并限时等待响应的整个调用区间；无论正常返回、超时或取消均通过 `finally` + `settled_operation` 安全释放连接与锁。
7. `revalidate_before_publication(ctx, *, dependencies, publication=None) -> None`：
   - fresh 事务按固定锁序拿 `FOR SHARE` 锁，锁后校验 `now < exp`、`iat > min_token_iat`、`epochs`、`corpus_generation` 与全部 `dependencies` 精确匹配；若传入 `publication: AsyncExitStack`，将事务上下文托管到 `publication` 持锁直到传输层有界发送结束。

### 3.6 `src/strata/pipeline/router.py`

- 保持 v2 规格：确定性短路（`not config.enable_llm_router` 或 `request.mode != "auto"` 或 `llm_client is None`）返回 `expand_1hop=True, router_used=False, router_tokens=0`；开启时仅传 `(decision_question, symbols, file_paths)`，限时调用并校验 JSON，超时/异常/坏结构自动回退确定性默认值。

### 3.7 `src/strata/pipeline/budget.py`

- 保持 v2 规格：`QwenLocalTokenCounter`（固定本地 revision + 显式 `allow_patterns`，仅对 `parent.item.content` 计数）；`select_parent_refs` 过滤 `>= min_score` 按 `(D, R, parent_id)` 取最大分；`merge_and_rank_parents` 去重仅保留 1 预算位、标签优先 `direct_match > superseded_by > see_also_1hop`、排序恒为 `(-score, doc_id, parent_id)`；`assemble_atomic_budget` 上限 3 段不可拆分、首段超限立即返回 `first_parent_exceeded=True`（严禁跳过第 1 段、严禁截断）、后续段超限整段跳过。

### 3.8 `src/strata/pipeline/verifier.py` 与 `src/strata/pipeline/service.py`

- **Verifier 门禁与冲突摘要构造**：
  - `LlmVerifierClient.verify(...)` 仅接收最小输入：`decision_question` 与所选父段的 `(parent_id, doc_id, section_path, content)` 序列（绝不传原始关系边或其他文档）。
  - 若 `config.enable_llm_verifier` 且 `not allow_history_body` 且进入需复核分支（即已过 4A 与预算选出 1–3 段现行父段）但 `llm_verifier is None` → 立即抛 `VerifierUnavailableError` → 返回全空 `AUTH_OR_SERVICE_ERROR`！
  - 调用外置 `llm_verifier` 时必须包裹在 `async with adapter.hold_verifier_gate(ctx, dependencies=current_deps):` 之内并用 `asyncio.wait_for(..., timeout=config.llm_timeout_sec)` 限时执行。
  - 严格校验 `VerifierJudgement`：
    - `answers_question: StrictBool`, `conflict_detected: StrictBool`, `conflict_summary: str | None`, `kept_parent_ids: list[str]`（去重检查，严禁重复 ID 或输入集外 ID）。
    - `conflict_detected is True`：
      - 严格要求 `len(kept_parent_ids) == 2`（2 个不同已选现行父段 ID）且 `conflict_summary` 非空；
      - 使用 `extract_all_kep_references(conflict_summary)` 校验：摘要中若出现任意 KEP 引用，必须全部属于 `{kept[0].doc_id, kept[1].doc_id}`，否则判非法输出拒绝对外交付！
      - 若载荷提供 `conflict_excerpts`（长度 2 非空串序列），验证每条摘录分别为对应父段 `content` 的逐字子串（否则拒绝对外交付）；若未提供，由服务端从两份父段 `content` 确定性截取有界短摘录（如 ≤ 240 字符）。
      - 最终对外 `conflict_summary` 由**服务端统一构造**，包含两份校验摘录（标注各自 `doc_id` 与 `section_path`）及经校验的冲突点，同时 `evidences` 返回两份完整 `EvidenceItem`（保留完整溯源锚点）。
    - 任何超时、异常、重复/域外 ID、伪造摘录、摘要夹带未选 KEP 引用或非法结构 → `VerifierUnavailableError` → 全空 `AUTH_OR_SERVICE_ERROR`。
- **`StrataService`（`src/strata/pipeline/service.py`）**：
  - 所有业务早退路径（`INSUFFICIENT_EVIDENCE` / `EXPIRED_OR_DRAFT_ONLY` / `CONFLICT_DETECTED` / `OK`）均将同一 `publication: AsyncExitStack | None` 传入 `adapter.revalidate_before_publication(ctx, dependencies=sorted_unique_deps, publication=publication)`，并返回携带 `ReadContextStamp` 的 `Execution` 回执。
  - 所有异常路径（认证/授权/水位/epoch/代次/锁等待过期/Milvus/Qwen/BGE 未初始化或故障/裸 `psycopg.Error`/已启用 verifier 缺失或故障/任何 `AtlasRAGError` 或 `OSError`）一律返回全空 `AUTH_OR_SERVICE_ERROR`（`evidences=(), conflict_summary=None, missing_decision=None, stamp=None, dependencies=()`）。

---

## 4. 验收门禁与测试矩阵

1. **G1 离线单元测试**（不依赖 DB/GPU/网络/HF 缓存）：
   - `tests/test_probe_and_acl.py`：
     - 路径前缀边界匹配、未映射合法 `file_paths` 正常检索、T1 双用户探针与非现行/被取代过滤；
     - HS256 固定算法、`iss`/`aud`/域/密级校验、未来 `iat` 严格拒绝（固定 `clock_skew=0`）、`iat <= min_token_iat` 拒绝、工具参数伪造字段拒绝；
     - Q1 子段（BGE 前）与父段（预算/复核/交付前，含 `history`）受限引用整段排除；以 `Evaluation` 为唯一候选且关闭一跳时，验证甲回执含 3329+3939 依赖，乙空结果回执仅含授权源 3329；
     - 多 query 去重与 RRF 合并、精确大小写字面量符号匹配（含标点、大小写、超串、精确独占命中进 BGE、无权命中剔除、不伪造 `bm25_score`）、未评分尾部 `None` 剔除；
     - 异常发生在读取/模型未初始化/外置 verifier/最终门时全空 `AUTH_OR_SERVICE_ERROR`（且 `stamp=None`）。
   - `tests/test_router_and_verifier.py`：
     - `router` 短路/超时/坏 JSON 回退；**4A 铁律**（`mode="auto"` + 路由预测 `history` 仍拦截）；
     - 阈值 `0.349`/`0.35`/`0.40`/`None` 边界；原子预算（1–3 段、中段超限整段跳过、首段超限返回 `INSUFFICIENT_EVIDENCE` 无截断）；
     - Q2 `superseded_by` 链（`implemented(superseded) -> implemented(superseded) -> terminal active`、环、深度超限、无权中间/终点不回退原件）与 `see_also` 按观察去重展开；显式 `history` 下“已实施且被取代、替代项对乙不可见”输出 `kep_status="implemented", is_current_at_target=False` 且零替代 ID 泄漏；
     - 语义里程碑比较（含 `None`/非法串 fail-closed）；
     - mock 后置复核：相关性否决、严格 2 段冲突 + 服务端摘录构造、重复/域外 ID 拒绝、伪造摘录拒绝、**摘录合法但摘要夹带未授权 KEP 引用拒绝**、**开启开关但 client 缺失返回 `AUTH_OR_SERVICE_ERROR`**、`hold_verifier_gate` 撤权拦截与超时释放；
     - 内部 `ExecutionReceipt`（含 `EXPIRED_OR_DRAFT_ONLY`、首段超限、复核否决、关系中间节点、引用放行依赖与早退路径共享 `publication`）。
   - 既有 P1.1 离线单测 + `ruff check` + `mypy src` 0 告警。
2. **G2 底座无回归**：`git -C vendor/AtlasRAG status` clean（0 修改）。
3. **G3 宿主机真实服务集成测试**（`tests/test_retrieval_integration.py`，Postgres 17.8 + Milvus 2.6.20 + CUDA Qwen3 + CUDA BGE-reranker-v2-m3 + 本地固定 Qwen3 tokenizer）：
   - **T1**：`probe_design_constraints(["pkg/controller/job/pod_failure_policy.go"])`，甲返回 3329+3939 且零 embedding/Milvus/BGE 调用；乙仅返回 3329 且整份 JSON 零 `"3939"`；含 9901 的测试映射中 9901 被剔除。
   - **T2**：退出码 0 排除规则查询 → `OK`，命中 KEP-3329 `Design Details > JobSpec API`，`blob_sha`、`line_start=1354`、`line_end=1535`、`doc_commit_sha`、`is_current_at_target=True` 与冻结原文逐行一致且包含 `L1388–1393`。
   - **T3**：
     - 真实默认排序组：断言甲返回 `OK` 且最终 `evidences` 含经 3329 一跳找到的 3939 父段（与直接路径重合时按父段身份核对轨迹并记录真实 BGE 分数）；
     - 受控首轮仅命中 3329 开关对照：关一跳时甲的 `evidences` 无 `doc_id == "KEP-3939"`（同时作为正对照验证甲可见 3329 `Evaluation` 原链接），开一跳时甲返回 `KEP-3939` 且 `recall_reason="see_also_1hop"`；乙在两组中整份序列化 JSON 均零 `"3939"` 且无任何关联/取代元数据泄漏；
     - 合成 `superseded_by` 链实测（`implemented(superseded) -> implemented(superseded) -> terminal active`、环、无权中间节点 + 显式 `history` 下 `is_current_at_target=False`）。
   - **T4**：查询 KEP-9901（`preemptionRetryBudget`）——甲在 `active`/`auto` 得 `EXPIRED_OR_DRAFT_ONLY`（`evidences=[]`）；甲在 `history` 得 `OK` 且完整保留管道表格 + 表后 Note、`kep_status="provisional"`、`stage="alpha"`、`latest_milestone="v1.37"`、`is_current_at_target=False`、精确行号；未授权用户乙在 `active`/`history` 均得 `INSUFFICIENT_EVIDENCE`。
   - **T5**：固定首选 `JobSpec API`（1762 tokens），`STRATA_TOKEN_BUDGET=1762` → `OK`，`STRATA_TOKEN_BUDGET=1761` → `INSUFFICIENT_EVIDENCE`（零截断）；真实无关工程问题经 BGE `< 0.35` 拦截 → `INSUFFICIENT_EVIDENCE`。
   - **附加实测**：`STRATA_INCLUDE_ALTERNATIVES=false` 过滤 `rejected_alternatives`；双连接并发屏障（① 最终发布门：撤权先提交 → 拒绝；发布门先拿 `FOR SHARE` 持栈 → 并发撤权阻塞至交付退出；锁等待期间 JWT 过期 → `AUTH_OR_SERVICE_ERROR`；② `hold_verifier_gate`：撤权先提交 → verifier 收到零正文；派发门先得锁 → 撤权在交付前不能提交）；撤权后旧 JWT 命中 `min_token_iat` 得 `AUTH_OR_SERVICE_ERROR`，续签新 JWT 仅见剩余授权 KEP。

---

## 5. 终审定稿实施备忘（源自 `advisor-r3.md`）

1. **同 KEP 双父段冲突支持**：`CONFLICT_DETECTED` 严格绑定 2 个不同的已选现行 `parent_id`（两段可来自同一 KEP 也可来自不同 KEP），冲突出处按已校验的 `parent_id` 生成；服务端组装的摘录与模型提供的 `conflict_excerpts` 统一遵守服务端有界长度上限（例如 ≤ 240 字符）。
2. **取消清理实证**：`hold_verifier_gate` 并发测试中，除验证“撤权先提交 → verifier 收到零正文”与“派发先得锁 → 并发撤权阻塞”外，再加一例“主动取消等待中的 verifier 调用 → 等待写锁的撤权连接随后成功获取锁并提交”，实证锁与连接清理完成。
3. **离线与宿主机测试解耦**：离线 G1 单测（`tests/test_probe_and_acl.py`, `tests/test_router_and_verifier.py`）不得依赖数据库、GPU、网络或 `~/.cache/huggingface`（在单测中注入轻量确定性 `TokenCounter`；`QwenLocalTokenCounter` 在 `tests/test_retrieval_integration.py` 中对真实冻结语料实测）。
