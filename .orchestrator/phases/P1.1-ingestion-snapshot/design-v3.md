# P1.1 设计稿（定稿 v3 / final）— 语料快照、KEP 解析与单库入库

- 所属：阶段 1（M1 最小闭环）· 子阶段 P1.1
- 权威上位文档：`docs/strata_design_v0_3.md`（v0.3 §2–§3、§5.2）与 `docs/atlasrag-recon.md`（P1.0 勘察定稿；其中单 KEP 撤权后的 JWT 续签口径以本文 §3.5.4 的真实 PG 触发器裁定为准）
- 执行协议：`.orchestrator/PROTOCOL.md`（Codex 全程离线；依赖已预装于 `.venv`；连不上本机服务的 `integration` 测试由 Orchestrator 代跑）
- 定稿变更记录（吸收 `advisor-r1.md` 9 条 + `advisor-r2.md` 8 条建议，全部收敛）：
  - **R2-01 (P0)**：初始化幂等写入 `strata_corpus_state(id=1)` 并在首个物理写前调用 `ensure_domain("strata-sig-apps")`；明确沿用 vendor 迁移 `20261207_0003` 的真实触发器语义（单 KEP 撤权自动推进 `domain_epoch` 与 `min_token_iat`，旧 JWT 被拒需续签，`iat > min_token_iat` 新 JWT 仍可读同域其余授权 KEP；仅逻辑 ACL 变更无已发布物理行时显式 `bump_epochs`）。
  - **R2-02 (P0)**：M1 采用最简固定域/密级策略——`strata_kep_acl` 首次建行后锁定 `(domain_id="strata-sig-apps", classification_rank=0)`，`set_kep_acl` 仅变更 `acl_principals`；若对已有物理版本的逻辑 KEP 请求修改 `domain_id` 或 `classification_rank`，直接显式拒绝且 PG/Milvus 均保持原值（消除顶层标量漂移与动态迁移复杂度）。
  - **R2-03 (P0)**：采用独立于 vendor build 锁键的 Postgres **session advisory lock** 贯穿同一物理 `D` 的步骤 1–3（实际数据写事务保持短事务，连接池为持锁会话预留容量）；获锁后重读 PG 已提交外包，候选期望仅合并已发布观察与本次待发布观察，先处理同 `D` 未完成意图再发布。
  - **R2-04 (P0)**：校正真实类名 `DocumentBuildRunner`（`application/document_build.py:131`）与写入点 `services/indexing/candidate.py:79–101` / `services/indexing/records.py:50,86`；在 `prepare` 建新物理行时或其后、首次索引前写入权威域/密级（空主体）；让 `DocumentRecoveryService`（`services/sync/recovery.py:97,184`）在 Strata 装配下复用同一 `chunk_builder` 与投影提供器；仅 `READY` 且 `current == expected_R` 才进入步骤 3。
  - **R2-05 (P0)**：在 `strata_content_versions` 建复合唯一约束，令 `strata_observations` 通过 `(physical_document_id, physical_revision_id, doc_id, kep_id, file_path, blob_sha, kep_status)`、`strata_chunk_provenance` 通过 `(physical_document_id, physical_revision_id, blob_sha)` 建立复合外键，从数据库层根除跨 KEP 错绑与 blob 漂移；约束 `UNIQUE (snapshot_id, doc_id)` 并保存不可变 `declared_valid_to_ts` 校验重复导入。
  - **R2-06 (P1)**：任何外部写前先核对冻结身份——同一观察已发布且不可变清单字段一致时，**无论是否已关闭**一律幂等复用；仅当较新可信快照替代同一逻辑 KEP 开放观察（`closed_at_ts IS NULL` 且 `new.valid_from_ts > old.valid_from_ts`）时同事务关闭前任，其余重叠原子拒绝；关闭后在前任 `D` 的 advisory lock 下收紧并核验前任外包。
  - **R2-07 (P1)**：`StrataScopeFilter.target_commit_ts: int` 设为必填并固定收窄为 `TEXT_CHILD`（移除可空与布尔开关）；统一由单一内部入口 `build_strata_scope(...)` 构造带必填域/密级与 `strata_filter` 的 `ResolvedRetrievalScope`，调用方必传显式 `PublishedRevisionSet`（缺参或冲突抛 `InvariantViolationError`，空集合/空元组短路且断言 `snapshot.load`/dense/BM25 调用均为 0）。
  - **R2-08 (P1)**：恢复 G1 对 `Alternatives` 角色、非白名单 H2 零入库的显式断言；G2/G3 强制包含原生 `TABLE` 序列化/共存回归；G3.4 在原地扩区前后逐 child 比对 `dense_vector`、`content`、`sparse_text` 及非目标标量并断言 `embed_calls == 0`；校正 `ElementType.PARAGRAPH`、`retrieval_role`、`chunking_strategy` 与 KEP-3329 `L1388–1393` 子段覆盖表述。

---

## 1. 目标与范围边界

打通**冻结 KEP 快照 → 章节过滤与父子段切分 → `vendor/AtlasRAG` 最小扩展（路径 A）→ Postgres 侧表 + Milvus 向量入库、核验、恢复与双路前置过滤**的完整离线写入链路，为 P1.2 检索管线与 P1.3 MCP 服务提供可核验、幂等、支持时间切面、状态演进与权威 ACL 的持久化语料库。

**明确不做**：
- 不实现 P1.2 的 `probe.py`、`router.py`、`budget.py`、`verifier.py`、`auth.py` 或上层检索编排逻辑（但 vendor 内部 `StrataScopeFilter` → `scope.py` → 双路检索接线在 P1.1 同步补齐并端到端测通）。
- 不实现 P1.3 的 `mcp_server.py`、`StrataEvidenceCacheStore` 或生产 `deploy/docker-compose.yml`。

---

## 2. Orchestrator 已准备好的前置资源（Codex 禁止联网）

| 资源 | 路径 / 坐标 | 已核实事实 |
|---|---|---|
| 冻结快照清单 | `data/snapshots/manifest.json` | `snapshot_id="m1-3dec25b3d2f6"`，`doc_commit_sha="3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994"`（ts `1776865793`）；默认目标代码 `v1.36.0`（`ecf6decece6a6de25a57aad9ba90b6ce580f6f78`，ts `1776865911`） |
| 冻结 KEP 原文 | `data/snapshots/raw/3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994/keps/sig-apps/` | 3 篇完整 `kep.yaml` + `README.md`：<br>• `KEP-3329`：`blob_sha=03043b6dc8b2baa2d1a0464c769c73c013fbb82e`（2521 行，`### JobSpec API` 闭区间 `L1354–1535`，含 L1388–1393 退出码 0 排除条款），`valid_from_ts=1725865470`<br>• `KEP-3939`：`blob_sha=bd697b3312bd0afc5506a1e563815c571b6a7d21`（1114 行，`#### Defaulting and validation` 闭区间 `L400–408`，含 L402–405 交互条款），`valid_from_ts=1759165347`<br>• `KEP-9901`（`synthetic: true`）：`status=provisional`、`stage=alpha`、`latest-milestone=v1.37`，`valid_from_ts=1750000000`（`### Preemption Retry Matrix` 闭区间 `L15–25`，含 Markdown 管道表 + 表后 Note 及全部 4 类黑名单章节） |
| 本地基础设施 | Orchestrator 独立 Compose（项目 `strata`，已健康运行） | Postgres `postgresql://strata:strata_local_dev@127.0.0.1:15432/strata`（Alembic 已至 `20261207_0003`）、Redis `redis://127.0.0.1:16379/0`、Milvus `http://127.0.0.1:29530` |
| 本地模型缓存 | `~/.cache/huggingface/hub` | `Qwen/Qwen3-Embedding-0.6B@97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3`（1024 维）、`BAAI/bge-reranker-v2-m3@953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e` |

---

## 3. 核心设计规格

### 3.1 `vendor/AtlasRAG` 最小扩展（分支 `strata/m1`，零回归）

严格执行 P1.0 勘察定稿的**路径 A（复用 `atlas_chunks` v2 ACL schema 的 `structured_metadata` JSON）**，仅做以下最小且完备的扩展：

1. **自定义 parser、可选 `chunk_builder`、初始安全元数据、恢复接线与 Part I 指纹绑定**：
   - 在 `services/indexing/build.py` 的 `BuildResources` 增加可选字段：
     - `chunk_builder: Callable[[DocumentContainer, ChunkingProfile], tuple[ChunkRecord, ...]] | None = None`（沿用 `build_chunks(document, profile)` 调用形状，`document` 已携带 `revision_id`）；默认 `None` 时 100% 沿用原 `build_chunks`。
     - 可选 `strata_metadata_provider: StrataMetadataProvider | None = None`（见下条）。
   - **新物理行初始域/密级设置（落实 R2-04）**：在 `DocumentBuildRunner`（`application/document_build.py:131,168`）的 `prepare` 创建新物理行时或其后、首次索引前，支持设置受控初始 `(domain_id, classification_rank)`（`acl_principals` 强制保持空 `()` = 默认拒绝；未配置时 100% 沿用默认 `default_restricted` / `3` / `()`）。
   - **恢复路径一致性（落实 R2-04）**：`DocumentRecoveryService`（`services/sync/recovery.py:97–103,184–195`）同样接受可选 `chunk_builder` 与 `strata_metadata_provider`（默认 `None` 保持原行为），确保 Strata 装配下从 `PARSED` 中断恢复时使用完全一致的切分器、指纹与期望投影，不回落到裸 `build_chunks`。
   - **指纹绑定**：在 `config/fingerprint.py`（及对应配置对象）增加可选自定义扩展版本字典/元组（默认空时，原 Part I `pipeline_fingerprint` 与既有值**逐字一致**），由 Strata 传入固定行为版本常量（`strata_parser_version`、`strata_chunker_version`、`strata_projection_format_version`）。**严禁将 `valid_from_ts` / `valid_to_ts`、ACL 主体或 `snapshot_id` 混入构建指纹**。构建、独立核验、恢复与 `current` 修复共用同一配置；若某物理 `D` 的预期 `R` 因规则版本升级变化而已有已发布观察指向旧 `R`，M1 拒绝隐式覆盖 `current` 并报错提示需显式重建。
   - 调用自定义回调后仍完整执行原 `validate_parsed_document` → `validate_chunk_set` → `persist_chunked` → `index` → `verify` → `publish`。

2. **`IndexStructuredMetadataV1` 路径 A 投影、全链路核验与原地扩区更新**：
   - 定义窄类型不可变模型 `StrataMetadataProjection`：`doc_id: str`、`kep_status: str`、`section_role: Literal["normative", "rejected_alternatives"]`、`valid_from_ts: int`、`valid_to_ts: int`（校验 `valid_from_ts < valid_to_ts` 及非空字段）。
   - 在真实元数据类 `IndexStructuredMetadataV1`（`domain/indexing/models.py:125–131`）增加可选字段 `strata: StrataMetadataProjection | None = None`。序列化规则：**仅当 `strata is None` 时省略 `"strata"` 键**，完整保留原有的 `section_path`、`provenance`、`source_anchor`（含原有 `null` 值）字节级不变，确保所有普通文本与原生 `TABLE` 行零变化。
   - 定义统一的 `StrataMetadataProvider` Protocol（按 `(document_id, revision_id, chunk_ids)` 及状态模式——候选态 vs 已发布态——从 PG 持久化事实派生 `dict[str, StrataMetadataProjection]`）：
     - 注入到真实写入与投影路径：`services/indexing/candidate.py:79–101` → `services/indexing/records.py:50,86`（`build_expected_projection` 等）、候选核验与发布复查（`services/indexing/verification.py`）、全库核验（`services/sync/verification.py`）、`current` 修复（`services/sync/current_repair.py`）与构建恢复（`services/sync/recovery.py`）。
     - 提供器为 `None` 时行为 100% 不变；核验方始终从 PG 持久化事实独立重算期望投影（普通文本与原生 `TABLE` 无 `strata` 键，KEP 行带精确 `strata` 键），逐行比对 Milvus 实际读回。
   - **在线原地更新投影（用于外包区间扩区或收紧，绝不删除旧向量）**：在 `MilvusIndexProvider` 新增窄方法（如 `upsert_structured_metadata_in_place`）：按目标 child 主键读取既有完整行（含 `dense_vector`、`content`、`sparse_text`、`domain_id`、`classification_rank` 等全部非目标字段），仅替换 `structured_metadata` JSON 后原子 `upsert`，随后以 Strong 一致性回读全部预期 `chunk_id` 并与期望投影逐条核验。

3. **内部专用 `StrataScopeFilter`（不改公共 `QueryFilters` / 企业 MCP Schema，落实 R2-07）**：
   - **保持 `domain/requests.py` 公共 `QueryFilters` 与企业 MCP `search_domain_docs` 工具 schema 零变化**。
   - 新增内部窄类型模型 `StrataScopeFilter`：
     - `target_commit_ts: int`（**必填**，不允许 `None`）
     - `section_roles: tuple[Literal["normative", "rejected_alternatives"], ...] | None = None`
     - `logical_doc_ids: tuple[str, ...] | None = None`
     - `kep_statuses: tuple[str, ...] | None = None`
   - 在 `ResolvedRetrievalScope` 增加 `strata_filter: StrataScopeFilter | None = None`。当 `strata_filter` 非空时，`ResolvedRetrievalScope` 强制校验 `authorized_domains is not None`、`classification_ceiling is not None` 且 `chunk_types == (ChunkType.TEXT_CHILD,)`（固定仅检索 `TEXT_CHILD`，排除 `TABLE`）。
   - 提供**唯一内部构造入口**（如 `RetrievalScopeBuilder.build_strata_scope(...)`）生成带 `strata_filter`、可信 `authorized_domains`、`classification_ceiling` 与固定 `(ChunkType.TEXT_CHILD,)` 的 `ResolvedRetrievalScope`。
   - `RetrievalFilterCompiler.compile` 在 `scope.strata_filter` 非空时：
     - 任意集合字段显式传入空元组 `()` 时，立即短路返回 `CompiledRetrievalFilter("", True, 0)`；
     - 非空字段按现有安全字面量编码合取编译：
       - `structured_metadata["strata"]["valid_from_ts"] <= <int> and structured_metadata["strata"]["valid_to_ts"] > <int>`
       - `structured_metadata["strata"]["section_role"] in [...]`
       - `structured_metadata["strata"]["doc_id"] in [...]`
       - `structured_metadata["strata"]["kep_status"] in [...]`
     - `strata_filter is None` 时输出与原实现逐字一致。
   - 混合检索入口（`services/local_evidence/retrieval.py`）支持显式传入该 `ResolvedRetrievalScope` 与调用方 PG 预选的 `PublishedRevisionSet`：
     - 当传入带 `strata_filter` 的 scope 时，**必须显式传入 `published`（禁止 `published=None` 自动加载全局快照）**，且不允许同时传入与 scope 冲突的散装授权参数（缺参或冲突立即抛出 `InvariantViolationError`，`snapshot.load` / dense / BM25 调用均为 0）；
     - `published.revisions` 为空或编译结果 `empty_scope=True` 时立即短路返回空结果（`snapshot.load` / dense / BM25 调用均为 0）；
     - 非空时将同一编译表达式同时下发给 dense 与 BM25 两个分支。

### 3.2 数据模型与清单校验（`src/strata/models.py`）

- 落实 v0.3 §3.2 的 `ChunkMetadata`（Pydantic v2 `BaseModel`，`extra="forbid"`）：
  `doc_id`, `kep_id`, `repo`, `doc_commit_sha`, `file_path`, `blob_sha`, `section_path`, `section_role`, `line_start`, `line_end`, `parent_id`, `chunk_type`, `kep_status`, `stage`, `latest_milestone`, `see_also`, `supersedes`, `superseded_by`, `valid_from_ts`, `valid_to_ts`, `acl_principals`。
- 定义快照与解析领域模型：`FrozenTargetCode`、`FrozenDocumentEntry`、`FrozenSnapshotManifest`、`ParsedKepMetadata`、`ParsedChild`、`ParsedSection`、`ParsedKepDocument`、`IngestDocReport`、`IngestSnapshotResult`。
- **强一致性校验（fail closed）**：
  - 校验 `README.md` 与 `kep.yaml` 路径均严格解析位于快照 `raw_root` 目录之内；
  - 双文件均计算 `git blob SHA-1` 并与 `manifest.json` 的 `blob_sha`、`kep_yaml_blob_sha` 逐字节核对；
  - 校验 `manifest.kep_id == str(kep_yaml["kep-number"])` 且 `manifest.doc_id == f"KEP-{kep_id}"`；
  - 校验 `valid_from_ts < valid_to_ts`。
- **关系 ID 归一化**：将 `kep.yaml` 中 `see-also`、`replaces`（→ `supersedes`）、`superseded-by`（→ `superseded_by`）的 `/keps/<sig>/<digits>-...`、`KEP-<digits>` 或纯数字统一归一化为 `"KEP-<digits>"`，去重保序。

### 3.3 KEP 解析与父子段切分（`src/strata/ingestion/kep_parser.py`）

1. **标题树解析与黑名单优先**：
   - 按物理行 `1..N` 扫描（忽略围栏代码块 ```` ``` ```` / `~~~` 内部 `#` 行）。
   - 标题匹配归一化（仅用于白/黑名单判定，保留原展示文本）：去首尾空白、去尾部 `(Optional)`（大小写不敏感）、压缩空白。
   - **黑名单优先（任意标题层级生效，整棵子树剔除并输出被排除的 1-based 闭行区间列表供测试校验）**：
     `Test Plan`、`Graduation Criteria`、`Implementation History`、`Infrastructure Needed`。
   - **顶级 H2 白名单**：
     - `Summary`、`Proposal`、`Design Details` → `section_role = "normative"`
     - `Alternatives` → `section_role = "rejected_alternatives"`
     - 其余顶级 H2（如 `Release Signoff Checklist`、`Motivation`、`Production Readiness Review Questionnaire`、`Drawbacks`）及 H1 头部目录全部排除。
2. **父段边界（H2–H4 语义小节，H5/H6 保留于所属 H4）**：
   - 父段边界仅在 H2、H3、H4 处切分；准入 H4 下的 H5/H6 标题与正文留在同一 H4 父段内。
   - 无准入子标题的 H2/H3/H4 自身构成一个父段；有准入子标题的 H2/H3 在首个子标题前若有非空正文，该导语构成一个父段；纯标题+空行导语（如 KEP-3329 `## Alternatives`）不生成空父段。
   - `section_path` 用 `" > "` 拼接从准入 H2 到当前标题的原文本。
   - 去除父段尾部纯空行后锁定 1-based 闭区间 `[line_start, line_end]`，父段文本严格等于 `"\n".join(raw_lines[line_start - 1 : line_end])`，原样保留 Markdown 管道表格、分隔行、空行、围栏代码与表后 Note。
3. **子段切分与 AtlasRAG 真实校验器对齐**：
   - 每个准入父段映射为 `DocumentContainer` 中的单个 `ElementType.PARAGRAPH` 元素（绝不生成 `TABLE` 元素）。
   - 父段构建为 `ChunkRecord`（`chunk_type=TEXT_PARENT`、`retrieval_role=CONTEXT_ONLY`、`chunking_strategy=STRUCTURE`）；其下按原文顺序紧跟连续覆盖、无空洞的 `TEXT_CHILD`（`retrieval_role=RETRIEVABLE`、`chunking_strategy=RECURSIVE`）：
     - 正文按空行切自然段（连续 Markdown 管道表块保留完整不拆行）；
     - 围栏代码块内部亦按空行切块（KEP-3329 `### JobSpec API` 中 L1388–1400 含退出码 0 排除条款 L1388–1393 落入独立高信噪比 child）；
     - 段间分隔换行（`\n\n` 等）统一归并到相邻前一段尾部（最后一个 child 到父段末尾无遗漏），使所有 child 的半开字符偏移 `[start_char, end_char)` 严格连续覆盖整个父段文本，满足 `validate_parsed_document`、`validate_chunk_set` 与 `map_chunks_from_stored(map_chunks_to_stored(...))` 往返相等；每个 child 记录精确 1-based `[line_start, line_end]`（不含尾部仅用于覆盖偏移的纯空行）。

### 3.4 Strata Postgres 侧表（`src/strata/ingestion/schema.py`）

使用幂等 DDL（`apply_strata_schema(conn)`），不修改 AtlasRAG Alembic 链 `20261207_0003`，并在初始化时幂等插入 `strata_corpus_state(id=1, generation=1)` 单例行与确保默认域行存在（通过 vendor `ensure_domain("strata-sig-apps")`）：

1. **`strata_corpus_state`（单行语料代次计数器）**：
   - `id SMALLINT PRIMARY KEY CHECK (id = 1)`
   - `generation BIGINT NOT NULL DEFAULT 1`
   - `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
   - 初始化幂等 `INSERT ... VALUES (1, 1) ON CONFLICT (id) DO NOTHING`。仅在实际可见观察集合变化时同事务递增；纯重放不递增。
2. **`strata_kep_acl`（逻辑 KEP 唯一权威 ACL，M1 固定域/密级）**：
   - `doc_id TEXT PRIMARY KEY`
   - `domain_id TEXT NOT NULL DEFAULT 'strata-sig-apps'`
   - `classification_rank SMALLINT NOT NULL DEFAULT 0`
   - `acl_principals TEXT[] NOT NULL DEFAULT '{}'`（默认空数组 = 默认拒绝）
   - `acl_version BIGINT NOT NULL DEFAULT 1`
   - `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
3. **`strata_content_versions`（内容状态版本去重键 → 物理文档权威映射）**：
   - `file_path TEXT NOT NULL`
   - `blob_sha TEXT NOT NULL`
   - `kep_status TEXT NOT NULL`
   - `doc_id TEXT NOT NULL`
   - `kep_id TEXT NOT NULL`
   - `physical_document_id TEXT NOT NULL UNIQUE`
   - `physical_revision_id TEXT NOT NULL`
   - `pipeline_fingerprint TEXT NOT NULL`
   - `envelope_valid_from_ts BIGINT NOT NULL`
   - `envelope_valid_to_ts BIGINT NOT NULL`
   - `state TEXT NOT NULL DEFAULT 'STAGING'`（`'STAGING' | 'READY'`）
   - `PRIMARY KEY (file_path, blob_sha, kep_status)`
   - 复合唯一约束（供外键强制防跨 KEP 错绑与 blob 漂移，落实 R2-05）：
     - `UNIQUE (physical_document_id, physical_revision_id)`
     - `UNIQUE (physical_document_id, physical_revision_id, doc_id, kep_id, file_path, blob_sha, kep_status)`
     - `UNIQUE (physical_document_id, physical_revision_id, blob_sha)`
   - `CHECK (envelope_valid_from_ts < envelope_valid_to_ts)`
4. **`strata_observations`（冻结观察与精确时间区间）**：
   - `observation_id TEXT PRIMARY KEY`（稳定冻结身份哈希：由 `(snapshot_id, doc_id, file_path, blob_sha, kep_yaml_blob_sha, kep_status, valid_from_ts, declared_valid_to_ts)` 派生）
   - `snapshot_id TEXT NOT NULL`
   - `doc_id TEXT NOT NULL`
   - `kep_id TEXT NOT NULL`
   - `repo TEXT NOT NULL`
   - `doc_commit_sha TEXT NOT NULL`
   - `file_path TEXT NOT NULL`
   - `blob_sha TEXT NOT NULL`
   - `kep_yaml_blob_sha TEXT NOT NULL`
   - `kep_status TEXT NOT NULL`
   - `title TEXT NOT NULL`
   - `stage TEXT NOT NULL`
   - `latest_milestone TEXT NOT NULL`
   - `see_also TEXT[] NOT NULL`
   - `supersedes TEXT[] NOT NULL`
   - `superseded_by TEXT[] NOT NULL`
   - `synthetic BOOLEAN NOT NULL DEFAULT FALSE`
   - `valid_from_ts BIGINT NOT NULL`
   - `declared_valid_to_ts BIGINT NOT NULL`（清单原声明的不可变截止）
   - `valid_to_ts BIGINT NOT NULL`（当前有效截止，可被后继收窄关闭）
   - `closed_at_ts BIGINT`（非空表示已被明确后继关闭）
   - `physical_document_id TEXT NOT NULL`
   - `physical_revision_id TEXT NOT NULL`
   - `published BOOLEAN NOT NULL DEFAULT FALSE`
   - `CHECK (valid_from_ts < valid_to_ts AND valid_to_ts <= declared_valid_to_ts)`
   - 复合外键：`FOREIGN KEY (physical_document_id, physical_revision_id, doc_id, kep_id, file_path, blob_sha, kep_status) REFERENCES strata_content_versions (physical_document_id, physical_revision_id, doc_id, kep_id, file_path, blob_sha, kep_status)`
   - 唯一与索引：`UNIQUE (snapshot_id, doc_id)`（M1 每份冻结快照内每篇 KEP 至多一条）、索引 `(doc_id, valid_from_ts, valid_to_ts)`
5. **`strata_chunk_provenance`（段级不可变行号/blob/角色溯源）**：
   - `physical_document_id TEXT NOT NULL`
   - `physical_revision_id TEXT NOT NULL`
   - `chunk_id TEXT NOT NULL`
   - `parent_id TEXT`
   - `chunk_type TEXT NOT NULL`（`'parent' | 'child'`）
   - `section_path TEXT NOT NULL`
   - `section_role TEXT NOT NULL`
   - `blob_sha TEXT NOT NULL`
   - `line_start INT NOT NULL`
   - `line_end INT NOT NULL`
   - `PRIMARY KEY (physical_document_id, physical_revision_id, chunk_id)`
   - 复合外键：`FOREIGN KEY (physical_document_id, physical_revision_id, blob_sha) REFERENCES strata_content_versions (physical_document_id, physical_revision_id, blob_sha)`

### 3.5 单库去重入库、串行恢复、区间演进与权威 ACL（`src/strata/adapters/atlasrag_adapter.py` + `src/strata/ingestion/ingest_snapshot.py`）

1. **物理路径物化**：
   - 在 `data/snapshots/materialized/` 下按 `(file_path, blob_sha, kep_status)` 确定性写入 `objects/<sha256(file_path|blob_sha|kep_status)>/README.md`（原文件字节），供 AtlasRAG `SourceFile` 校验并派生独立物理 `D` / `R`。外部溯源一律输出原始 `file_path`。
2. **启动/初始化前域准备（落实 R2-01）**：
   - 入库或 ACL 操作前确保 `apply_strata_schema(conn)` 与 `ensure_domain(domain_id)` 已执行（使 `domain_security_state` 存在目标域行，避免 PG 触发器 `20261207_0003` 抛 SQLSTATE `23514`）。
3. **贯穿步骤 1–3 的同 D 写锁与幂等/中断恢复协议（落实 R2-03、R2-04、R2-06）**：
   - **前置快速冻结身份核对**：在发起任何外部构建/索引写入前，先查 `strata_observations` 是否已存在 `(snapshot_id, doc_id)`：
     - 若已存在且 `published=TRUE`：逐项核对不可变清单字段（`observation_id`、`file_path`、`blob_sha`、`kep_yaml_blob_sha`、`doc_commit_sha`、`kep_status`、`title`、`stage`、`latest_milestone`、`see_also`、`supersedes`、`superseded_by`、`valid_from_ts`、`declared_valid_to_ts`）——全部一致则**无论该观察当前是否已关闭，立即幂等复用返回**（`embed_calls=0`、`index_write_calls=0`、`generation` 不变）；任一字段冲突立即拒绝报错。
     - 若已存在且 `published=FALSE`：若字段冲突则拒绝，一致则作为未完成意图继续恢复。
   - **获取同 D 写锁**：在专用 PG 连接上获取独立于 vendor build 锁键的 **session advisory lock**（例如固定 64-bit 命名空间哈希 `strata_doc_write:<physical_document_id>`），贯穿步骤 1–3，退出时 `finally` 释放（连接池为持锁连接预留余量；所有数据修改均在独立短事务内提交）。
   - **步骤 1（短事务：登记不可见意图与段溯源）**：
     - 幂等建行 `strata_kep_acl(doc_id)`（`ON CONFLICT (doc_id) DO NOTHING`，默认 `strata-sig-apps` / `0` / `{}`）并读取其不可变 `(domain_id, classification_rank)`；
     - 获锁后重读 `strata_content_versions` 已提交状态与已发布观察的真实外包；若存在同 `D` 其他失败遗留的 `published=FALSE` 意图，显式清理或按明确规则隔离，**绝不把其他失败意图一并发布**；
     - 登记/复用 `strata_content_versions`（新行 `state='STAGING'`）、插入当前待发布观察（`published=FALSE`）及持久化该 `(D, R)` 的 `strata_chunk_provenance`（供核验器独立派生期望投影）。
   - **步骤 2（长耗时构建/原地投影置于短事务外）**：
     - 若 `documents.current_revision_id` 尚非预期 `R`：
       - 若 `current_revision_id` 非空且存在指向旧 `R` 的已发布观察 → 拒绝隐式覆盖并抛显式重建异常；
       - 否则调用 `DocumentBuildRunner`（注入 Strata KEP parser、`chunk_builder`、初始 `(domain_id, classification_rank)`（空主体）、`StrataMetadataProvider` 候选态投影提供器——候选外包仅合并本 `D` 已发布观察与当前待发布观察的并集）；
       - 若从 `PARSED` 中断恢复，经同一 Strata 装配的 `DocumentRecoveryService`（或 Strata 托管构建路径）恢复；
       - **仅当构建结果 `READY` 且 PG `documents.current_revision_id == expected_R` 才进入步骤 3**；返回 `FAILED` / `SOURCE_MUTATED` 等非 `READY` 状态时中止，观察保持 `published=FALSE` 不可见。
     - 若 `documents.current_revision_id == expected_R`（含扩区或 vendor 已发布后的中断恢复）：
       - 跳过 embed 与整文档重建（`embed_calls == 0`）；
       - 按 PG 已提交已发布观察与当前待发布观察计算精确目标外包区间 `[target_from, target_to)`；
       - 若目标外包宽于已记录外包（或处于扩区中断恢复态，即使 Milvus 已部分变宽）：调用 `MilvusIndexProvider` 的**原地 JSON 投影更新**（保留原 `dense_vector`、`content`、`sparse_text` 等全部字段），随后以 Strong 一致性回读全部预期 `chunk_id` 并与期望投影逐条核验。
   - **步骤 3（短 PG 发布事务：逻辑锁、非重叠校验、同步 ACL 与发布）**：
     - `SELECT ... FOR UPDATE` 锁定 `strata_kep_acl(doc_id)` 与 `strata_content_versions`，重读当前 `(domain_id, classification_rank, acl_principals, acl_version)`；
     - **非重叠与明确后继关闭（落实 R2-06）**：在逻辑行锁下检查同一 `doc_id` 已有 `published=TRUE` 观察：
       - 仅当新观察来自较新可信快照、存在唯一开放前任（`closed_at_ts IS NULL`、`valid_to_ts == 253402300799` 且 `old.valid_from_ts < new.valid_from_ts`）且不与其他任何已发布观察重叠时，在同一事务内将前任 `valid_to_ts = new.valid_from_ts`、`closed_at_ts = new.valid_from_ts`；
       - 其他任何区间相交（如 `[10, 30)` 遇到 `[20, 25)`）原子回滚拒绝，`generation` 不变。
     - 通过 vendor 专用安全元数据更新接口（`repositories/postgres/documents.py:169`）将最新 `(domain_id, classification_rank, acl_principals)` 同步写入本物理文档行（权威行空主体则物理行保持空主体=默认拒绝）；
     - 更新 `strata_content_versions`（`state='READY'`、新外包区间）并将当前 `strata_observations.published = TRUE`，同事务递增 `strata_corpus_state.generation` 后提交。
     - 若步骤 3 关闭了属于另一物理文档 `D_prev` 的前任观察：释放本事务后，获取 `D_prev` 的 advisory lock，按 `D_prev` 剩余已发布观察原地收紧并 Strong 核验 `D_prev` 的 Milvus 外包区间（若此步前中断，PG 精确区间仍阻断旧尾部，后续核验/恢复可收敛）。
4. **权威 ACL 控制、撤权与真实触发器契约（落实 R2-01、R2-02）**：
   - 提供 `set_kep_acl(doc_id, acl_principals, *, domain_id=None, classification_rank=None)`：
     - 在同一 PG UoW 内幂等建行并 `SELECT FOR UPDATE` 锁定 `strata_kep_acl(doc_id)`；
     - **固定域/密级守卫（R2-02）**：若该逻辑 KEP 已有任意 `strata_content_versions` 行，且请求传入的 `domain_id` 或 `classification_rank` 与当前记录不同，立即抛出 `ValueError` 回滚，PG 与 Milvus 均保持原值；
     - 更新逻辑 `acl_principals` 并递增 `acl_version`；
     - 查询该 `doc_id` 下全部已发布物理行（`state='READY'` 且存在 `published=TRUE` 观察），逐条调用 vendor 专用安全元数据更新接口同步 `acl_principals`（未发布物理行保持空主体）；
     - **真实触发器口径（R2-01）**：同步已发布物理行时，AtlasRAG 的 `atlasrag_document_epoch` 触发器会自动推进 `domain_epoch`，并在发生主体缩减时自动将 `min_token_iat` 推进至当前 Unix 秒；若本次逻辑 ACL 变更没有已发布物理行触发该触发器，则显式调用 `bump_epochs` 推进目标域 `domain_epoch`。
     - **对齐 P1.0–P1.3 的 JWT 续签口径**：遵循 AtlasRAG 原生 fail-closed 契约——单 KEP 撤权推进同域 `min_token_iat` 后，签发时间 `iat <= min_token_iat` 的旧 JWT 被明确拒绝（`Token grants require renewal`，绝不绕过水位检查）；在水位之后签发（`iat > min_token_iat`）的同用户新 JWT 立即恢复读取该域内仍获授权的其余 KEP，且旧缓存因 `domain_epoch` 推进与 PG 复核同步失效。
5. **CLI 与子集过滤**：
   - 提供 `python -m strata.ingestion.ingest_snapshot --manifest data/snapshots/manifest.json`，支持 `STRATA_KEP_SUBSET` 环境变量过滤。

---

## 4. 验收标准（Gate）

- **G1（KEP 解析与契约单元测试 `tests/test_kep_parser.py`，全离线）**：
  1. 冻结 `KEP-3329`：`blob_sha == 03043b6dc8b2baa2d1a0464c769c73c013fbb82e`；存在 `Design Details > JobSpec API` 父段精确闭区间 **`L1354–1535`**，原文与原文件行切片逐字一致；存在独立 `TEXT_CHILD` 覆盖 **`L1388–1393`**（退出码 0 排除条款）且其 `parent_id` 指向该完整父段；`see_also == ["KEP-3939"]`；H5/H6 保留在所属 H4 内且无空导语父段。
  2. 冻结 `KEP-3939`：双 blob 校验通过；存在 `Design Details > Job API Definition > Defaulting and validation` 父段精确闭区间 **`L400–408`**（覆盖 L402–405）；`see_also == ["KEP-3329"]`。
  3. 冻结 `KEP-9901`（合成草案）：`Design Details > Preemption Retry Matrix` 精确闭区间 **`L15–25`**，管道表格、分隔行、空行与表后 Note 完整留在同一 `TEXT_PARENT`，命中表格行的 child 回指同一父段。
  4. **白名单、角色标注与黑名单行区间求交（R2-08）**：
     - `Alternatives` 下所有准入段 `section_role == "rejected_alternatives"`，其余准入段均为 `"normative"`；
     - 非白名单顶级 H2（`Release Signoff Checklist`、`Motivation`、`Production Readiness Review Questionnaire`、`Drawbacks`）零入库；
     - 3 篇文档的所有持久化元素与父子段行区间与原文件 4 类黑名单子树行区间交集均为空，同时合法 `#### Downgrade` 小节正常保留。
  5. **AtlasRAG 真实校验器与存储往返**：3 篇文档逐一通过锁定版 `validate_parsed_document`、`validate_chunk_set`，且 `map_chunks_from_stored(map_chunks_to_stored(...))` 与输入完全相等。
  6. **负例 fail-closed**：README blob 篡改、`kep.yaml` 单文件 blob 篡改、互换两篇有效 `kep.yaml`（`kep-number` 不一致）、同一快照重复观察元数据冲突，四类负例均抛错且不产生可见观察。

- **G2（`vendor/AtlasRAG` 最小扩展与零回归）**：
  1. 改动仅在 `vendor/AtlasRAG` 的 `strata/m1` 分支提交；
  2. 新增单测覆盖：
     - `build.py` 自定义 `chunk_builder` 默认与自定义双路径，以及 `DocumentRecoveryService` 复用自定义 `chunk_builder` 与投影提供器；
     - Part I 指纹：默认配置与原指纹逐字一致、同配置重放复用、Strata 规则版本变更引起预期 `R` 改变、区间/ACL/快照号不改变指纹；
     - `IndexStructuredMetadataV1`：`strata=None` 时（含普通文本与原生 `TABLE` 记录）不输出 `"strata"` 且保留原有 `source_anchor` 等 `null` 键；传入 `strata` 时序列化与核验投影完整匹配；
     - 内部 `StrataScopeFilter` → `build_strata_scope` → `RetrievalFilterCompiler` → 混合检索入口实参捕获（必填 `target_commit_ts`、固定 `TEXT_CHILD`、缺参/冲突抛 `InvariantViolationError`、空列表/空 `PublishedRevisionSet` 短路且 `snapshot.load`/dense/BM25 调用为 0），同时回归断言企业 `search_domain_docs` 工具 schema 与 `QueryFilters` 原行为零变化。
  3. 在 `vendor/AtlasRAG` 跑完整默认测试集（对比 P1.0 基线 `4052 passed, 4 skipped, 129 deselected`），记录两仓 HEAD、完整命令、退出码与全部计数；0 failed、0 error，新增跳过或收集差异须有归因。

- **G3（真实 Postgres + Milvus 集成测试 `tests/test_ingest_integration.py`，标 `@pytest.mark.integration`）**：
  使用本地已就绪的 Strata Postgres (`15432`) + Milvus (`29530`) + 缓存 `Qwen3-Embedding-0.6B`（从仅跑完 Alembic 迁移的干净库起步；Worker 沙箱不能连端口时由 Orchestrator 代跑并记录结果后判定）：
  1. **空库域初始化、共存与全库核验修复**：从无 Strata 域行的空库起步验证自动建表与 `ensure_domain` 成功；在 `atlas_chunks` v2 混放 1 条普通文本 + 1 条原生 `TABLE` 记录 + 3 篇冻结 KEP；断言 KEP 物理对下仅存 `TEXT_CHILD`、普通文本与原生 `TABLE` 序列化不变；全库核验通过，故意移除一个 KEP `strata` 键或改错边界后核验**必须失败**，修复后逐行相符。
  2. **幂等重放（开放与已关闭均复用）**：第二次入库同一 `manifest.json`，复用计数 = 3、新建 = 0，断言 **`embed_calls == 0`、`index_write_calls == 0`**、观察行数、`strata_corpus_state.generation` 与该 KEP 物理对向量数不变。
  3. **状态演进、前任关闭、歧义重叠拒绝与数据库错绑约束**：
     - 从开放 `provisional` 演进到同 `blob_sha` 的 `implemented`（起点 `t₁`）：生成 2 个独立物理文档（各自 `current`），前任同事务关在 `t₁` 并收紧前任外包、`generation` 递增，`t₁-1` 与 `t₁` 各命中唯一 `observation_id`；重放旧 `provisional` 快照直接复用且不重开已关闭区间；
     - 歧义重叠区间（如 `[10, 30)` 遇到 `[20, 25)`）原子拒绝、`generation` 不变；
     - 验证数据库约束直接拒绝跨 KEP 错绑（KEP-A 观察指向 KEP-B 物理对）及同快照改起点重复插入。
  4. **不连续有效期、原地扩区向量保真与屏障并发扩区**：
     - 同 `(file_path, blob_sha, kep_status)` 写入两段不连续观察 `[10, 20)` 与 `[30, 40)`（带不同出处或 `see_also`）：原地扩区前后逐 child 读取并断言 **`dense_vector` 逐元素相等**、`content`/`sparse_text`/非目标标量不变、`embed_calls == 0`、Strong 核验通过；PG 精确预选在 `10,19` 命中 O₁、`30,39` 命中 O₂（各返回正确观察元数据）、`20,29,40` 为空；
     - 用屏障固定两个写者向两侧独立扩区（如 `[5, 20)` 与 `[10, 40)`），断言 advisory lock 串行收敛至完整并集 `[5, 40)`，旧/左/右三个切面均可检索且空档为空。
  5. **跨库中断恢复与非 READY 构建**：模拟 `PARSED` 后中断、vendor `publish` 提交后中断、扩区写中途中断，以及一次非 `READY` 构建返回：中断前已发布切面可读、新切面与失败构建均不可见，恢复后 child ID / 行锚与正常导入一致且每个 child 恰有 1 行。
  6. **逻辑 ACL、固定域拒绝变更与真实触发器撤权（R2-01、R2-02）**：
     - 验证新入库默认拒绝；授权甲读 3329+3939、乙仅读 3329；尝试修改已发布 KEP 的 `domain_id` 或 `classification_rank` 被拒绝且 PG/Milvus 均保持原值；
     - 跨两个历史物理 `D` 撤权后同步生效，验证触发器推进 `domain_epoch` 与 `min_token_iat`：旧水位前 JWT 被拒，水位后新签发同身份 JWT 仍可读同域其余授权 KEP；
     - 验证“撤权先提交 → 迟到发布后提交”与“发布先提交 → 撤权后提交”两种顺序，最终甲/乙读取均符合最新逻辑 ACL。
  7. **真实 Milvus 2.6 双路（dense + BM25）JSON 前置过滤端到端验证**：从正常检索入口分别跑 dense 与 BM25，验证时间边界与空档、四种 Strata 字段（`valid_from_ts/to_ts`、`section_role`、`doc_id`、`kep_status`）、普通无 `strata` 行被排除、未授权物理对被排除、空列表短路；正例至少命中预期 child，反例零命中。

- **G4（代码规范与提交）**：
  - Strata 根目录执行 `/home/melon/projects/Strata/.venv/bin/python -m ruff check src/strata tests` 与 `/home/melon/projects/Strata/.venv/bin/python -m mypy src/strata` 通过；
  - `vendor/AtlasRAG` 对变更模块执行 `ruff check` 与 `mypy` 通过；
  - `vendor/AtlasRAG` 在 `strata/m1` 分支提交最小扩展；Strata 在 `main` 分支提交 `P1.1: ...`（含 `data/snapshots/manifest.json`，不含 `data/snapshots/raw/`、`data/snapshots/materialized/` 及运行态文件，禁止 `git push`）。
