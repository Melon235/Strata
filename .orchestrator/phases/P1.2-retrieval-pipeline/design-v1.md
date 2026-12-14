# Strata P1.2 实施设计稿（v1）：确定性检索管线与 T1–T5

- **阶段**：Stage 1 / 子阶段 P1.2（确定性检索管线、鉴权上下文、探针、原子预算、4A 硬闸门与 T1–T5 验收）
- **依据**：`docs/strata_design_v0_3.md`（§3.4, §4, §5, §7.1 T1–T5）、`docs/atlasrag-recon.md`（§1, §4, §5, §7, §9, §10）、P1.1 落地代码（`Strata@82765ef`, `vendor/AtlasRAG@ddaddf0`）
- **明确不包含（留待 P1.3 / Stage 3）**：
  - FastMCP Streamable HTTP 服务器、ASGI 中间件、`StrataEvidenceCacheStore` Redis 缓存与 T6 撤权缓存失效、Docker 部署与 `AGENTS.md` / Codex CLI 联调（均属 P1.3）。
  - 真实远端 OpenAI 兼容 LLM 网络调用客户端实现（Stage 3 开启 `STRATA_ENABLE_LLM_ROUTER=true` / 后置复核；P1.2 仅提供可注入协议接口 + 确定性短路/校验/回退逻辑并用离线 mock 测试覆盖）。

---

## 1. 目标与总体边界

P1.2 在 **零修改 `vendor/AtlasRAG`**（预期）的前提下，补齐 Strata 的只读服务端编排层与适配层读路径，使系统在本地真实 PostgreSQL 17.8 + Milvus 2.6.20 + Qwen3-Embedding-0.6B + BAAI/bge-reranker-v2-m3（CUDA FP16）上端到端通过 **T1–T5** 硬验收，并准备好供 P1.3 FastMCP 直接包装的双工具服务接口：

1. `src/strata/config.py`：运行与检索配置加载、可信目标代码快照绑定、环境变量校验。
2. `src/strata/auth.py`：包装 AtlasRAG `JwtPrincipalResolver`（HS256）、构造可信 `ReadContext`、统一 fail-closed 错误映射。
3. `src/strata/models.py` 扩展：MCP 双工具入参/出参模型、五类状态码、证据项与 metrics 模型（`extra="forbid"` 防客户端参数伪造身份/切面）。
4. `data/probe_map.yaml` 与 `src/strata/pipeline/probe.py`：静态路径前缀映射 + PG 授权/切面/版本状态过滤探针（零向量、零 LLM）。
5. `src/strata/adapters/atlasrag_adapter.py` 读侧扩展：`open_read_context`、`probe_metadata`、`search_children`（含 PG 授权域内精确大小写标识符匹配）、`fetch_parents`、`fetch_related`（`see_also` / `superseded_by` 授权展开与未授权边剥离）、`revalidate_before_publication`（支持 `AsyncExitStack` 供 P1.3 跨发送持锁）。
6. `src/strata/pipeline/router.py`：确定性短路（`STRATA_ENABLE_LLM_ROUTER=false` 或 `mode != "auto"`，`expand_1hop=True`）+ 可注入 `LlmRouterClient` 协议与严格 JSON 校验/超时回退。
7. `src/strata/pipeline/budget.py`：逐子段 `>= STRATA_RERANK_MIN_SCORE (0.35)` 阈值过滤（丢弃 `None` 未评分尾部）、按 `(D, R, parent_id)` 去重、`superseded_by` / `see_also` 展开、基于固定本地 Qwen3 tokenizer 的不可拆分父段原子预算组装（上限 3 段，严禁截断）。
8. `src/strata/pipeline/verifier.py`：确定性 4A 硬闸门（语义里程碑版本比较，仅显式 `mode="history"` 放行授权草案/失效正文）+ 可注入 `LlmVerifierClient` 协议与防 ID 越权复活校验。
9. `src/strata/pipeline/service.py`：聚合 `probe_design_constraints` 与 `query_design_context` 的端到端只读服务门面（统一计 `latency_ms`、执行最终发布门复核、异常 fail-closed 映射为 `AUTH_OR_SERVICE_ERROR`）。

---

## 2. 已核实的前置事实与约束

1. **真实冻结语料父段 Token 实测（已使用本地固定 revision Qwen3 tokenizer `add_special_tokens=False` 实测）**：
   - `KEP-3329` `Design Details > JobSpec API`（`L1354–1535`，含样例一 `L1388–1393` 退出码 0 规则）：**1762 tokens**（7725 chars），距默认 `STRATA_TOKEN_BUDGET=1800` 仅余 38 tokens。
     - **强制约束**：`budget.py` 必须仅对父段 `content` 计数（不可叠加 JSON 元数据字段），且默认生产计数器必须使用本地缓存的 `Qwen/Qwen3-Embedding-0.6B`（`revision="97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3"`，`local_files_only=True`），加载时须显式传 `allow_patterns=["tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt", "special_tokens_map.json", "added_tokens.json"]`（已实测无 `allow_patterns` 时 `huggingface_hub` 在离线模式会因缺少 `.gitattributes`/`README.md` 抛 `IncompleteSnapshotError`）。严禁使用 `len(chars)//4` 近似估算（7725//4=1931 会误杀 T2）。
   - `KEP-3329` `Design Details > Evaluation`（`L1537–1567`）：**362 tokens**。
     - **关键实测发现**：该小节第 1547 行原文含超链接 ``[`podReplacementPolicy: Failed`](../3939-allow-replacement-when-fully-terminated/)``（详见 §6 重点咨询问题 Q1）。
   - `KEP-3939` `Design Details > Job API Definition > Defaulting and validation`（`L400–408`）：**91 tokens**。
   - `KEP-9901` `Design Details > Preemption Retry Matrix`（`L15–25`，合成 `provisional`/`alpha`/`v1.37`）：**96 tokens**。
2. **AtlasRAG 底座既有契约**：
   - `BgeRerankerProvider`（`providers/reranker/bge.py:79-102`）要求显式 `device="cuda"`（FP16），返回经 sigmoid 的 `(0, 1)` 分数。
   - `RerankerService.rerank()`（`services/local_evidence/reranking.py:62-63`）在 provider 异常时不抛错而是置 `pool.degraded = True` 且保持非 `RERANKER` 排序；`fuse()` 在任一分支 `UNAVAILABLE` 时置 `pool.degraded = True`。Strata 必须检测 `pool.degraded`（含检索阶段与 rerank 阶段），一律抛出 `DependencyUnavailableError` 并映射为 `AUTH_OR_SERVICE_ERROR`，绝不将基础设施故障伪装成 `INSUFFICIENT_EVIDENCE`。
   - `McpSearchDomainDocsService` 内部写死了 `0.5` 充分性门槛（`mcp/service.py:394-401`），因此 P1.2 遵循 `atlasrag-recon.md` §1 在适配层直接组合 `HybridRetrievalService` / `DenseRetriever` / `BM25Retriever` / `fuse` / `RerankerService` / `ParentContextService`，不经 `McpSearchDomainDocsService`。
   - PostgreSQL 触发器 `20261207_0003` 在 `documents.acl_principals` 移除主体时自动推进 `domain_epoch` 与 `min_token_iat`；`authorized_at` 与所有 revalidation 门继续严格校验 `issued_at > min_token_iat`，绝不绕过。

---

## 3. 模块详细设计

### 3.1 `src/strata/config.py`

冻结模型 `TargetSnapshotContext` 与 `StrataConfig`：
- `TargetSnapshotContext(FrozenModel)`: `repo: Nonblank`, `tag: Nonblank | None = None`, `commit_sha: GitSha`, `commit_ts: Timestamp`, `version: Nonblank`（须通过 `parse_milestone_version` 校验）。
- `StrataConfig(FrozenModel)`:
  - `token_budget: int = 1800`（`>= 1`，`STRATA_TOKEN_BUDGET`）
  - `rerank_min_score: float = 0.35`（`0.0 <= x <= 1.0`，`STRATA_RERANK_MIN_SCORE`）
  - `include_alternatives: bool = True`（`STRATA_INCLUDE_ALTERNATIVES`）
  - `enable_llm_router: bool = False`（`STRATA_ENABLE_LLM_ROUTER`，M1 默认 `false`）
  - `enable_llm_verifier: bool = False`（`STRATA_ENABLE_LLM_VERIFIER`，M1 默认 `false`）
  - `llm_base_url: str | None = None`, `llm_api_key: SecretStr | None = None`, `llm_model: str | None = None`, `llm_timeout_sec: float = 4.0`
  - `snapshot_manifest: Path = Path("data/snapshots/manifest.json")`（`STRATA_SNAPSHOT_MANIFEST`）
  - `probe_map_path: Path = Path("data/probe_map.yaml")`（`STRATA_PROBE_MAP_PATH`）
  - `kep_subset: tuple[KepId, ...] | None = None`（`STRATA_KEP_SUBSET`）
  - `jwt_secret: SecretStr`（`STRATA_JWT_SECRET`，交由 `McpConfig` 强密钥规则校验 ≥32 字节）
  - `jwt_issuer: Nonblank = "strata-local"`（`STRATA_JWT_ISSUER`）
  - `jwt_audience: Nonblank = "strata-mcp"`（`STRATA_JWT_AUDIENCE`）
  - `jwt_clock_skew_sec: int = 30`, `jwt_max_ttl_sec: int = 3600`
  - `target: TargetSnapshotContext`（默认取自 `manifest.default_target_code`，允许可信服务端环境变量 `STRATA_TARGET_COMMIT` / `STRATA_TARGET_COMMIT_TS` / `STRATA_TARGET_VERSION` / `STRATA_TARGET_REPO` 覆盖；**绝不来自 MCP 工具入参**）
  - `postgres_dsn: str`, `milvus_uri: str = "http://127.0.0.1:29530"`, `redis_url: str = "redis://127.0.0.1:16379/0"`, `embedding_device: str = "cuda"`, `reranker_device: str = "cuda"`
- 提供 `load_strata_config(environ: Mapping[str, str] | None = None, *, workspace: Path | None = None) -> StrataConfig`。

### 3.2 `src/strata/auth.py`

- `StrataAuthenticator`:
  - 构造 AtlasRAG `McpConfig(enabled=True, auth_mode=McpAuthMode.HS256_SHARED_SECRET, issuer=..., audience=..., hs256_secret=..., clock_skew_seconds=..., max_token_ttl_seconds=...)` 与 `JwtPrincipalResolver`。
  - `async def authenticate(authorization_header: str | None, *, now_epoch: int | None = None) -> PrincipalContext`：调用 `resolver.resolve(...)` 并验证 `expires_at_epoch_seconds > now`。
  - `def resolve_strata_scope(principal: PrincipalContext) -> EffectiveAuthorizationScope`：
    - 要求 `KEP_DOMAIN ("strata-sig-apps")` 在 `principal.authorized_domains` 内，否则抛 `McpScopeDeniedError(AUTHORIZATION_DENIED, ...)`。
    - 构造 `effective_domains=(KEP_DOMAIN,)`、`classification_ceiling=principal.classification_ceiling`、`acl_principals=principal.acl_principals`、`scope_hash=compute_acl_scope_hash(...)`。
  - `def check_principal_not_expired(principal: PrincipalContext, *, now: float | None = None) -> None`：在请求开始及最终发布门复用，防止长查询跨过 `exp`。
- `ReadContext(FrozenModel)`（或不可变 dataclass）：
  - `principal: PrincipalContext`
  - `scope: EffectiveAuthorizationScope`
  - `target: TargetSnapshotContext`
  - `epochs: Mapping[str, int]`（请求入口在 PG `FOR SHARE` 下读取）
  - `corpus_generation: int`（请求入口从 `strata_corpus_state` 读取）
- 不在 `src/strata/auth.py` 暴露签发 JWT 的生产接口（测试用签发辅助放在 `tests/`）。

### 3.3 `src/strata/models.py` 扩展

沿用 `FrozenModel`（`extra="forbid"`, `frozen=True`），严格对齐 `v0.3` §4.1–§4.3：
- `StrataStatus(StrEnum)`：`OK`, `INSUFFICIENT_EVIDENCE`, `CONFLICT_DETECTED`, `EXPIRED_OR_DRAFT_ONLY`, `AUTH_OR_SERVICE_ERROR`。
- `QueryMode = Literal["auto", "active", "history"]`
- `RecallReason = Literal["direct_match", "see_also_1hop", "superseded_by"]`
- `ProbeDesignConstraintsRequest(FrozenModel)`：`file_paths: tuple[Nonblank, ...]`（上限 64 条，校验无 NUL/控制字符/路径穿越，不接受任何身份或版本字段）。
- `ProbeConstraintItem(FrozenModel)`：`kep_id: KepId`, `title: Nonblank`, `stage: Nonblank`, `latest_milestone: Nonblank`, `matched_paths: tuple[Nonblank, ...]`。
- `ProbeDesignConstraintsResponse(FrozenModel)`：`status: Literal["OK", "AUTH_OR_SERVICE_ERROR"]`, `target_commit: GitSha`, `constraints: tuple[ProbeConstraintItem, ...] = ()`（`AUTH_OR_SERVICE_ERROR` 时强约束 `constraints == ()`）。
- `QueryDesignContextRequest(FrozenModel)`：
  - `decision_question: Annotated[Nonblank, Field(max_length=4096)]`
  - `symbols: Annotated[tuple[Nonblank, ...], Field(max_length=32)] = ()`
  - `file_paths: Annotated[tuple[Nonblank, ...], Field(max_length=32)] = ()`
  - `mode: QueryMode = "auto"`
- `EvidenceItem(FrozenModel)`：精确包含 `v0.3` §4.2 全部 14 个字段：`doc_id`, `repo`, `doc_commit_sha`, `file_path`, `blob_sha`, `section_path`, `section_role`, `line_start`, `line_end`, `kep_status`, `stage`, `latest_milestone`, `recall_reason`, `content`。
  - 注：`line_start`/`line_end` 为返回完整父段在冻结 `blob_sha` 中的 1-based 闭区间（逐行切片与 `content` 逐字一致）。
- `QueryMetrics(FrozenModel)`：`router_used: bool = False`, `router_tokens: int = 0`, `verifier_tokens: int = 0`, `latency_ms: int = 0`（均为非负整数）。
- `QueryDesignContextResponse(FrozenModel)`：
  - `status: StrataStatus`
  - `target_commit: GitSha`
  - `evidences: tuple[EvidenceItem, ...] = ()`（最多 3 条）
  - `conflict_summary: Nonblank | None = None`
  - `missing_decision: Nonblank | None = None`
  - `metrics: QueryMetrics`
  - 模型校验矩阵：
    - `OK`：`1 <= len(evidences) <= 3`，`conflict_summary is None`，`missing_decision is None`。
    - `CONFLICT_DETECTED`：`2 <= len(evidences) <= 3`，`conflict_summary is not None`，`missing_decision is None`。
    - `EXPIRED_OR_DRAFT_ONLY`：`evidences == ()`，`missing_decision is not None`，`conflict_summary is None`。
    - `INSUFFICIENT_EVIDENCE`：`evidences == ()`，`missing_decision is not None`，`conflict_summary is None`。
    - `AUTH_OR_SERVICE_ERROR`：`evidences == ()`，`conflict_summary is None`。
- 内部读模型（供 adapter 与 pipeline 传递，不直接对外序列化未授权边）：
  - `ProbeMetadataRecord`：`doc_id`, `title`, `kep_status`, `stage`, `latest_milestone`, `physical_document_id`, `physical_revision_id`, `observation_id`。
  - `ScoredChild`：`chunk_id`, `document_id`, `revision_id`, `parent_id`, `observation_id`, `doc_id`, `kep_status`, `stage`, `latest_milestone`, `section_role`, `rerank_score: float`, `dense_score: float | None`, `bm25_score: float | None`, `fusion_score: float | None`。
  - `ParentRef`：`document_id`, `revision_id`, `parent_id`, `observation_id`。
  - `ParentEvidence`：含 `ParentRef` + 完整 `EvidenceItem` 字段 + **已按当前用户权限与切面过滤后的** `see_also`, `supersedes`, `superseded_by`（仅保留授权且在切面内的目标 KEP ID；并在 adapter 内部另记 `has_superseded_by: bool` 或仅由 `fetch_related` 访问内部边，避免将未授权 ID 暴露到任何上层对象或 LLM 输入！）。
- 版本工具函数 `parse_milestone_version(value: str) -> tuple[int, int, int] | None`：解析 `^v?(\d+)\.(\d+)(?:\.(\d+))?$`，按数值分量比较（`v1.9 < v1.10`, `v1.31 <= v1.36 < v1.37`），不可解析返回 `None`（fail-closed 为非现行）。
- 现行判定函数 `is_active_kep(kep_status: str, latest_milestone: str, target_version: str) -> bool`：`kep_status == "implemented"` 且 `parsed_milestone is not None and parsed_target is not None and parsed_milestone <= parsed_target`。

### 3.4 `data/probe_map.yaml` 与 `src/strata/pipeline/probe.py`

- `data/probe_map.yaml`：按 `v0.3` §3.4 原样落地 `pkg/controller/job/` 与 `pkg/apis/batch/v1/` → `["KEP-3329", "KEP-3939"]` 及 `rationale`。
- `ProbeMap` 加载器校验每个 `path_prefix` 为规范相对 POSIX 路径（拒绝 `..`、绝对路径、反斜杠、NUL），每个 `kep_id` 为合法 `KepId`。
- 路径归一化与边界前缀匹配：
  - 将传入 `file_paths` 去除前导 `./` 并校验规范相对 POSIX 路径。
  - 若 `prefix` 以 `/` 结尾则要求 `path.startswith(prefix)`；否则要求 `path == prefix or path.startswith(prefix + "/")`（防止 `pkg/controller/job` 误匹配 `pkg/controller/job_v2/foo.go`）。
  - 汇总 `kep_id -> sorted unique matched_paths`。
- 调用 `adapter.probe_metadata(ctx, candidate_kep_ids)`：
  - **纯 PG 查询**（零 embedding、零 Milvus、零 reranker、零 LLM）。
  - 仅保留授权、在切面 `[valid_from_ts, valid_to_ts)` 内、且通过现行版本状态过滤（`is_active_kep(rec.kep_status, rec.latest_milestone, ctx.target.version)`）的记录。
  - 无权、切面外、或非现行（如 `provisional`/`v1.37`）的 KEP 静默剔除，响应中不出现其任何 ID/标题。
  - 经 `adapter.revalidate_before_publication(ctx, dependencies, publication=publication)` 后按 `kep_id` 升序返回 `ProbeDesignConstraintsResponse`。

### 3.5 `src/strata/adapters/atlasrag_adapter.py` 读侧扩展

`AtlasRagAdapter.__init__` 新增可选只读依赖参数（保持 P1.1 写入调用方完全向后兼容，默认 `None`）：
- `reranker: RerankerProvider | None = None`
- `evidence_profile: LocalEvidenceProfile | None = None`
- `parent_context: ParentContextService | None = None`（默认基于 `self._uow` 构造 `cache_enabled=False`）

新增 6 个读侧方法：
1. `async def open_read_context(self, principal: PrincipalContext, scope: EffectiveAuthorizationScope, target: TargetSnapshotContext) -> ReadContext`
   - 在单个 PG 事务中 `FOR SHARE` 读取 `domain_security_state`（强制校验 `issued_at > min_token_iat` 与域完整性）和 `strata_corpus_state.generation`。
2. `async def probe_metadata(self, ctx: ReadContext, kep_ids: Sequence[str]) -> tuple[ProbeMetadataRecord, ...]`
   - 调用 `authorized_at` 并校验 `epochs == ctx.epochs`；过滤 `obs.doc_id in kep_ids`，仅投影元数据（不读 `chunks` 正文）。
3. `async def search_children(self, ctx: ReadContext, *, question: str, queries: Sequence[str], symbols: Sequence[str], roles: Sequence[SectionRole], logical_doc_ids: Sequence[str] | None = None) -> tuple[ScoredChild, ...]`
   - 调用 `authorized_at` 并校验 `epochs == ctx.epochs`。
   - 若指定 `logical_doc_ids`，在内存先与 `authorized_at` 返回的 `observations` 求交，重建过滤后的 `PublishedRevisionSet`；若结果为空，直接返回 `()`（零 Milvus/模型调用）。
   - 构造 `StrataScopeFilter(target_commit_ts=ctx.target.commit_ts, section_roles=tuple(roles), logical_doc_ids=tuple(sorted(set(logical_doc_ids))) if logical_doc_ids is not None else None)`，不传 `kep_statuses`（保留已授权草案/失效命中信号供 4A 判定与 `superseded_by` 追踪）。
   - 使用 `RetrievalScopeBuilder.build_strata_scope(...)` 与 `RetrievalFilterCompiler.compile(scope, published)` 编译统一表达式。
   - **Dense + BM25 + 精确大小写标识符匹配**：
     - 对 `queries`（去重保序，至少 1 条）：Dense 用 `DenseRetriever.retrieve(q, ...)`；BM25 用 `BM25Retriever.retrieve(bm25_query, ...)`，其中 `bm25_query` 保留原问题及原样 `symbols`（绝不被重写吞掉）。任一分支 `UNAVAILABLE` → 抛 `DependencyUnavailableError`。
     - 当 `symbols` 非空时，在 PG 仅查当前 `published.pairs` 对应且 `c.chunk_type='TEXT_CHILD'`、`p.section_role = ANY(roles)` 的 `chunks JOIN strata_chunk_provenance`，在 Python 用区分大小写且感知标识符边界的正则匹配（当符号首字符为 `[A-Za-z0-9_]` 加 `(?<![A-Za-z0-9_])`，尾字符为 `[A-Za-z0-9_]` 加 `(?![A-Za-z0-9_])`），按 `(命中不同符号数 DESC, 总命中次数 DESC, chunk_id ASC)` 排序并优先并入词法分支（按 `chunk_id` 去重，保留最高词法排名）。
     - 使用 AtlasRAG `fuse()` 执行 RRF（多 query 时对各 query 的 dense/lexical 排名按 RRF 融合去重）。
     - 若融合候选为空，直接返回 `()`。
   - **`before_rerank` 复核**：开启 fresh PG 事务 `FOR SHARE` 校验 `epochs == ctx.epochs`、`issued_at > min_token_iat` 且所有候选 `(document_id, revision_id)` 仍在授权切面内，否则抛 `McpEpochRevokedError`。
   - **Rerank**：调用 `RerankerService(provider=self.reranker, profile=self._evidence_profile).rerank(pool, original_query=question)`。若 `pool.degraded` 或 `pool.ordering is not CandidateOrdering.RERANKER` → 抛 `DependencyUnavailableError`。
   - **严格丢弃未评分尾部**：仅保留 `candidate.scores.rerank_score is not None` 的子段，联结 `strata_chunk_provenance`（子段 `section_role`）与 `authorized_at` 的 `observation`，输出 `tuple[ScoredChild, ...]`。
4. `async def fetch_parents(self, ctx: ReadContext, refs: Sequence[ParentRef], *, allowed_roles: Sequence[SectionRole]) -> tuple[ParentEvidence, ...]`
   - 若 `refs` 为空返回 `()`；按 `(document_id, revision_id, parent_id)` 去重校验。
   - **`before_parent_expansion` 复核**：fresh PG 事务 `FOR SHARE` 校验 `epochs == ctx.epochs`、`issued_at > min_token_iat`、所有 `ref` 仍在授权切面且 `observation_id` 与当前授权切面一致。
   - 构造 `EvidenceRef(evidence_type=TEXT_PARENT, context_id=ref.parent_id, document_id=ref.document_id, revision_id=ref.revision_id)` 调用 `ParentContextService.expand(...)` 取得完整父段 `raw_content` 并触发 AtlasRAG 原生 `current_revision` 与 chunk header 完整性检查。
   - 批量读取 `strata_chunk_provenance` 的父段行，验证 `chunk_type='parent'`、`blob_sha == obs.blob_sha`、`section_role in allowed_roles`，拼装 `ParentEvidence`（`see_also`/`supersedes`/`superseded_by` 仅保留当前 `authorized_at` 集合中存在的授权切面内 KEP ID，彻底剥离未授权边）。
5. `async def fetch_related(self, ctx: ReadContext, *, source: ParentRef, relation: Literal["see_also", "superseded_by"], question: str, queries: Sequence[str], symbols: Sequence[str], roles: Sequence[SectionRole], rerank_min_score: float, active_only: bool) -> tuple[ParentEvidence, ...]`
   - 先在 PG `authorized_at`（校验 `epochs == ctx.epochs`）中核验 `source` 本身已授权且在切面内，从 `source.observation_id` 读取其原始边：
     - **`relation == "see_also"`**：取 1-hop 目标 KEP ID 集合，先与当前用户授权且在切面内的 KEP 求交（若 `active_only=True`，进一步要求目标通过 `is_active_kep`）；对每个授权目标 KEP（排除 `source` 自身），调用 `search_children(..., logical_doc_ids=authorized_targets)` 过滤 `rerank_score >= rerank_min_score`，对每个目标 KEP 选取最高分父段，经 `fetch_parents` 返回（标 `recall_reason="see_also_1hop"`）。
     - **`relation == "superseded_by"`**：在授权且在切面内的 KEP 图上沿 `superseded_by` BFS/DFS 追踪（维护 `visited` 防环，最大深度上限 5），收集可达的现行替代 KEP（`is_active_kep` 为真，或非 `active_only` 时所有可达授权目标）；对这些授权替代 KEP 调用 `search_children(..., logical_doc_ids=targets)` 选取匹配父段（过滤 `>= rerank_min_score`），经 `fetch_parents` 返回（标 `recall_reason="superseded_by"`）。若沿途任一目标无权或切面外，静默忽略，绝不泄露该目标 ID。
6. `async def revalidate_before_publication(self, ctx: ReadContext, *, dependencies: Sequence[tuple[str, str, str]], publication: AsyncExitStack | None = None, now: float | None = None) -> None`
   - `dependencies` 为所有参与本次响应交付的 `(physical_document_id, physical_revision_id, observation_id)` 集合（包括返回证据、探针记录及关系展开的源节点）。
   - 在 `FOR SHARE` 事务内复查：`principal` 未过期、`epochs == ctx.epochs`、`issued_at > min_token_iat`、`corpus_generation == ctx.corpus_generation`（若发布新观察推进代次则触发重算或拒绝），且 `dependencies` 每一项都在当前 `authorized_at` 集合中精确匹配。
   - 若传入 `publication: AsyncExitStack`，将事务上下文托管进 `publication` 以跨响应发送持锁（供 P1.3 复用）。

### 3.6 `src/strata/pipeline/router.py`

- `RouteDecision(FrozenModel)`: `intent: Literal["active", "history"]`, `rewritten_queries: tuple[Nonblank, ...]`, `expand_1hop: bool`, `router_used: bool`, `router_tokens: int`。
- `LlmRouterClient(Protocol)`: `async def route(self, *, decision_question: str, symbols: tuple[str, ...], file_paths: tuple[str, ...], timeout_sec: float) -> tuple[Mapping[str, Any], int]`（只接收请求三要素，绝不传入任何文档或元数据）。
- `async def route_query(request: QueryDesignContextRequest, config: StrataConfig, *, llm_client: LlmRouterClient | None = None) -> RouteDecision`:
  - `not config.enable_llm_router` 或 `request.mode != "auto"` 或 `llm_client is None` → 确定性短路：
    `intent = "history" if request.mode == "history" else "active"`, `rewritten_queries = (request.decision_question,)`, `expand_1hop = True`, `router_used = False`, `router_tokens = 0`。
  - 开启时在 `asyncio.wait_for(..., timeout=config.llm_timeout_sec)` 内调用并严格校验响应结构（`rewritten_queries` 1–3 条非空串，`intent` 枚举，`expand_1hop` 严格 bool）；超时、异常或非法结构自动回退确定性默认值（`router_used=False`, `router_tokens=0`）。

### 3.7 `src/strata/pipeline/budget.py`

- `TokenCounter(Protocol)`: `def count_tokens(self, text: str) -> int`。
- `QwenLocalTokenCounter`：延迟单例加载本地固定 `QWEN_MODEL_ID` + `QWEN_REVISION`（`local_files_only=True` + 显式 `allow_patterns`），用 `len(tokenizer.encode(text, add_special_tokens=False))` 精确计数。
- `select_parent_candidates(scored_children: Sequence[ScoredChild], *, min_score: float) -> tuple[ParentCandidate, ...]`：
  - 过滤 `child.rerank_score >= min_score`（`0.35` 与 `0.40` 保留，`< 0.35` 丢弃）。
  - 按 `(document_id, revision_id, parent_id)` 分组保留最高分，按 `(-max_score, doc_id, parent_id)` 排序。
- `assemble_atomic_budget(parents: Sequence[RankedParentEvidence], *, token_budget: int, token_counter: TokenCounter, max_parents: int = 3) -> BudgetAssemblyResult`：
  - 返回 `BudgetAssemblyResult(selected: tuple[RankedParentEvidence, ...], first_parent_exceeded: bool, total_tokens: int)`。
  - 遍历已排序、已去重（同 `(D, R, parent_id)` 保留最高分，且 `direct_match` 优先于 `see_also_1hop`）的 `parents`：
    - 第 1 段即 `tokens > token_budget` → 立即返回 `selected=(), first_parent_exceeded=True`（**严禁跳过第 1 段改选第 2 段，严禁截断**）。
    - 第 1 段放得下则选入；后续段若 `used + tokens <= token_budget` 则选入（至多 3 段），否则整段跳过继续检查下一段。

### 3.8 `src/strata/pipeline/verifier.py` & `src/strata/pipeline/service.py`

- **执行顺序（关键：先 4A 分流与关系展开，再原子预算，再可选后置 LLM 复核）**：
  1. 解析 JWT + `open_read_context` → `ReadContext`。
  2. `route_query(...)` → `RouteDecision`。计算 `allow_history_body = (request.mode == "history")`（**4A 铁律**：`mode="auto"` 下无论路由预测何种 `intent`，`allow_history_body` 恒为 `False`！）。
  3. 计算 `allowed_roles = ("normative", "rejected_alternatives") if config.include_alternatives else ("normative",)`。
  4. 调用 `adapter.search_children(...)` 获取全部已评分授权子段；经 `select_parent_candidates(..., min_score=config.rerank_min_score)` 筛出达标父段引用并 `adapter.fetch_parents(...)`。
  5. **4A 分流 + 关系展开**：
     - 若 `not allow_history_body`（`mode in ("auto", "active")`）：
       - 将直接命中父段分为 `active_parents`（`is_active_kep` 为真）与 `non_active_parents`（草案/失效/未来里程碑）。
       - 对所有直接命中父段（含 `replaced` 等非现行父段）若其在 PG 存在 `superseded_by` 边，强制调用 `adapter.fetch_related(..., relation="superseded_by", active_only=True)`，将追查到的授权现行替代父段并入 `active_parents`。
       - **确定性 4A 硬闸门**：若此时 `active_parents` 为空：
         - 若 `non_active_parents` 非空 → 经 `revalidate_before_publication`（依赖为 `non_active_parents` 以防撤权状态泄露）后返回 **`EXPIRED_OR_DRAFT_ONLY`**（`evidences=()`，安全 `missing_decision`）。
         - 若两者均空 → 经 `revalidate_before_publication` 后返回 **`INSUFFICIENT_EVIDENCE`**（`evidences=()`，通用安全 `missing_decision`）。
       - 若 `active_parents` 非空且 `decision.expand_1hop` 为真：对 `active_parents`（按去重后的源文档/父段）调用 `adapter.fetch_related(..., relation="see_also", active_only=True)`，并入 `active_parents`（去重保留 `direct_match`）。
       - 候选集 `eligible = active_parents`。
     - 若 `allow_history_body`（仅显式 `mode == "history"`）：
       - `eligible` 为全部直接命中授权父段；若 `eligible` 为空 → 经最终发布门复核后返回 `INSUFFICIENT_EVIDENCE`。
       - 若 `decision.expand_1hop` 为真，可沿 `see_also`（`active_only=False`）补充授权切面内 1-hop 父段。
  6. **原子预算组装**：对 `eligible` 调用 `assemble_atomic_budget(..., token_budget=config.token_budget, max_parents=3)`。若 `first_parent_exceeded` 或 `not selected` → 经最终发布门复核后返回 `INSUFFICIENT_EVIDENCE`。
  7. **可选后置 LLM 复核**（仅 `config.enable_llm_verifier and llm_verifier is not None and not allow_history_body`）：
     - 仅喂入已过 ACL、已过 4A、已过预算的 `selected` 现行父段。
     - 校验 `kept_parent_ids ⊆ {p.parent_id for p in selected}`（严禁复活任何被剔除或未授权 ID）。
     - `answers_question == False` 或 `kept_parent_ids` 为空 → `INSUFFICIENT_EVIDENCE`。
     - `conflict_detected == True`（须至少 2 个保留父段且有非空 `conflict_summary`）→ `CONFLICT_DETECTED`。
     - 否则保留 `kept_parent_ids` 对应父段 → `OK`。
  8. **最终发布门**：调用 `adapter.revalidate_before_publication(ctx, dependencies=..., publication=publication)`，返回带真实 `latency_ms` 的 `QueryDesignContextResponse`。
  9. **统一异常边界**：任何 `McpAuthenticationError` / `McpAuthorizationError` / `McpScopeDeniedError` / `McpEpochUnavailableError` / `McpEpochRevokedError` / `DependencyUnavailableError` / `AtlasRAGError` / `OSError` 一律 fail-closed 返回 `AUTH_OR_SERVICE_ERROR`（`evidences=()` / `constraints=()`）。

---

## 4. 验证门禁与测试计划

1. **G1 离线单元测试**（Codex 沙箱可直接跑通，不依赖 DB/GPU/网络/HF 缓存）：
   - `tests/test_probe_and_acl.py`：T1 路径前缀边界匹配、双用户隔离、非现行过滤；HS256 JWT 验签/过期/`alg:none`/缺少域/`min_token_iat`；请求 extra 字段防伪造；`before_rerank` / `before_parent_expansion` / `before_publication` 撤权中断 fail-closed；精确大小写标识符匹配边界（大小写、超串、仅靠符号召回、无权命中剔除）。
   - `tests/test_router_and_verifier.py`：`router` 短路/超时/坏 JSON 回退；**4A 铁律**（`mode="auto"` + 路由预测 `history` 仍拦截）；`0.349`/`0.35`/`0.40`/`None` 阈值边界；原子预算（1–3 段、中段超限跳过、首段超限返回 `INSUFFICIENT_EVIDENCE` 无截断）；`see_also` 1-hop 与 `superseded_by` 链（含环检测、无权目标剥离、被取代文档不误判现行）；语义里程碑比较（`v1.9 < v1.10`, `v1.31 <= v1.36 < v1.37`）；mock 后置复核（相关性否决、冲突检测、越权 ID 复活拦截）。
   - 既有 P1.1 离线单测 + `ruff check` + `mypy src` 0 告警。
2. **G2 底座无回归**：预期 P1.2 零修改 `vendor/AtlasRAG`；若无改动，确认 `git -C vendor/AtlasRAG status` clean。
3. **G3 宿主机真实服务 T1–T5 集成测试**（`tests/test_retrieval_integration.py`，由 Orchestrator 在真实 Postgres 17.8 + Milvus 2.6.20 + CUDA Qwen3 + CUDA BGE-reranker-v2-m3 上运行）：
   - **T1**：`probe_design_constraints(["pkg/controller/job/pod_failure_policy.go"])`，甲返回 3329+3939 且零模型/向量调用；乙仅返回 3329 且整份响应 JSON 零 `"3939"`；含 9901 的测试映射中 9901 被版本状态过滤剔除。
   - **T2**：退出码 0 排除规则查询 → `OK`，返回 KEP-3329 `Design Details > JobSpec API` 完整父段（1762 Qwen3 tokens <= 1800），`blob_sha`/`line_start=1354`/`line_end=1535`/`doc_commit_sha` 与冻结原文逐行一致且包含 `L1388–1393`。
   - **T3**：样例二跨模块交互——甲通过 1-hop `see_also` 命中 KEP-3939 `Defaulting and validation`；乙同题不返回 KEP-3939 且零关联/取代元数据泄漏；另含合成 `superseded_by` 测试夹具验证甲追到现行替代、乙得 `EXPIRED_OR_DRAFT_ONLY` 且零替代 ID 泄漏。
   - **T4**：查询 KEP-9901（`preemptionRetryBudget`）——甲在 `active` 与 `auto` 返回 `EXPIRED_OR_DRAFT_ONLY`（`evidences=[]`）；甲在 `history` 返回 `OK` 且完整保留管道表格 + 表后 Note 与 `provisional`/`v1.37`/行号；未授权用户乙在 `active` 与 `history` 均返回 `INSUFFICIENT_EVIDENCE`（不通过状态码暴露草案存在）。
   - **T5**：将 `STRATA_TOKEN_BUDGET` 调低至低于 `JobSpec API`（如 500）→ `INSUFFICIENT_EVIDENCE`（零截断）；无关工程问题经 BGE Rerank `< 0.35` 过滤 → `INSUFFICIENT_EVIDENCE`。
   - **附加实测**：`STRATA_INCLUDE_ALTERNATIVES=false` 过滤 `rejected_alternatives`；单 KEP 撤权后旧 JWT 命中 `min_token_iat` 返回 `AUTH_OR_SERVICE_ERROR`，续签新 JWT 仅返回剩余授权 KEP。

---

## 5. 向 Advisor 征询的重点设计问题（请聚焦架构风险，避免过度设计）

1. **Q1（T3 实测关键发现：`KEP-3329` 第 1547 行原文链接 `../3939-allow-replacement-when-fully-terminated/`）**：
   - 我们在冻结 `KEP-3329/README.md` 的 `### Evaluation`（L1537–1567）第 1547 行实测发现原文包含 ``[`podReplacementPolicy: Failed`](../3939-allow-replacement-when-fully-terminated/)``。
   - 当用户乙（仅授权 KEP-3329，无权 KEP-3939）执行 T3 查询 `podFailurePolicy` 与 `podReplacementPolicy` 交互时，有两种处理策略：
     - **方案 A（文档级标准 ACL）**：严格剥离所有元数据边（`see_also`/`supersedes`/`superseded_by`）且绝不检索/返回 KEP-3939，但**不审查或隐藏**用户乙本身已获授权的 KEP-3329 正文（符合 `v0.3` §7.1 T3 "不返回 3939 且不泄露任何关联/取代元数据"；T1 探针零 `"3939"` 仍 100% 成立）。
     - **方案 B（整段防引用过滤，对应 `atlasrag-recon.md` §10 一句）**：若某已授权父段的正文匹配到该文档被剥离的未授权关联 KEP 编号（如 `../3939-` / `KEP-3939`），则整段排除该父段（不改写原文），使乙的 T3 整份 JSON 响应也不含 `"3939"` 字符串，但代价是乙查询 KEP-3329 `### Evaluation` 时也会丢失该节。
   - 请建议 M1 应采用方案 A 还是方案 B（以及对应 T3 断言口径）。
2. **Q2（`kep_status == "implemented"` 但 `superseded_by` 非空时的 4A 语义）**：
   - 若某观察的 `kep_status == "implemented"` 且里程碑 `<= target_version`，但 `kep.yaml` 声明了非空 `superseded_by`，在 `active`/`auto` 模式下，该原父段本身应视为已失效（仅展示追查到的现行替代，追不到则进 4A `EXPIRED_OR_DRAFT_ONLY`），还是与替代并存？
3. **Q3（`superseded_by` 与 `see_also` 展开时的分数门槛与排序优先级）**：
   - `fetch_related` 对目标 KEP 做限定范围检索+rerank 时，统一要求 `rerank_score >= STRATA_RERANK_MIN_SCORE (0.35)` 是否合理？当 `KEP-3329`（direct）与 `KEP-3939`（`see_also_1hop`）同时进入预算组装时，按 `rerank_score` 降序排列即可，还是需要为 T3 跨 KEP 场景考虑其他去重/排序细节？
4. **Q4（`corpus_generation` 在 `revalidate_before_publication` 中的语义与 `file_paths` 在 `query_design_context` 中的角色）**：
   - 在最终发布门中，除检查 `epochs`、`min_token_iat` 与 `dependencies` 授权外，检查 `corpus_generation == ctx.corpus_generation` 是否过于严格（例如无关 KEP 入库导致在途查询误报 `AUTH_OR_SERVICE_ERROR`）？还是只应检查 `epochs` + `dependencies` 的精确授权与观察不变性？
   - `query_design_context` 中 `file_paths` 在 M1（`STRATA_ENABLE_LLM_ROUTER=false`）不作为 `probe_map` 硬过滤（防止未映射路径漏召回），仅作入参校验与路由上下文，是否合理？
5. **Q5（整体查漏补缺）**：请检视 §3 各模块接口、错误映射、并发与状态一致性是否存在漏洞，同时指出哪些地方可以更简洁。
