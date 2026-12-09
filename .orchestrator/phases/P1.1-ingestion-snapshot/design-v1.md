# P1.1 设计稿 v1 — 语料快照、KEP 解析与单库入库

- 所属：阶段 1（M1 最小闭环）· 子阶段 P1.1
- 权威上位文档：`docs/strata_design_v0_3.md`（v0.3 §2–§3、§5.2）与 `docs/atlasrag-recon.md`（P1.0 勘察定稿）
- 执行协议：`.orchestrator/PROTOCOL.md`（Codex 全程离线；依赖已预装于 `.venv`；连不上本机服务的 `integration` 测试由 Orchestrator 代跑）

---

## 1. 目标与范围边界

打通**冻结 KEP 快照 → 章节过滤与父子段切分 → vendor/AtlasRAG 最小扩展（路径 A）→ Postgres 侧表 + Milvus 向量入库与核验**的完整离线写入链路，为 P1.2 检索管线与 P1.3 MCP 服务提供可核验、幂等、支持时间切面与状态演进的持久化语料库。

**明确不做**：
- 不实现 P1.2 的 `probe.py`、`router.py`、`budget.py`、`verifier.py`、`auth.py` 或检索编排逻辑（但 vendor `scope.py` 的有类型 Strata JSON 前置过滤编译在 P1.1 同步补齐并单测覆盖，供 P1.2 直接调用）。
- 不实现 P1.3 的 `mcp_server.py`、`StrataEvidenceCacheStore` 或生产 `deploy/docker-compose.yml`。

---

## 2. Orchestrator 已准备好的前置资源（Codex 无需也禁止联网抓取）

| 资源 | 路径 / 坐标 | 已核实事实 |
|---|---|---|
| 冻结快照清单 | `data/snapshots/manifest.json` | `snapshot_id="m1-3dec25b3d2f6"`，`doc_commit_sha="3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994"`（ts `1776865793`）；默认目标代码 `v1.36.0`（`ecf6decece6a6de25a57aad9ba90b6ce580f6f78`，ts `1776865911`） |
| 冻结 KEP 原文 | `data/snapshots/raw/3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994/keps/sig-apps/` | 3 篇完整 `kep.yaml` + `README.md`：<br>• `KEP-3329`：`blob_sha=03043b6dc8b2baa2d1a0464c769c73c013fbb82e`（2521 行，L1388–1393 为样例一退出码 0 排除条款，完整 `### JobSpec API` 为 L1354–1536 计 1763 Qwen3 tokens），`valid_from_ts=1725865470`<br>• `KEP-3939`：`blob_sha=bd697b3312bd0afc5506a1e563815c571b6a7d21`（1114 行，L400–409 为 `#### Defaulting and validation` 样例二条款），`valid_from_ts=1759165347`<br>• `KEP-9901`（`synthetic: true`）：`status=provisional`、`stage=alpha`、`latest-milestone=v1.37`，`valid_from_ts=1750000000`（含 Markdown 管道表 + 表后 Note 及全部 4 类黑名单章节，用于 T4 与表格父段验收） |
| 本地基础设施 | Orchestrator 独立 Compose（项目 `strata`，已运行健康） | Postgres `postgresql://strata:strata_local_dev@127.0.0.1:15432/strata`（已跑完 AtlasRAG Alembic 至 `20261207_0003`）、Redis `redis://127.0.0.1:16379/0`、Milvus `http://127.0.0.1:29530` |
| 本地模型缓存 | `~/.cache/huggingface/hub` | `Qwen/Qwen3-Embedding-0.6B@97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3`（1024 维）、`BAAI/bge-reranker-v2-m3@953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e` |

---

## 3. 核心设计规格

### 3.1 `vendor/AtlasRAG` 最小扩展（分支 `strata/m1`，零回归）

严格执行 P1.0 勘察定稿的**路径 A（复用 `atlas_chunks` v2 ACL schema 的 `structured_metadata` JSON）**，仅做三处最小扩展：

1. **可选自定义切分回调（`services/indexing/build.py`）**：
   - 在 `BuildResources` 中增加可选字段 `chunk_builder: Callable[[DocumentContainer, str, ChunkingProfile], tuple[ChunkRecord, ...]] | None = None`（或等价显式类型回调）；默认 `None` 时行为 100% 沿用原 `build_chunks`。
   - 调用自定义回调后仍严格执行原 `validate_chunk_set` → `persist_chunked` → `index` → `verify` → `publish`，不绕过任何一致性检验。
2. **Strata 有类型 JSON 元数据投影（路径 A）**：
   - 定义窄类型模型 `StrataMetadataProjection`（字段：`doc_id: str`、`kep_status: str`、`section_role: Literal["normative", "rejected_alternatives"]`、`valid_from_ts: int`、`valid_to_ts: int`，其中 `valid_from_ts < valid_to_ts` 表示该 `(D, R)` 所有已发布观察的外包覆盖区间）。
   - 在 `ChunkStructuredMetadata` 增加可选字段 `strata: StrataMetadataProjection | None = None`。当 `strata is None` 时，JSON 序列化**不输出 `"strata"` 键**（保证既有 AtlasRAG 全部非 Strata 行的 `structured_metadata` 字节级不变，原测试与企业端零影响）。
   - 在 `services/indexing/records.py`（及 `build.py` / `verification.py` 相关期望投影构造处）支持由调用方/元数据提供器注入每条 chunk 的 `strata` 投影，使写入 Milvus 与回读核验使用同一期望投影；不传提供器时保持原行为。
   - **区间扩展/重投影支持**：提供清晰的更新/重写单文档 Milvus 投影并核验的方法，确保同 `(file_path, blob_sha, kep_status)` 新增观察扩大外包区间时，先更新并核验 Milvus 投影再在 PG 开放新观察。
3. **有类型 Strata JSON 路径前置过滤（`domain/requests.py` + `services/local_evidence/scope.py`）**：
   - 在 `QueryFilters` / `ResolvedRetrievalScope` 增加可选、默认 `None` 的窄类型 Strata 过滤字段：`target_commit_ts: int | None`、`section_roles: tuple[str, ...] | None`、`logical_doc_ids: tuple[str, ...] | None`、`kep_statuses: tuple[str, ...] | None`（保留严格类型校验，禁止任意原始表达式）。
   - `RetrievalFilterCompiler.compile` 当这些字段非空时，使用与现有 `structured_metadata["provenance"]["sheet_name"]` 相同的安全编码方式，合取编译如下 Milvus JSON 路径子句：
     - `structured_metadata["strata"]["valid_from_ts"] <= <int> and structured_metadata["strata"]["valid_to_ts"] > <int>`
     - `structured_metadata["strata"]["section_role"] in [...]`
     - `structured_metadata["strata"]["doc_id"] in [...]`
     - `structured_metadata["strata"]["kep_status"] in [...]`
   - 任意列表字段传入空集合时（若允许）直接短路返回 `empty_scope=True`；全部为 `None` 时输出与原 `compile()` 逐字一致。

### 3.2 数据模型（`src/strata/models.py`）

- 落实 v0.3 §3.2 的 `ChunkMetadata`（Pydantic v2 `BaseModel`，`extra="forbid"`）：
  `doc_id`, `kep_id`, `repo`, `doc_commit_sha`, `file_path`, `blob_sha`, `section_path`, `section_role` (`"normative" | "rejected_alternatives"`), `line_start`, `line_end`, `parent_id`, `chunk_type` (`"child" | "parent"`), `kep_status`, `stage`, `latest_milestone`, `see_also`, `supersedes`, `superseded_by`, `valid_from_ts`, `valid_to_ts`, `acl_principals`。
- 定义快照与解析领域模型：`FrozenDocumentEntry`、`FrozenSnapshotManifest`、`ParsedKepMetadata`、`ParsedSection`（含 `parent_text`, `line_start`, `line_end`, `section_path`, `section_role`, `children: tuple[ParsedChild, ...]`）、`ParsedKepDocument`、`IngestDocReport`、`IngestSnapshotResult`。
- **关系 ID 归一化规则**：真实 Kubernetes `kep.yaml` 的 `see-also` / `replaces` / `superseded-by` 值为路径格式（如 `"/keps/sig-apps/3939-allow-replacement-when-fully-terminated"`）。统一解析归一化为 `"KEP-3939"`（支持 `/keps/<sig>/<digits>-...`、`KEP-<digits>`、纯数字字符串），去重保序。

### 3.3 KEP 解析与父子段切分（`src/strata/ingestion/kep_parser.py`）

1. **原始字节与 Git Blob 核验**：
   - 直接按 UTF-8 读取冻结 `README.md` 与 `kep.yaml` 原始字节，先计算 `git blob SHA-1`（`sha1(b"blob " + str(len(data)).encode() + b"\0" + data)`），与 `manifest.json` 声明的 `blob_sha` / `kep_yaml_blob_sha` 逐字节校验，不匹配直接抛出明确异常。
   - 按物理行号 `1..N` 编号（保留原行内容，不因归一化破坏行号对应关系）。
2. **Markdown 标题树与分级过滤**（忽略围栏代码块 ```` ``` ```` / `~~~` 内的 `#` 行）：
   - 标题名归一化（仅用于白/黑名单匹配，展示用原文本）：去首尾空白、去尾部 `(Optional)`（大小写不敏感）、压缩连续空白。
   - **黑名单优先（任意标题层级生效，整棵子树剔除）**：
     `Test Plan`、`Graduation Criteria`、`Implementation History`、`Infrastructure Needed`（例如 KEP-3329/3939 中位于 `## Design Details` 下的 `### Test Plan` 与 `### Graduation Criteria` 及其 `#### Alpha/Beta/GA/Deprecation` 子节必须整棵剔除，绝不入库）。
   - **顶级 H2 白名单**：
     - `Summary`、`Proposal`、`Design Details` → `section_role = "normative"`
     - `Alternatives` → `section_role = "rejected_alternatives"`
     - 其余顶级 H2（如 `Release Signoff Checklist`、`Motivation`、`Production Readiness Review Questionnaire`、`Drawbacks`）及 H1 头部目录均不入库。
3. **父段构建规则（完整语义小节 + 表格与 Note 同父段）**：
   - 在准入 H2 子树内，以 **叶子小节（H3/H4；若 H2 无准入子标题则该 H2 本身，如 `## Summary`）** 以及 **有子标题的 H2/H3 在首个子标题前的非空导语段** 作为独立 `ParsedSection`（即一个 `TEXT_PARENT`）。
   - `section_path` 用 `" > "` 拼接从准入 H2 到当前标题的原文本，如 `"Design Details > JobSpec API"`、`"Design Details > Job API Definition > Defaulting and validation"`。
   - **原文精确保真**：父段文本必须等于原文件 `lines[line_start - 1 : line_end]` 按 `"\n"` 拼接（去除尾部纯空行边界后精确记录 1-based 闭区间 `[line_start, line_end]`），**原样保留 Markdown 管道表格、分隔行、空行、代码块与表后 Note/例外**。
   - 对照 M-04：对接 AtlasRAG 时，将每个准入父段以规范文本元素进入 `DocumentContainer`（不调用默认 MarkdownParser 生成 `TABLE` 元素），保证 `TEXT_PARENT` 通过 `validate_chunk_set`，所有子段均为 `TEXT_CHILD`。
4. **子段切分规则（高召回 + 精准命中代码/表格条款）**：
   - 在每个父段内部切分连续覆盖、无空洞的 `TEXT_CHILD`（精确记录字符偏移 `start_char..end_char` 与 1-based `line_start..line_end`，满足 AtlasRAG `validate_chunk_set` 的父文本完整覆盖约束）：
     - 正文按空行切分自然段（连续 Markdown 管道表格行作为同一自然块不按单行拆碎，过小孤立标题行可与紧随首段合并）；
     - 围栏代码块内部亦按空行切分（使 KEP-3329 `### JobSpec API` 中 `PodFailurePolicyOnExitCodesRequirement` 注释+结构体 L1388–1424 成为独立高信噪比子段，而非被 135 行整块 Go 代码稀释）；
     - 所有子段文本拼接（含相邻间隔字符）严格还原父段文本。

### 3.4 Strata Postgres 侧表（`src/strata/ingestion/schema.py` 或独立 SQL 迁移模块）

使用幂等 DDL（`CREATE TABLE IF NOT EXISTS`，单独迁移入口 `apply_strata_schema(conn)`，不改动 AtlasRAG 自身 Alembic 版本链 `20261207_0003`），建 4 张轻量侧表：

1. **`strata_kep_acl`（逻辑 KEP 唯一权威 ACL，落实 H-02）**：
   - `doc_id TEXT PRIMARY KEY`（如 `KEP-3329`）
   - `domain_id TEXT NOT NULL`（M1 默认 `"strata-sig-apps"`）
   - `classification_rank SMALLINT NOT NULL DEFAULT 0`
   - `acl_principals TEXT[] NOT NULL`（默认 `{}` 空数组 = 默认拒绝）
   - `acl_version BIGINT NOT NULL DEFAULT 1`
   - `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
2. **`strata_content_versions`（内容状态版本去重键 → 物理文档映射）**：
   - `file_path TEXT NOT NULL`
   - `blob_sha TEXT NOT NULL`
   - `kep_status TEXT NOT NULL`
   - `doc_id TEXT NOT NULL`
   - `kep_id TEXT NOT NULL`
   - `physical_document_id TEXT NOT NULL UNIQUE`（AtlasRAG `documents.document_id`）
   - `physical_revision_id TEXT NOT NULL`（AtlasRAG `documents.current_revision_id`）
   - `envelope_valid_from_ts BIGINT NOT NULL`
   - `envelope_valid_to_ts BIGINT NOT NULL`
   - `PRIMARY KEY (file_path, blob_sha, kep_status)`
3. **`strata_observations`（冻结观察与精确时间区间，落实 M-01）**：
   - `observation_id TEXT PRIMARY KEY`（确定性哈希，如基于 `(snapshot_id, doc_id, file_path, blob_sha, kep_status, valid_from_ts, valid_to_ts)`）
   - `snapshot_id TEXT NOT NULL`
   - `doc_id TEXT NOT NULL`
   - `kep_id TEXT NOT NULL`
   - `repo TEXT NOT NULL`
   - `doc_commit_sha TEXT NOT NULL`
   - `file_path TEXT NOT NULL`
   - `blob_sha TEXT NOT NULL`
   - `kep_status TEXT NOT NULL`
   - `title TEXT NOT NULL`
   - `stage TEXT NOT NULL`
   - `latest_milestone TEXT NOT NULL`
   - `see_also TEXT[] NOT NULL`
   - `supersedes TEXT[] NOT NULL`
   - `superseded_by TEXT[] NOT NULL`
   - `synthetic BOOLEAN NOT NULL DEFAULT FALSE`
   - `valid_from_ts BIGINT NOT NULL`
   - `valid_to_ts BIGINT NOT NULL`
   - `physical_document_id TEXT NOT NULL`
   - `physical_revision_id TEXT NOT NULL`
   - `published BOOLEAN NOT NULL DEFAULT FALSE`
   - 索引：`(doc_id, valid_from_ts, valid_to_ts)`、`(physical_document_id, physical_revision_id)`
4. **`strata_chunk_provenance`（段级不可变行号/blob/角色溯源，落实 §3 锚点缺口）**：
   - `physical_document_id TEXT NOT NULL`
   - `physical_revision_id TEXT NOT NULL`
   - `chunk_id TEXT NOT NULL`
   - `parent_id TEXT`
   - `chunk_type TEXT NOT NULL`（`"parent" | "child"`）
   - `section_path TEXT NOT NULL`
   - `section_role TEXT NOT NULL`
   - `blob_sha TEXT NOT NULL`
   - `line_start INT NOT NULL`
   - `line_end INT NOT NULL`
   - `PRIMARY KEY (physical_document_id, physical_revision_id, chunk_id)`

### 3.5 单库去重入库与发布流程（`src/strata/adapters/atlasrag_adapter.py` + `src/strata/ingestion/ingest_snapshot.py`）

1. **物理路径映射（解决同 blob 不同状态冲突）**：
   - 在运行期受控工作目录（如 `data/snapshots/materialized/`，已忽略不入 git）将每个去重键 `(file_path, blob_sha, kep_status)` 物化到确定性相对路径 `objects/<sha256(file_path|blob_sha|kep_status)>/README.md`（写入原文件精确字节），供 AtlasRAG `SourceFile` 校验与生成独立 `physical_document_id`（`D₀` vs `D₁` 各自维护 `current_revision_id`）。外部溯源始终输出原始 `file_path`。
2. **三类场景行为**：
   - **首次入库**：解析 KEP → 计算 `(file_path, blob_sha, kep_status)` → 通过 AtlasRAG `DocumentBuildApplication`（注入 Strata KEP parser 与自定义 `chunk_builder` 回调 + 路径 A `strata` JSON 期望投影）完成 `prepare → parse → persist_parsed → chunk → persist_chunked → index → verify → publish`；
   - **同快照幂等重放**：先查 `strata_content_versions` 与 `documents.current_revision_id`，若物理文档与当前 pipeline/投影已就绪且外包区间未扩大，**跳过重复嵌入与建索引**（0 新向量），若观察已存在则复用（0 新观察行）；
   - **同 `blob_sha` 状态变更**（如 `provisional` → `implemented`）：去重键不同 → 物化到新 `objects/<hash>/README.md` → 建独立物理文档 `D₁` 与 `R₁` → 两份物理文档各自保持 `current`，新旧时间切面互不遮蔽；
   - **不连续有效期扩展**：同去重键新增分离区间观察时，先更新 Milvus 中该 `(D,R)` 的 `structured_metadata["strata"]` 外包覆盖区间 `[min_from, max_to)` 并核验投影，再在 PG 事务中发布新观察，向量总数不变。
3. **权威 ACL 与发布事务（落实 H-02）**：
   - 新建物理文档在发布前默认空 `acl_principals=[]`（默认拒绝）；
   - 发布事务内对 `strata_kep_acl` 按 `doc_id` 执行 `SELECT ... FOR UPDATE` 读取当前 `domain_id` / `classification_rank` / `acl_principals` / `acl_version`（若尚无记录，保留空 ACL 不可见，待管理员/测试通过 ACL 控制函数显式授权；若已配置权威 ACL 且域/密级变化导致 Milvus 投影失配，重投影核验后再开放观察），同事务同步物理行 ACL 与将 `strata_observations.published = TRUE`。
   - 提供轻量 CLI 入口（`python -m strata.ingestion.ingest_snapshot --manifest data/snapshots/manifest.json`）及可编程函数供集成测试直接调用；支持 `STRATA_KEP_SUBSET` 过滤。

---

## 4. 验收标准（Gate）

- **G1（KEP 解析单元测试 `tests/test_kep_parser.py`，全离线）**：
  1. 解析冻结 `KEP-3329`：校验 `blob_sha == 03043b6dc8b2baa2d1a0464c769c73c013fbb82e`；存在 `Design Details > JobSpec API` 父段，覆盖第 1388–1393 行且原文切片与原文件逐字一致；存在包含退出码 0 排除条款的子段且其 `parent_id` 指向该完整父段；`see_also == ["KEP-3939"]`。
  2. 解析冻结 `KEP-3939`：校验 `blob_sha`；存在 `Design Details > Job API Definition > Defaulting and validation` 父段覆盖第 402–405 行；`see_also == ["KEP-3329"]`。
  3. 黑名单零入库：3 篇文档的所有父子段中，`section_path` 与正文均不含 `Test Plan`、`Graduation Criteria`、`Implementation History`、`Infrastructure Needed` 及其子树（含 `Design Details` 下的 `### Test Plan`、`### Graduation Criteria`）。
  4. `section_role` 分级：`Alternatives` 下小节标为 `rejected_alternatives`，其余准入小节标为 `normative`；非白名单 H2（如 `Release Signoff Checklist`、`Production Readiness Review Questionnaire`）零入库。
  5. 含 Markdown 表格小节（`KEP-9901`）：`Design Details > Preemption Retry Matrix` 完整保留管道表格、分隔行、空行与表后 Note 在同一 `TEXT_PARENT` 内，表格行命中子段回指同一 `parent_id`，1-based 行切片与原文件逐字一致；所有子段覆盖满足 `validate_chunk_set`。
  6. 篡改 `blob_sha` 时解析器 fail closed 抛错。
- **G2（`vendor/AtlasRAG` 最小扩展与零回归）**：
  1. `vendor/AtlasRAG` 改动仅限 `strata/m1` 分支提交；
  2. 新增单测覆盖：`build.py` 自定义 `chunk_builder` 默认与自定义双路径、`ChunkStructuredMetadata.strata` 省略时序列化不变 / 传入时正确写入、`RetrievalFilterCompiler` 编译 Strata JSON 路径条件与原条件零破坏；
  3. `vendor/AtlasRAG` 默认测试集零回归（0 failed，0 error）。
- **G3（真实 Postgres + Milvus 集成测试 `tests/test_ingest_integration.py`，标 `@pytest.mark.integration`）**：
  - 使用本地已就绪的 Strata Postgres (`15432`) + Milvus (`29530`) + 预置 `Qwen3-Embedding-0.6B`（沙箱不能连本机端口时由 Orchestrator 代跑）：
  1. 首次入库 `manifest.json` 全部 3 篇 KEP（3329、3939、9901），PG 与 Milvus 核验全部通过，且 Milvus 实际只存 `TEXT_CHILD` 向量；
  2. **幂等重放**：第二次入库同一 `manifest.json`，复用计数 = 3、新建计数 = 0，PG 观察行数与 Milvus 向量总数不变；
  3. **同 blob 状态演进**：构造同一 README `blob_sha` 从 `provisional` 变为 `implemented` 的测试观察，验证生成两个独立物理文档（各自保持 `current`），时间边界前后分别可见对应版本；
  4. **不连续有效期单向量验证**：构造同 `(file_path, blob_sha, kep_status)` 两段不连续区间 `[10, 20)` 与 `[30, 40)`，验证向量总数不变、Milvus 存外包 `[10, 40)`、PG 预选在 `t=10,19,30,39` 命中对应观察、在 `t=20,29,40` 返回空；
  5. **Milvus 真实 JSON 路径前置过滤验证**：在真实 Milvus 2.6 上执行 `RetrievalFilterCompiler` 编译出的 `structured_metadata["strata"]["valid_from_ts"] <= t and structured_metadata["strata"]["valid_to_ts"] > t`、`section_role in [...]`、`doc_id in [...]` 检索表达式，验证返回精确命中且无语法/类型错误。
- **G4（代码规范与提交）**：
  - `ruff check` 与 `mypy`（或约定范围）通过；
  - Strata `main` 提交 `P1.1: ...`，`vendor/AtlasRAG` `strata/m1` 提交对应最小扩展，不提交被忽略文件，不执行 `git push`。

---

## 5. 关键检查点（请 Advisor 重点审视）

1. Milvus 2.6 对 `JSON` 字段的整数范围比较（`structured_metadata["strata"]["valid_from_ts"] <= 1776865911`）和 `in [...]` 过滤是否与 `vendor/AtlasRAG` 现有 `milvus.py` / `verification.py` / `records.py` 存在隐蔽冲突？
2. `build.py` 注入自定义 `chunk_builder` 与自定义 KEP parser 时，AtlasRAG 内部 `DocumentContainer` / `ChunkRecord` / `validate_chunk_set` / `pipeline_fingerprint` 还有哪些必须对齐的契约（避免 Worker 实现时返工）？
3. 侧表设计与发布事务边界是否足够简单且能平滑支撑 P1.2 探针/检索/1-hop 与 P1.3 撤权缓存？
