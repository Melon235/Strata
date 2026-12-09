# P1.1 设计稿 v2 — 语料快照、KEP 解析与单库入库

- 所属：阶段 1（M1 最小闭环）· 子阶段 P1.1
- 权威上位文档：`docs/strata_design_v0_3.md`（v0.3 §2–§3、§5.2）与 `docs/atlasrag-recon.md`（P1.0 勘察定稿）
- 执行协议：`.orchestrator/PROTOCOL.md`（Codex 全程离线；依赖已预装于 `.venv`；连不上本机服务的 `integration` 测试由 Orchestrator 代跑）
- 评审变更记录（吸收 `advisor-r1.md` 全部 9 条建议）：
  - **#01 (P0)**：修正元数据承载类型为真实类 `IndexStructuredMetadataV1`；在 PG 登记候选观察/段角色/行锚，由同一派生函数同时支撑首次写入、候选核验、发布复查、全库核验与 `current` 修复，并验证与普通文档/原生 `TABLE` 共存。
  - **#02 (P0)**：将自定义 parser、可选 `chunk_builder`（沿用 `(document, profile)` 调用形状）及投影格式版本绑定到 Part I pipeline 指纹，同时将可变区间、ACL 与快照号排除在指纹之外；旧 R 存在观察时拒绝隐式覆盖并要求显式重建。
  - **#03 (P0)**：补齐跨库中断恢复（先写不可见导入意图；同一物理 `D` 串行化；若预期 `R` 已为 `current` 则核验并补完侧表发布）与在线扩区语义（按 child 主键原地更新完整 JSON 投影，保留向量/正文，Strong 回读核验后再开放观察）。
  - **#04 (P0)**：确立“同一逻辑 KEP 任一时刻 `t` 至多 1 条已发布观察”不变量，拆分不可变观察身份（不含可变 `valid_to_ts`）与可关闭截止时间，明确后继在同一 PG 事务关闭前任并推进 `strata_corpus_state.generation`（纯重放不推进、旧快照不重开已关闭区间）。
  - **#05 (P0)**：补齐 `strata_kep_acl` 幂等建行（空主体 `ON CONFLICT DO NOTHING` 后再 `SELECT FOR UPDATE`）、长耗时 Milvus 操作置于短发布事务外并在重取锁后校验版本/域/密级一致、提供同步所有已发布物理版本与域 epoch 的权威 ACL 控制/撤权函数（对接 vendor 安全元数据更新接口，未发布行保持空 ACL）。
  - **#06 (P0)**：不改动公共 `QueryFilters`（保持企业 MCP 工具 schema 零变化），新增内部专用 `StrataScopeFilter` 经 scope builder 透传至 `RetrievalFilterCompiler` 且限定 `TEXT_CHILD`；显式传入 PG 选出的 `PublishedRevisionSet`，并在 G2/G3 从真实 dense/BM25 双分支入口端到端验证。
  - **#07 (P1)**：明确 H2–H4 为父段边界、H5/H6 保留于所属 H4；明确段间换行归属策略与 vendor 精确枚举（父 `CONTEXT_ONLY/STRUCTURE`、子 `RETRIEVABLE/RECURSIVE`）；G1 改用原文件黑名单行区间求交判定（避免误杀 `Downgrade` 正文中的 `"test plan"` 字样），并锁定三篇冻结 KEP 精确闭区间（3329 `L1354–1535`、3939 `L400–408`、9901 `L15–25`）与真实 `validate_parsed_document` / `validate_chunk_set` / 存储映射往返验收。
  - **#08 (P1)**：双文件（README + `kep.yaml`）blob 与目录边界校验、`kep-number` 与 `manifest` 一致性校验、观察绑定 `kep_yaml_blob_sha`、表间复合外键防漂移，G1 增加 YAML 损坏/互换/观察冲突三个负例。
  - **#09 (P1)**：G2/G3/G4 明确双仓 HEAD、完整计数与新增跳过归因、G3 独立隔离数据集 + 普通文档共存对照、以及明确 `ruff` / `mypy` 检查路径。

---

## 1. 目标与范围边界

打通**冻结 KEP 快照 → 章节过滤与父子段切分 → `vendor/AtlasRAG` 最小扩展（路径 A）→ Postgres 侧表 + Milvus 向量入库、核验与恢复**的完整离线写入链路，为 P1.2 检索管线与 P1.3 MCP 服务提供可核验、幂等、支持时间切面、状态演进与权威 ACL 的持久化语料库。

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

1. **自定义 parser、可选 `chunk_builder` 与 Part I 指纹绑定**：
   - 在 `services/indexing/build.py` 的 `BuildResources` 增加可选字段：
     `chunk_builder: Callable[[DocumentContainer, ChunkingProfile], tuple[ChunkRecord, ...]] | None = None`（沿用 `build_chunks(document, profile)` 调用形状，`document` 已携带 `revision_id`）；默认 `None` 时 100% 沿用原 `build_chunks`。
   - **指纹绑定**：在 `config/fingerprint.py`（及对应配置/装配对象）中支持可选的自定义行为版本扩展输入（默认 `None`/空时，默认配置的 Part I `pipeline_fingerprint` 与既有值**逐字一致**），由 Strata 显式装配固定常量版本（如 `strata_parser_version`、`strata_chunker_version`、`strata_projection_format_version`）。**严禁将 `valid_from_ts` / `valid_to_ts`、ACL 主体或 `snapshot_id` 混入构建指纹**（这些变动不改变文本与向量，不应引发无谓重算 revision）。
   - 构建、独立核验与 `current` 修复共用同一装配配置；当某物理文档 `D` 的预期 `revision_id` 因规则版本升级变化、而 PG 中已有已发布观察指向旧 `R` 时，M1 拒绝隐式覆盖 `current` 并显式报错提示需要显式重建。
   - 调用自定义回调后仍完整执行原 `validate_parsed_document` → `validate_chunk_set` → `persist_chunked` → `index` → `verify` → `publish`。

2. **`IndexStructuredMetadataV1` 路径 A 投影、全链路核验与原地扩区更新**：
   - 定义窄类型不可变模型 `StrataMetadataProjection`：`doc_id: str`、`kep_status: str`、`section_role: Literal["normative", "rejected_alternatives"]`、`valid_from_ts: int`、`valid_to_ts: int`（强校验 `valid_from_ts < valid_to_ts` 及非空字段）。
   - 在真实元数据类 `IndexStructuredMetadataV1`（`domain/indexing/models.py`）增加可选字段 `strata: StrataMetadataProjection | None = None`。序列化规则：**仅当 `strata is None` 时省略 `"strata"` 键**，保留原有的 `section_path`、`provenance`、`source_anchor`（含原有 `null` 值）字节级不变，确保所有普通文本与原生 `TABLE` 行零变化。
   - 定义统一的投影提供器接口（如 `StrataMetadataProvider` Protocol，按 `(document_id, revision_id, chunk_ids)` 从 PG 持久化事实派生 `dict[str, StrataMetadataProjection]`，可区分待发布候选态与已提交发布态）：
     - 注入到 `services/indexing/records.py`（`build_expected_projection` / `build_milvus_records`）、候选构建与核验（`services/indexing/build.py`、`services/indexing/verification.py`）、发布复查、全库核验（`services/sync/verification.py`）与 `current` 修复（`services/sync/current_repair.py`）。
     - 提供器为 `None` 时行为与原代码 100% 一致；核验方始终从 PG 持久化事实独立重算期望投影（普通行无 `strata` 键，KEP 行带精确 `strata` 键），逐行比对 Milvus 实际读回。
   - **在线原地更新投影（用于外包区间扩区，不删除旧向量）**：在 `MilvusIndexProvider` 新增窄方法（如 `update_structured_metadata_in_place` 或基于既有完整行的 `upsert` 保留原 `dense_vector`、`content`、`sparse_text` 及非 `strata` 元数据，仅替换目标 child 主键的 `structured_metadata` JSON），随后以 Strong 一致性回读全部预期 `chunk_id` 并与期望投影逐条核验。绝不走“先删整份 revision 再重建”的路径以免旧观察出现空窗。

3. **内部专用 `StrataScopeFilter`（不改公共 `QueryFilters` / 企业 MCP Schema）**：
   - **保持 `domain/requests.py` 中的公共 `QueryFilters` 原样不变**，确保企业 MCP 工具 `search_domain_docs` 的 JSON Schema 与既有行为零回归。
   - 新增内部窄类型模型 `StrataScopeFilter`：`target_commit_ts: int | None = None`、`section_roles: tuple[Literal["normative", "rejected_alternatives"], ...] | None = None`、`logical_doc_ids: tuple[str, ...] | None = None`、`kep_statuses: tuple[str, ...] | None = None`、`text_child_only: bool = True`。
   - 在 `ResolvedRetrievalScope` 增加 `strata_filter: StrataScopeFilter | None = None`，并在 `services/local_evidence/scope.py` 提供由 scope builder 透传 `strata_filter` 的路径（当 `strata_filter.text_child_only=True` 时，将 `chunk_types` 收窄为 `(ChunkType.TEXT_CHILD,)` 排除 `TABLE`）。
   - `RetrievalFilterCompiler.compile` 在 `scope.strata_filter` 非空时：
     - 任意集合字段显式传入空元组 `()` 时，立即短路返回 `CompiledRetrievalFilter("", True, 0)`；
     - 非空字段使用与现有 `structured_metadata["provenance"]["sheet_name"]` 一致的安全编码，合取编译：
       - `structured_metadata["strata"]["valid_from_ts"] <= <int> and structured_metadata["strata"]["valid_to_ts"] > <int>`
       - `structured_metadata["strata"]["section_role"] in [...]`
       - `structured_metadata["strata"]["doc_id"] in [...]`
       - `structured_metadata["strata"]["kep_status"] in [...]`
     - `strata_filter is None` 时编译结果与原实现逐字一致。
   - 混合检索入口（`services/local_evidence/retrieval.py`）支持接收已携带 `strata_filter` 的 `ResolvedRetrievalScope` 与调用方显式传入的 `PublishedRevisionSet`（来自 PG 授权+精确区间预选；空集合短路返回空结果），将同一编译表达式下发给 dense 与 BM25 两个分支。

### 3.2 数据模型与清单校验（`src/strata/models.py`）

- 落实 v0.3 §3.2 的 `ChunkMetadata`（Pydantic v2 `BaseModel`，`extra="forbid"`）：
  `doc_id`, `kep_id`, `repo`, `doc_commit_sha`, `file_path`, `blob_sha`, `section_path`, `section_role`, `line_start`, `line_end`, `parent_id`, `chunk_type`, `kep_status`, `stage`, `latest_milestone`, `see_also`, `supersedes`, `superseded_by`, `valid_from_ts`, `valid_to_ts`, `acl_principals`。
- 定义快照与解析领域模型：`FrozenTargetCode`、`FrozenDocumentEntry`、`FrozenSnapshotManifest`、`ParsedKepMetadata`、`ParsedChild`、`ParsedSection`、`ParsedKepDocument`、`IngestDocReport`、`IngestSnapshotResult`。
- **强一致性校验（fail closed）**：
  - 校验 `README.md` 与 `kep.yaml` 路径均严格位于该快照 `raw_root` 目录之内（防路径穿越）；
  - 双文件均计算 `git blob SHA-1` 并与 `manifest.json` 的 `blob_sha`、`kep_yaml_blob_sha` 逐字节核对；
  - 校验 `manifest` 中的 `kep_id == str(kep_yaml["kep-number"])` 且 `doc_id == f"KEP-{kep_id}"`（防止有效 YAML 跨 KEP 错绑）；
  - 校验 `valid_from_ts < valid_to_ts`。
- **关系 ID 归一化**：将 `kep.yaml` 中 `see-also`、`replaces`（映射到 `supersedes`）、`superseded-by`（映射到 `superseded_by`）的 `/keps/<sig>/<digits>-...`、`KEP-<digits>` 或纯数字统一归一化为 `"KEP-<digits>"`，去重保序。

### 3.3 KEP 解析与父子段切分（`src/strata/ingestion/kep_parser.py`）

1. **标题树解析与黑名单优先**：
   - 按物理行 `1..N` 扫描（忽略围栏代码块 ```` ``` ```` / `~~~` 内部 `#` 行）。
   - 标题匹配归一化（仅用于白/黑名单判定，保留原始展示标题）：去首尾空白、去尾部 `(Optional)`（大小写不敏感）、压缩空白。
   - **黑名单优先（任意标题层级生效，剔除整棵子树并记录被排除的 1-based 闭行区间集合供测试核验）**：
     `Test Plan`、`Graduation Criteria`、`Implementation History`、`Infrastructure Needed`。
   - **顶级 H2 白名单**：
     - `Summary`、`Proposal`、`Design Details` → `section_role = "normative"`
     - `Alternatives` → `section_role = "rejected_alternatives"`
     - 其余顶级 H2（如 `Release Signoff Checklist`、`Motivation`、`Production Readiness Review Questionnaire`、`Drawbacks`）及 H1 头部目录全部排除。
2. **父段边界（H2–H4 语义小节，H5/H6 归属所属 H4）**：
   - 父段边界仅在 H2、H3、H4 处切分；准入 H4 下的 H5/H6 标题与正文保留在同一 H4 父段内。
   - 规则：无准入子标题的 H2/H3/H4 自身构成一个父段；有准入子标题的 H2/H3 若在首个子标题前有非空正文（排除仅有标题行和空行的导语），该导语构成一个父段；纯标题+空行导语（如 KEP-3329 `## Alternatives`）不生成空父段。
   - `section_path` 用 `" > "` 拼接从准入 H2 到当前标题的原文本。
   - **精确闭区间与原文保真**：去除父段尾部纯空行后确定 1-based 闭区间 `[line_start, line_end]`，父段文本严格等于 `"\n".join(raw_lines[line_start - 1 : line_end])`，原样保留 Markdown 管道表格、分隔行、空行、围栏代码与表后 Note。
3. **子段切分与 AtlasRAG 校验器对齐**：
   - 每个准入父段映射为 `DocumentContainer` 中的单个规范文本元素（`ElementType.PARAGRAPH` 或 `TEXT` 等 vendor 文本元素类型，绝不生成 `TABLE` 元素）。
   - 父段构建为 `ChunkRecord`（`chunk_type=TEXT_PARENT`, `granularity=CONTEXT_ONLY`, `strategy=STRUCTURE`）；其下按原文顺序紧跟连续覆盖、无空洞的 `TEXT_CHILD`（`granularity=RETRIEVABLE`, `strategy=RECURSIVE`）：
     - 正文按空行切自然段（连续 Markdown 管道表块保留完整不拆行）；
     - 围栏代码块内亦按空行切块（使 KEP-3329 `### JobSpec API` 中的 `PodFailurePolicyOnExitCodesRequirement` L1388–1422 及其退出码 0 排除条款 L1388–1393 落入独立高信噪比 child）；
     - 明确将段间分隔换行（`\n\n` 等）统一归并到相邻前一段尾部（或显式记录的一致规则），使各 child 的半开字符偏移 `[start_char, end_char)` 连续无空洞且精确覆盖整个父段文本，满足 `validate_parsed_document`、`validate_chunk_set` 与 `map_chunks_from_stored(map_chunks_to_stored(...))` 往返相等；同时为每个 child 记录精确 1-based `[line_start, line_end]`（去除尾部仅用于覆盖偏移的纯空行）。

### 3.4 Strata Postgres 侧表（`src/strata/ingestion/schema.py`）

使用幂等 DDL（`apply_strata_schema(conn)`），不修改 AtlasRAG 自身 Alembic 链 `20261207_0003`，共 5 张轻量表（4 张业务表 + 1 张单行语料代次表）：

1. **`strata_corpus_state`（单行语料代次计数器，供 P1.3 缓存分键）**：
   - `id SMALLINT PRIMARY KEY CHECK (id = 1)`
   - `generation BIGINT NOT NULL DEFAULT 1`
   - `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
   - 仅在实际可见观察集合变化（新增发布、关闭旧观察）时在同一 PG 事务内递增 `generation`；纯幂等重放不递增。
2. **`strata_kep_acl`（逻辑 KEP 唯一权威 ACL，落实 H-02）**：
   - `doc_id TEXT PRIMARY KEY`
   - `domain_id TEXT NOT NULL DEFAULT 'strata-sig-apps'`
   - `classification_rank SMALLINT NOT NULL DEFAULT 0`
   - `acl_principals TEXT[] NOT NULL DEFAULT '{}'`（空数组 = 默认拒绝）
   - `acl_version BIGINT NOT NULL DEFAULT 1`
   - `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
3. **`strata_content_versions`（内容状态版本去重键 → 物理文档映射）**：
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
   - 唯一约束：`UNIQUE (physical_document_id, physical_revision_id)`（供外键引用）
   - `CHECK (envelope_valid_from_ts < envelope_valid_to_ts)`
4. **`strata_observations`（冻结观察与精确时间区间，落实 M-01、#04、#08）**：
   - `observation_id TEXT PRIMARY KEY`（稳定冻结身份哈希：由 `(snapshot_id, doc_id, file_path, blob_sha, kep_yaml_blob_sha, kep_status, valid_from_ts)` 派生，**不包含可关闭的 `valid_to_ts`**）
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
   - `valid_to_ts BIGINT NOT NULL`（可被后继在同一逻辑锁事务中收窄关闭）
   - `closed_at_ts BIGINT`（记录是否已被后继关闭，防止旧快照重放重新开启已关闭区间）
   - `physical_document_id TEXT NOT NULL`
   - `physical_revision_id TEXT NOT NULL`
   - `published BOOLEAN NOT NULL DEFAULT FALSE`
   - `CHECK (valid_from_ts < valid_to_ts)`
   - 复合外键：`FOREIGN KEY (physical_document_id, physical_revision_id) REFERENCES strata_content_versions (physical_document_id, physical_revision_id)`
   - 唯一/索引：`UNIQUE (snapshot_id, doc_id, valid_from_ts)`（同一快照同 KEP 同起点若元数据/来源冲突即拒绝）、索引 `(doc_id, valid_from_ts, valid_to_ts)`
5. **`strata_chunk_provenance`（段级不可变行号/blob/角色溯源，同时供核验与修复重建期望投影）**：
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
   - 复合外键：`FOREIGN KEY (physical_document_id, physical_revision_id) REFERENCES strata_content_versions (physical_document_id, physical_revision_id)`

### 3.5 单库去重入库、中断恢复、区间演进与权威 ACL 发布（`src/strata/adapters/atlasrag_adapter.py` + `src/strata/ingestion/ingest_snapshot.py`）

1. **物理路径物化**：
   - 在运行期目录 `data/snapshots/materialized/` 下按确定性编码将每个 `(file_path, blob_sha, kep_status)` 写入 `objects/<sha256(file_path|blob_sha|kep_status)>/README.md`（原文件精确字节），供 AtlasRAG `SourceFile` 校验并派生独立物理 `D` / `R`。外部溯源一律输出原始 `file_path`。
2. **串行化与中断恢复协议（落实 #03）**：
   - 对同一物理 `D` 的导入、扩区与修复串行化（PG 锁 `strata_content_versions` 行或按 `doc_id` / `physical_document_id` 串行）。
   - **步骤 1（不可见意图登记）**：在短 PG 事务内幂等确保 `strata_kep_acl` 存在逻辑行（`ON CONFLICT DO NOTHING` 默认空主体），读取当前权威 `(domain_id, classification_rank, acl_version)`，登记 `strata_content_versions`（如新建则 `state='STAGING'`）与待发布观察（`published=FALSE`）及 `strata_chunk_provenance`（或解析后写入）。此时外部查询仍完全不可见。
   - **步骤 2（长耗时构建/投影置于短发布事务外）**：
     - 若物理文档 `D` 的预期 `R` **尚未成为 `current`**：调用 AtlasRAG `DocumentBuildApplication`（在索引前已向物理行同步当前权威 `domain_id` 与 `classification_rank`，`acl_principals` 保持空 `[]`），完成 `parse → chunk → embed → index → verify → publish`。
     - 若物理文档 `D` 已有旧 `current_revision_id != expected_R` 且存在指向旧 `R` 的已发布观察：拒绝覆盖并抛出需显式重建的明确异常。
     - 若预期 `R` **已为 `current`**（含正常重放，或上次 vendor `publish` 成功但 Strata 侧表发布前崩溃的中断恢复）：
       - 跳过重新 embed 与重建索引（正常重放断言 `embed_calls == 0`、`index_write_calls == 0`）；
       - 若新观察需要扩大外包覆盖区间 `[min_from, max_to)`：调用 §3.1.2 的**原地 JSON 投影更新**（仅按 child 主键更新 `structured_metadata`，保留原向量与正文），并以 Strong 一致性回读核验全部预期 `chunk_id`；
       - 若中断恢复且外包未变：重新核验该 `(D, R)` 的 Milvus 投影完整性后继续步骤 3。
   - **步骤 3（短 PG 发布事务，落实 #04、#05）**：
     - `SELECT ... FOR UPDATE` 锁定 `strata_kep_acl`（及对应 `strata_content_versions` 行），重读当前 `(domain_id, classification_rank, acl_principals, acl_version)`：
       - 若域或密级较步骤 2 已变更导致 Milvus 投影失配：立即回滚退出本次短事务，回到步骤 2 用最新域/密级重投影核验后再重试发布；
       - 若匹配：通过 vendor 安全元数据更新接口（`repositories/postgres/documents.py:169`）将最新 `(domain_id, classification_rank, acl_principals)` 同步写入该物理行（权威行若为空主体则物理行保持空主体=默认拒绝）。
     - **非重叠观察校验与前任关闭**：在逻辑行锁下检查同一 `doc_id` 现有已发布观察：
       - 若本 `observation_id` 已发布且已被关闭（`closed_at_ts IS NOT NULL`），旧快照重放直接按幂等跳过，**绝不重新打开已关闭区间**；
       - 若与已有未关闭前任观察（`valid_from_ts < new.valid_from_ts` 且 `valid_to_ts > new.valid_from_ts`）形成明确时间演进后继，在同一事务内将前任 `valid_to_ts` 收窄为 `new.valid_from_ts` 并置 `closed_at_ts = new.valid_from_ts`；
       - 其余有歧义的重叠区间直接拒绝报错；
     - 更新 `strata_content_versions`（`state='READY'`、新外包区间）与 `strata_observations.published = TRUE`；若本次实际改变了可见观察集合，同事务递增 `strata_corpus_state.generation`（纯重放不递增）。
3. **权威 ACL 控制与撤权函数（落实 H-02、#05）**：
   - 在适配层/控制模块提供 `set_kep_acl(doc_id, acl_principals, *, domain_id=..., classification_rank=...)`（含授权与撤权）：
     - 在同一 PG UoW 内幂等建行并 `SELECT FOR UPDATE` 锁定 `strata_kep_acl(doc_id)`；
     - 更新逻辑 `acl_principals` / `domain_id` / `classification_rank` 并递增 `acl_version`；
     - 查询该 `doc_id` 关联的全部已发布物理行（`strata_content_versions` 中 `state='READY'` 且存在已发布观察），逐条调用 vendor 专用安全元数据更新接口同步 ACL（未发布物理行保持空主体）；
     - 调用 vendor 域安全仓库递增所有受影响域的 `epoch`（`repositories/postgres/domain_security.py:135`）并提交。
4. **CLI 与子集过滤**：
   - 提供 `python -m strata.ingestion.ingest_snapshot --manifest data/snapshots/manifest.json`，支持环境变量 `STRATA_KEP_SUBSET`（如 `3329,3939,9901`）过滤入库范围。

---

## 4. 验收标准（Gate）

- **G1（KEP 解析与契约单元测试 `tests/test_kep_parser.py`，全离线）**：
  1. 冻结 `KEP-3329`：`blob_sha == 03043b6dc8b2baa2d1a0464c769c73c013fbb82e`；存在 `Design Details > JobSpec API` 父段精确闭区间 **`L1354–1535`**，原文与原文件行切片逐字一致；存在独立 `TEXT_CHILD` 覆盖 **`L1388–1393`**（退出码 0 排除条款）且其 `parent_id` 指向该完整父段；`see_also == ["KEP-3939"]`；H5/H6 保留在所属 H4 内且无空导语父段。
  2. 冻结 `KEP-3939`：双 blob 校验通过；存在 `Design Details > Job API Definition > Defaulting and validation` 父段精确闭区间 **`L400–408`**（覆盖 L402–405）；`see_also == ["KEP-3329"]`。
  3. 冻结 `KEP-9901`（合成草案）：`Design Details > Preemption Retry Matrix` 精确闭区间 **`L15–25`**，管道表格、分隔行、空行与表后 Note 完整留在同一 `TEXT_PARENT`，命中表格行的 child 回指同一父段。
  4. **黑名单零入库（按原文件行区间求交）**：对 3 篇文档计算原文件中 4 类黑名单子树（含 `Design Details` 下的 `### Test Plan`、`### Graduation Criteria` 及其 `####` 子树）的禁入行区间集合，断言**所有持久化元素与父子段的行区间与禁入行区间交集均为空**，同时合法 `#### Downgrade` 小节正常保留。
  5. **AtlasRAG 真实校验器与存储往返**：3 篇文档生成的 `DocumentContainer` 与 `ChunkRecord` 列表逐一通过锁定版 `validate_parsed_document`、`validate_chunk_set`，且 `map_chunks_from_stored(map_chunks_to_stored(...))` 与输入完全相等。
  6. **负例 fail-closed**：README blob 篡改、`kep.yaml` 单文件 blob 篡改、互换两篇有效 `kep.yaml`（触发 `kep-number` 不一致）、同一快照重复观察元数据冲突，四类负例均抛错且不产生可见观察。

- **G2（`vendor/AtlasRAG` 最小扩展与零回归）**：
  1. 改动仅在 `vendor/AtlasRAG` 的 `strata/m1` 分支提交；
  2. 新增单测覆盖：
     - `build.py` 自定义 `chunk_builder` 默认与自定义双路径；
     - Part I 指纹：默认配置与原指纹逐字一致、同配置重放复用、Strata 规则版本变更引起预期 `R` 改变、区间/ACL/快照号不改变指纹；
     - `IndexStructuredMetadataV1`：`strata=None` 时不输出 `"strata"` 且保留原有 `source_anchor` 等 `null` 键；传入 `strata` 时序列化与核验投影完整匹配；
     - 内部 `StrataScopeFilter` → scope builder → `RetrievalFilterCompiler` → 混合检索入口实参捕获（含 `TEXT_CHILD` 限定、空列表短路），同时回归断言企业 `search_domain_docs` 工具 schema 与 `QueryFilters` 原行为零变化。
  3. 在 `vendor/AtlasRAG` 跑完整默认测试集（对比 P1.0 基线 `4052 passed, 4 skipped, 129 deselected`），记录两仓 HEAD、完整命令、退出码与全部计数；0 failed、0 error，如有新增 skip 或收集差异须给出明确归因。

- **G3（真实 Postgres + Milvus 集成测试 `tests/test_ingest_integration.py`，标 `@pytest.mark.integration`）**：
  使用本地已就绪的 Strata Postgres (`15432`) + Milvus (`29530`) + 缓存 `Qwen3-Embedding-0.6B`（如 Worker 沙箱连不上本机端口，由 Orchestrator 代跑并记录结果后判定）：
  1. **隔离与共存**：测试开始声明干净隔离数据集，先在 `atlas_chunks` v2 中写入 1 条普通非 Strata 文档（及可选原生表）作对照，再入库 `manifest.json` 3 篇 KEP；断言 KEP 物理对下仅存 `TEXT_CHILD` 向量、普通文档原序列化不变；执行全库核验通过，故意移除一个 KEP 的 `strata` 投影键或改错边界后核验**必须失败**，执行修复后恢复逐行相符。
  2. **幂等重放**：第二次入库同一 `manifest.json`，复用计数 = 3、新建计数 = 0，断言 **embed 调用数 == 0、索引写调用数 == 0**、观察行数、`strata_corpus_state.generation` 与该 KEP 物理对的向量总数均不变。
  3. **状态演进与前任关闭**：从开放的 `provisional`（`valid_to_ts=253402300799`）演进到同 `blob_sha` 的 `implemented`（起点 `t₁`），验证生成 2 个独立物理文档（各自 `current`），前任在同一事务被关在 `t₁`、`generation` 递增，`t₁-1` 与 `t₁` 各自仅命中唯一 `observation_id`；重放旧 `provisional` 快照不重新打开已关闭区间。
  4. **不连续有效期单向量与并发扩区**：同 `(file_path, blob_sha, kep_status)` 写入两段不连续观察 `[10, 20)` 与 `[30, 40)`（带不同出处或 `see_also`），验证原地扩区后向量总数不变、Milvus 存外包 `[10, 40)`、PG 精确预选在 `10,19` 命中 O₁、`30,39` 命中 O₂（各自返回正确观察级元数据）、`20,29,40` 为空；验证两个写者向两侧独立扩区最终收敛到完整并集。
  5. **跨库中断恢复**：模拟在 vendor `publish` 提交后中断、以及原地扩区写中途中断，验证中断前已发布切面可读、新切面为空，重放恢复后每个 child 恰有 1 行且侧表发布闭合。
  6. **逻辑 ACL 与双序竞争（H-02）**：验证新入库默认拒绝（空 ACL 无人可读）；授权甲读 3329+3939、乙仅读 3329；跨两个历史物理 `D` 撤权后同步生效；分别测试“撤权先提交 → 迟到发布后提交”与“发布先提交 → 撤权后提交”两种顺序，最终甲/乙查询 PG 元数据均严格符合最新逻辑 ACL。
  7. **真实 Milvus 2.6 双路（dense + BM25）JSON 前置过滤端到端验证**：从正常检索入口分别跑 dense 与 BM25，验证时间边界与空档、`section_role`、`doc_id`、`kep_status`、普通无 `strata` 行（被 Strata 过滤排除）、未授权物理对、以及空列表短路；正例至少命中预期 child，反例零命中。

- **G4（代码规范与提交）**：
  - Strata 根目录执行 `/home/melon/projects/Strata/.venv/bin/python -m ruff check src/strata tests` 与 `/home/melon/projects/Strata/.venv/bin/python -m mypy src/strata` 通过；
  - `vendor/AtlasRAG` 对变更模块执行 `ruff check` 与 `mypy` 通过；
  - `vendor/AtlasRAG` 在 `strata/m1` 分支提交最小扩展；Strata 在 `main` 分支提交 `P1.1: ...`（含 `data/snapshots/manifest.json`，不含 `data/snapshots/raw/`、`data/snapshots/materialized/` 及运行态文件，禁止 `git push`）。
