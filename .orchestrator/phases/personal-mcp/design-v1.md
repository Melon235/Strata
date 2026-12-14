# Strata Personal（`personal` 分支）设计方案 v1

> **定位**：基于 `main@871e45b` 切出的独立分支 `personal`，面向**个人开发者日常编码场景**的简化无权限工程设计上下文 MCP 工具。复用 `vendor/AtlasRAG`（保持 `strata/m1@ddaddf0` 零改动）作为混合检索引擎，彻底剥离企业多租户权限/JWT/撤权缓存/三网隔离复杂度，扩展支持任意个人项目的 Markdown / ADR / RFC / KEP 设计文档目录，并同时提供免鉴权本机 Streamable HTTP 与 `stdio` 双传输模式。

---

## 1. 范围裁剪与非目标（反过度设计红线）

### 1.1 彻底移除的模块与概念
| 移除项 | 原因 |
|---|---|
| `src/strata/auth.py`、JWT/Bearer 认证、`pyjwt` 依赖、`PrincipalContext`、`min_token_iat`、`epochs` | 个人单机开发工具，无需多用户鉴权与令牌吊销 |
| `src/strata/cache.py`、Redis 服务、`StrataEvidenceCacheStore`、`write_fence`、single-flight | 无多租户撤权语义，移除 Redis 运维依赖；本地 PG + Milvus + 常驻 CUDA 模型延迟已足够低 |
| `strata_kep_acl` 表、Q1 跨文档受限引用剥离、`strata_observations` 冻结时间窗快照表 | 个人项目所有文档均对本人可见；以本地文档目录当前状态为单一事实源，无需 `manifest.json` 冻结历史观察 |
| `strata-ingress`、三网隔离（`strata-backend`/`strata-mcp-net`/`strata-host-edge`）、`agent-sandbox` | 个人开发直接在宿主机运行服务与 Coding Agent |
| `AUTH_OR_SERVICE_ERROR` 中的认证语义与跨 HTTP `send` 的 `FOR SHARE` 撤权交付锁 | 无撤权竞态；状态码简化为 `SERVICE_ERROR` |

### 1.2 明确不做（Non-Goals）
- **不修改 `vendor/AtlasRAG`**：`vendor/AtlasRAG` 严格保持 `strata/m1@ddaddf0` 零改动。
- **不做后台文件监听（`watchdog` daemon）**：通过显式、幂等、增量的 `strata ingest [DOCS_DIR]` 命令更新索引，可控、无并发写入竞态。
- **不做多租户 / 多用户隔离**：若个人同时维护多个独立代码仓库，建议通过不同的 Postgres database / schema（`STRATA_POSTGRES_DSN`）与不同 Milvus collection（`STRATA_MILVUS_COLLECTION`，待确认 AtlasRAG 是否支持自定义 collection 名，否则用独立 schema/DB 或前缀）区分；不引入租户表与身份层。
- **不做 Web UI 或 SaaS 部署**：纯 CLI + MCP Server（HTTP / stdio）。
- **关于 Reranker 设备**：`vendor/AtlasRAG` 的 `BgeRerankerProvider` 明确要求 CUDA 设备（`bge.py:79-81`）；`personal` 分支不修改 vendor，默认沿用本机 CUDA（与宿主 RTX 3070 环境一致），并在配置/README 中如实声明硬件要求。

---

## 2. 通用个人设计文档解析与目录扫描（`src/strata/ingestion/doc_parser.py`）

替代 `kep_parser.py` 与 `manifest.json` 强绑定，打造“零配置可用、加 Frontmatter 更强、向下兼容 KEP”的本地文档加载器。

### 2.1 目录扫描规则
- 输入：`docs_root: Path`（默认取环境变量 `STRATA_DOCS_DIR` 或当前目录下的 `docs/`）。
- 递归扫描 `*.md`、`*.markdown`（大小写不敏感，按规范相对 POSIX 路径排序保证确定性）。
- 默认跳过目录：以 `.` 开头的隐藏目录（如 `.git`、`.venv`、`.orchestrator`）、`node_modules`、`__pycache__`、`vendor`、`dist`、`build`、`target`。支持可选 `--exclude` / `STRATA_EXCLUDE_GLOBS`（逗号分隔 glob）。
- 路径安全：所有命中文件执行 `resolve(strict=True)` 后必须满足 `is_relative_to(docs_root.resolve(strict=True))`，拒绝越界符号链接。
- 跳过空文件或纯空白文件（在入库报告 `skipped` 中记录原因），不中断整批扫描。

### 2.2 元数据提取（三级兼容，优先级由高到低）
1. **YAML Frontmatter（文档首行 `---` 至闭合 `---` / `...`）**：
   - `id`（可选）：自定义逻辑文档 ID（非空、无控制字符、最长 128 字符）；缺省时按相对 POSIX 路径去扩展名稳定生成（例如 `adr/001-auth.md` → `adr/001-auth`；若文件名为 `README.md` 则取其父目录路径，根目录 `README.md` 取 `README`）。
   - `title`（可选）：缺省取正文首个 `# H1` 标题，再缺省取文件名 stem。
   - `status`（可选，默认 `active`）：大小写不敏感归一化为标准内部状态 `doc_status`：
     - `active` 组：`active`, `implemented`, `implementable`, `accepted`, `approved`, `final`, `stable`, `current` → `"active"`
     - `draft` 组：`draft`, `proposed`, `provisional`, `wip`, `rfc`, `in-progress`, `experimental` → `"draft"`
     - `deprecated` 组：`deprecated`, `rejected`, `obsolete`, `withdrawn`, `archived`, `replaced` → `"deprecated"`
     - `superseded` 组：`superseded`（或任意文档只要 `superseded_by` 非空）→ `"superseded"`
     - 未识别的自定义非空状态值保留到 `raw_status`，并在归一化时按保守原则归为 `"draft"`（避免把未知实验状态误当现行规范；或直接明确校验报错？请 Advisor 评估哪种对个人用户更友好）。
   - `applies_to`（可选，别名 `paths`）：字符串或字符串列表，声明该设计文档约束哪些代码路径（支持前缀 `src/auth/`、精确文件 `src/config.py`、或含 `*`/`**` 的 POSIX glob 如 `pkg/controller/job/**`）。
   - `see_also`、`supersedes`、`superseded_by`（可选）：字符串或字符串列表，允许填写目标 `doc_id` 或相对路径（相对于 `docs_root` 或当前文档目录，扫描阶段统一解析为目标 `doc_id`；悬空引用记录 warning 并保留原字符串/忽略，不阻塞入库）。
   - `version`（可选，别名 `milestone` / `latest_milestone`）：自由字符串，默认 `""`。
2. **兼容相邻 `kep.yaml`**：若文档无 frontmatter、文件名为 `README.md` 且同目录存在 `kep.yaml`，自动解析 `kep.yaml` 的 `kep-number`（生成 `KEP-<num>`）、`title`、`status`、`see-also`、`supersedes`、`superseded-by`、`latest-milestone`，让个人版可直接索引 KEP 仓库！
3. **纯 Markdown 无元数据**：直接可用——`doc_status="active"`、路径派生 `doc_id`、H1/文件名派生 `title`、空关系列表。

### 2.3 通用 Markdown 章节切分与精确行号
- **1-based 原始文件行号保真**：Frontmatter 所占行全部计入行号偏移，确保 `line_start` / `line_end` 与用户本地编辑器打开 `.md` 文件的行号严格一致（修复 P1.1 `L-01` 裸空 `##` 边角）。
- 完整保留围栏代码块（`` ``` `` 与 `~~~`）识别，不将代码块内 `#` 注释误判为标题。
- **章节范围（面向通用个人文档）**：
  - 不再采用 KEP 专用 4 章节白名单（否则普通 ADR/设计文档的 `## Context`、`## Decision`、`## API Contract`、`## Architecture` 都会被丢弃！）。
  - 保留全部 H1–H4 有效章节（有实际正文内容的父段；若某 H2 紧跟 H3 且 H2 自身仅有标题行无导语，则不产生空父段，由其子 H3 携带 `H2 > H3` 路径作为父段；若全文档无任何标题或仅有前置导语，则将全文/前导正文作为一个父段，路径取 `[title]`）。
  - 可选忽略纯索引/日志噪音节（默认仅跳过空节，不擅自丢弃用户的业务章节；可通过 frontmatter 或配置扩展忽略名单）。
- **`section_role` 分类**：
  - 当父段自身标题或祖先标题归一化后命中备选/非目标集合：`{"alternatives", "alternatives considered", "rejected alternatives", "considered options", "non-goals", "non goals", "out of scope", "trade-offs rejected", "备选方案", "否决方案", "非目标"}`，归类为 `"rejected_alternatives"`；
  - 其余章节归类为 `"normative"`。
- **子段切分与 AtlasRAG 字节护栏**：
  - 沿用空行分段生成 `ParsedChild`（与父段全文逐字拼合对齐）；
  - 新增安全护栏：若单个连续无空行段落（例如超长代码块或表格）UTF-8 字节数超过 AtlasRAG `INDEX_TEXT_MAX_BYTES`（65,535 字节），按换行符自动切分为不超 60,000 字节的连续子段（保持精确 `line_start`/`line_end` 与 `start_char`/`end_char`），避免个人文档因单个大代码块导致整个入库崩溃。

---

## 3. 简化数据存储与 AtlasRAG 零改动适配

### 3.1 内部固定单域常量（对外完全隐藏）
为了在不改动 `vendor/AtlasRAG` 的前提下复用其 v2-ACL 底座（`ResolvedRetrievalScope` 要求 `authorized_domains` + `classification_ceiling` + `StrataScopeFilter`）：
- `PERSONAL_DOMAIN = "strata-personal"`
- `PERSONAL_CLASSIFICATION = 0`（`ClassificationLevel.PUBLIC`）
- `PERSONAL_PRINCIPALS = ("personal",)`
- `PERSONAL_VALID_FROM_TS = 0`、`PERSONAL_VALID_TO_TS = OPEN_ENDED_TS`（`253402300799`）
- 对所有查询固定传 `target_commit_ts = 1`（落入 `[0, OPEN_ENDED_TS)` 内），用户与 Agent **完全无感知**任何时间窗、域、密级、ACL 字段。

### 3.2 精简 PG 侧表（`src/strata/ingestion/schema.py`，仅 2 张表）
```sql
CREATE TABLE IF NOT EXISTS strata_personal_docs (
    doc_id TEXT PRIMARY KEY,
    file_path TEXT NOT NULL UNIQUE,
    content_sha256 TEXT NOT NULL,
    metadata_hash TEXT NOT NULL,
    title TEXT NOT NULL,
    doc_status TEXT NOT NULL CHECK (doc_status IN ('active', 'draft', 'deprecated', 'superseded')),
    raw_status TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT '',
    applies_to TEXT[] NOT NULL DEFAULT '{}',
    see_also TEXT[] NOT NULL DEFAULT '{}',
    supersedes TEXT[] NOT NULL DEFAULT '{}',
    superseded_by TEXT[] NOT NULL DEFAULT '{}',
    physical_document_id TEXT NOT NULL UNIQUE,
    physical_revision_id TEXT NOT NULL,
    pipeline_fingerprint TEXT NOT NULL,
    published BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS strata_personal_chunks (
    physical_document_id TEXT NOT NULL,
    physical_revision_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    parent_id TEXT,
    chunk_type TEXT NOT NULL CHECK (chunk_type IN ('parent', 'child')),
    section_path TEXT NOT NULL,
    section_role TEXT NOT NULL CHECK (section_role IN ('normative', 'rejected_alternatives')),
    content_sha256 TEXT NOT NULL,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    PRIMARY KEY (physical_document_id, physical_revision_id, chunk_id),
    CHECK (line_start >= 1 AND line_start <= line_end),
    CHECK ((chunk_type = 'child') = (parent_id IS NOT NULL))
);
```
> 注：同时去掉 `strata_corpus_state`、`strata_kep_acl`、`strata_content_versions`、`strata_observations` 4 张企业版表；PG `documents` / `elements` / `chunks` 仍由 `vendor/AtlasRAG` 管理。

### 3.3 增量同步语义（新增 / 修改 / 重命名 / 删除）
- **物化路径映射**：每个文档按 `file_path` 映射到固定物化路径 `objects/<sha256(file_path)>/doc.md`，使得 `physical_document_id = derive_document_id(...)` 在该路径下稳定唯一。
- **入库前全量扫描校验**：
  - 若同一目录内两个不同文件声明了相同的 frontmatter `id`，直接报 `DuplicateDocIdError` 并中止，绝不写入半成品；
  - 若某已入库文件的 `doc_id` 发生变更（同一 `file_path` 改了 frontmatter `id`），或某 `doc_id` 搬家到了新 `file_path`（重命名文件）：
    - 先按旧条目安全清理（Milvus-first 删除旧 `physical_document_id`，再删旧 PG 行），再按新路径/新 ID 重建入库，避免 `UNIQUE(file_path)` 或 `PK(doc_id)` 冲突！
- **单文档增量分支**：
  1. **完全未变**：`content_sha256`、`metadata_hash`、`pipeline_fingerprint` 均与 PG 一致且 `published=TRUE` 且 AtlasRAG `documents.current_revision_id == physical_revision_id` → 跳过（`reused`）。
  2. **仅非索引元数据变更**（`content_sha256`、`doc_id`、`doc_status`、`pipeline_fingerprint` 未变，仅 `title`/`applies_to`/`see_also`/`supersedes`/`superseded_by`/`version`/`raw_status` 变了，例如改了外部 `kep.yaml` 的非 status 字段）：直接 PG 事务内 `UPDATE strata_personal_docs`，零重向量化（`metadata_updated`）。
  3. **仅 Milvus 投影字段变更**（例如相邻 `kep.yaml` 改了 `status`，导致 `doc_status` 变化而 `README.md` 字节未变）：更新 `strata_personal_docs` 后通过 `CurrentIndexRepairService` 刷新 Milvus `StrataMetadataProjection`（`reprojected`）。
  4. **正文变更（含 Markdown Frontmatter 变更）或首次入库**：
     - 覆盖写入物化文件 `objects/<sha256(file_path)>/doc.md`（原子临时文件替换）；
     - 构造 `DocumentBuildRunner`（`initial_security=(PERSONAL_DOMAIN, PERSONAL_CLASSIFICATION)`）构建新 `physical_revision_id`；
     - 在 PG 事务内写入新 `strata_personal_chunks`，`UPSERT strata_personal_docs`（`published=TRUE`），设置 AtlasRAG `update_security_metadata(..., domain_id=PERSONAL_DOMAIN, classification_rank=0, acl_principals=["personal"])`，并清理该 `physical_document_id` 下旧 revision 的 `strata_personal_chunks` 行；
     - 记为 `created` 或 `updated`。
- **删档同步（默认 `sync=True`，CLI 支持 `--no-sync`）**：
  - 找出 PG 中存在但本次扫描文件集合中已消失的 `file_path`；
  - 按 AtlasRAG Milvus-first 顺序执行删除：`index.delete_document(physical_document_id)` + `iter_document_projection` 强一致核验归零 → PG 事务内删除 `strata_personal_chunks`、`strata_personal_docs` 及 AtlasRAG `chunks`/`elements`/`documents` → 删除本地物化文件；记为 `deleted`。
- **关键坑点请 Advisor 重点核查**：
  - 覆盖同一 `physical_document_id` 的物化文件后再跑 `DocumentBuildRunner` 时，`AtlasRAG` 是否会正确识别新 `content_hash` 生成新 `revision_id`、切换 `current_revision_id` 并清理 Milvus 中该文档旧 revision 的 chunk？如果不清理旧 revision 向量，需确认是否要调用 `CurrentIndexRepairService` 或先删后建！

---

## 4. 精简检索管线与双只读 MCP 工具契约

### 4.1 状态码与响应模型（`src/strata/models.py`）
- 状态码 `StrataStatus`：
  - `OK`
  - `INSUFFICIENT_EVIDENCE`
  - `EXPIRED_OR_DRAFT_ONLY`
  - `CONFLICT_DETECTED`（仅开启可选后置 LLM 复核时触发）
  - `SERVICE_ERROR`（原 `AUTH_OR_SERVICE_ERROR` 去除认证语义）
- 公开工具 1：`probe_design_constraints`
  - 入参：`file_paths: list[str]`（1–20 个相对 POSIX 路径，`extra="forbid"`）。
  - 匹配逻辑：合并**文档 frontmatter `applies_to`** 与 **可选外部 `probe_map.yaml`**（存在则加载，不存在不报错！）；支持目录前缀（`src/auth/`）、精确路径（`src/auth.py`）以及 POSIX 通配符（`*`、`**`，通过自定义边界安全的 POSIX glob 匹配实现）。
  - 过滤：仅返回 `published=TRUE` 且 `doc_status == "active"` 且 `superseded_by` 为空的现行文档。
  - 返回：`{status, constraints: [{doc_id, title, file_path, doc_status, version, matched_paths}]}`。
- 公开工具 2：`query_design_context`
  - 入参（`extra="forbid"`）：
    - `decision_question: str`（1–1024 字符）
    - `file_paths: list[str] = []`（最多 20 项，用于作为检索提示/优先过滤？保留与原版一致：仅作路由与元信息提示，不硬截断跨模块召回）
    - `symbols: list[str] = []`（最多 20 项，精确标识符边界字面量匹配）
    - `mode: Literal["auto", "active", "history"] = "auto"`
    - `include_alternatives: bool | None = None`（`None` 时沿用服务端配置默认 `True`）
    - `token_budget: int | None = None`（`None` 时沿用服务端配置默认 `1800`；显式传入允许区间 `[100, 16000]`）
  - 检索与组装流程（保留 Strata 核心工程优势）：
    1. 可选 LLM 路由（默认关闭，确定性直通 `expand_1hop=True`）；
    2. 混合子段召回：Dense（Qwen3-Embedding-0.6B）+ BM25 + PG 区分大小写标识符边界字面量精确匹配 → RRF 融合 → BGE Cross-Encoder Rerank → `rerank_score >= rerank_min_score`（默认 `0.35`）；
    3. 完整父段回取（经 AtlasRAG `ParentContextService.expand` + `strata_personal_chunks` 溯源行号核验）；
    4. 4A 硬闸门：`mode in ("auto", "active")` 仅放行 `is_current=True`（即 `doc_status == "active"` 且无 `superseded_by`）；若存在高分命中但全为非现行文档，执行 `superseded_by` 取代链追踪（深度上限 5、防环）寻找现行替代文档，若无现行替代则返回 `EXPIRED_OR_DRAFT_ONLY` 且 `evidences=[]`；`mode == "history"` 放行全部状态并在证据上标明 `doc_status` 与 `is_current`；
    5. `see_also` 1-hop 展开（当 `expand_1hop=True` 且存在已命中的关联文档时，按同样阈值重排补充关联父段）；
    6. 原子父段 Token 预算（`QwenLocalTokenCounter`，最多 3 个完整父段，首段超预算返回 `INSUFFICIENT_EVIDENCE` 绝不截断半段，后续超限整段跳过）；
    7. 可选后置 LLM 冲突复核（默认关闭；取消 KEP 专用正则依赖，改为校对 `kept_parent_ids`、逐字摘录与 2 段冲突约束）；
    8. 任何基础设施异常（PG/Milvus/模型故障）收口为全空 `SERVICE_ERROR`。
  - 每条 `EvidenceItem` 字段（精简去 KEP/Git 强耦合）：
    - `doc_id`, `title`, `file_path`, `content_sha256`, `section_path`, `section_role`, `line_start`, `line_end`, `doc_status`, `version`, `is_current`, `recall_reason`, `content`。

---

## 5. 双传输协议 MCP Server 与个人 CLI

### 5.1 CLI（`src/strata/cli.py` + `pyproject.toml` `[project.scripts]`）
提供 `strata` 命令（及 `python -m strata`）：
- `strata ingest [DOCS_DIR] [--probe-map PATH] [--no-sync] [--exclude GLOB]`
  - 默认 `DOCS_DIR` 取 `STRATA_DOCS_DIR` 或 `./docs`；输出人类可读摘要（或 `--json` 输出机器可读 JSON）。
- `strata status [--json]`
  - 连接 PG + Milvus，报告已索引文档数、按状态分布（`active`/`draft`/`deprecated`/`superseded`）、有 `applies_to` 映射的文档数、总父/子段数与后端健康状态。
- `strata serve [--transport http|stdio] [--host 127.0.0.1] [--port 8080] [--eager-load]`
  - `--transport http`（默认）：启动本机免鉴权 Streamable HTTP 服务（默认 `127.0.0.1:8080/mcp` + `GET /healthz`），lifespan 启动时预热 Qwen3 与 BGE 模型，常驻运行免重复冷启动；
  - `--transport stdio`：启动标准输入输出 MCP 服务，供 Codex CLI / Claude Code / Antigravity 直接拉起。

### 5.2 Streamable HTTP 简化设计（`src/strata/mcp_server.py`）
- 基于 `mcp.server.mcpserver.MCPServer`（`mcp>=2.3.0,<3.0.0`），双只读工具标记 `ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)`。
- **零 Bearer / JWT 认证**：移除外层 401 鉴权拦截与 `DeliveryGrant` / `FOR SHARE` 撤权交付锁；
- 保留最小必要的本机安全护栏：
  - `_StrictToolArgsMiddleware`：额外/非法入参返回 `-32602`（`INVALID_PARAMS`）；
  - `TransportSecuritySettings`：仅允许本机 `Host`/`Origin`（`127.0.0.1:*`、`localhost:*`）防跨站 DNS Rebinding；
  - 请求体/响应体字节上限与 `GET /healthz`；
  - 顺手修掉 P1.3 `L-01`（若响应溢出构建 500 错误包前检查编码长度，超限时退回空 `id: null` 固定小包）。

### 5.3 `stdio` 模式关键工程设计（防 stdout 帧污染与握手超时）
1. **绝对 stdout 洁净**：
   - 在 `stdio` 入口最早期（导入 `transformers`/`torch` 之前）设置环境变量 `HF_HUB_DISABLE_PROGRESS_BARS=1`、`TQDM_DISABLE=1`、`TOKENIZERS_PARALLELISM=false`，配置 root logging 仅输出到 `sys.stderr`；
   - 在初始化/调用 `QwenEmbeddingProvider` 与 `BgeRerankerProvider` 期间用上下文锁保护将 `sys.stdout`（乃至底层打印）安全导向 `sys.stderr`，确保 MCP JSON-RPC 仅独占真实 `stdout`。
2. **启动延迟策略（防客户端 `initialize` 超时）**：
   - `stdio` 模式默认采用**模型懒加载**：启动时仅快速连接 PG（轻量）与构造 Milvus 客户端，`initialize` 与纯 PG 的 `probe_design_constraints` 在百毫秒内响应；仅当收到首次 `query_design_context` 时才在 `asyncio.Lock` 下加载 Qwen3 + BGE 模型（后续同会话直接复用）；
   - 提供 `--eager-load` 可选参数供需要启动预热的用户开启；HTTP 模式默认 `--eager-load`。

---

## 6. 个人开发配置、Compose 与开箱文档

### 6.1 精简配置（`src/strata/config.py`）
所有环境变量均有开箱即用本机默认值（零必填密钥！）：
- `STRATA_POSTGRES_DSN`（默认 `postgresql://strata:strata@127.0.0.1:15432/strata`）
- `STRATA_MILVUS_URI`（默认 `http://127.0.0.1:29530`）
- `STRATA_DOCS_DIR`（默认 `./docs`）
- `STRATA_DATA_DIR`（默认 `~/.local/share/strata` 或 `./.strata-data`，存放物化文件，脱离 KEP `data/snapshots/`）
- `STRATA_PROBE_MAP_PATH`（可选，默认 `None` 或自动探测 `.strata/probe_map.yaml` / `data/probe_map.yaml`）
- `STRATA_TOKEN_BUDGET`（默认 `1800`）、`STRATA_RERANK_MIN_SCORE`（默认 `0.35`）、`STRATA_INCLUDE_ALTERNATIVES`（默认 `true`）
- `STRATA_EMBEDDING_DEVICE`（默认 `cuda`）、`STRATA_RERANKER_DEVICE`（默认 `cuda`）
- `STRATA_MCP_HOST`（默认 `127.0.0.1`）、`STRATA_MCP_PORT`（默认 `8080`）、`STRATA_MCP_MOUNT_PATH`（默认 `/mcp`）
- 可选 LLM 路由/复核开关（默认全 `false`）。

### 6.2 个人开发 Compose（`deploy/docker-compose.yml`）
- 仅保留本机基础设施：`postgres`（`127.0.0.1:15432`）+ `etcd` + `minio` + `milvus`（`127.0.0.1:29530`），单默认网络，**无 Redis、无 ingress、无 agent-sandbox、无必填 JWT 密钥**；
- 明确标注仅绑定 `127.0.0.1` 供本机个人开发使用。

### 6.3 个人项目 `AGENTS.md` 与 `README.md`
- `AGENTS.md`：去掉多租户/KEP 专用约束，改为通用个人项目开发指引（修改核心模块/架构边界前先 `probe_design_constraints`，存在约束再按需 `query_design_context`，局部改注释/格式化零调用；按 `OK`/`INSUFFICIENT_EVIDENCE`/`EXPIRED_OR_DRAFT_ONLY`/`CONFLICT_DETECTED`/`SERVICE_ERROR` 处置）。
- `README.md`：提供 3 步上手教程 + Codex CLI（HTTP & stdio 双写法）配置示例 + Frontmatter 编写速查表。

---

## 7. 验收计划（G1–G3）

- **G1 离线单测 + 静态检查**：
  - 通用解析器单测（纯 Markdown、YAML Frontmatter、相邻 `kep.yaml` 兼容、精确行号偏移、围栏代码块、`rejected_alternatives` 分类、超 65KB 长段落自动拆分、重复 `doc_id` 拒收、越界软链拒收）；
  - 路径探针单测（frontmatter `applies_to` + 可选 `probe_map.yaml` 合并、前缀/精确/`**` glob 匹配、仅返现行未取代文档）；
  - 检索管线单测（4A 铁律、`see_also` 1-hop、`superseded_by` 取代链防环、原子预算、个人覆盖 `token_budget`/`include_alternatives` 护栏、故障收口 `SERVICE_ERROR`）；
  - MCP 双传输协议离线单测（HTTP 免鉴权 `/mcp` + `/healthz` + `-32602` + 本机 Host 防护 + L-01 超限小包；`stdio` 真实子进程或内存流校验 JSON-RPC 帧零污染 + 懒加载行为）；
  - `ruff check src tests`、`mypy src` 全绿；确认 `auth.py`/`cache.py`/`pyjwt` 无残留、`vendor/AtlasRAG` 零改动。
- **G2 Compose 静态配置校验**：
  - `docker compose -f deploy/docker-compose.yml config -q` 无环境变量即通过，确认无 Redis/ingress/sandbox、所有端口仅 `127.0.0.1`。
- **G3 宿主机真栈端到端验证（Postgres + Milvus + CUDA Qwen3/BGE + 真实 Codex CLI）**：
  - 构造包含多种真实个人设计文档的临时语料（纯 Markdown 设计稿、带 `applies_to` 的 ADR、带 `see_also` 的 RFC、含 `draft` 与 `superseded_by` 取代链的文档、以及 1 份 KEP 兼容目录）；
  - 验证：`strata ingest` 首次入库 → 幂等复跑（全部 `reused`）→ 修改文档正文/状态后增量更新 → 删除文档后 `--sync` 清理且零幽灵召回；
  - 验证本机免鉴权 Streamable HTTP 服务与真实 `codex exec` 调用（`probe_design_constraints` + `query_design_context`，精确行号与 `content_sha256` 溯源）；
  - 验证 `stdio` 模式真实 MCP 客户端握手 + `probe` + `query` 全链路通过（且 `stdout` 零杂讯污染）。

---

## 8. 重点请 Advisor 评审的问题
1. **AtlasRAG 零改动更新/删档链路**：在同一 `physical_document_id` 覆盖物化文件并重跑 `DocumentBuildRunner` 时，旧 revision 的 Milvus 向量与 PG 行在 `vendor/AtlasRAG` 中如何表现？是否存在并发/孤儿向量/指纹或 `content_hash` 碰撞风险？请结合 `vendor/AtlasRAG` 源码实证把关。
2. **元数据设计取舍**：
   - 未识别的 frontmatter `status` 值应保守归为 `draft` 还是直接校验报错？
   - `applies_to` 的 `**` glob 匹配规则有哪些边界坑（如 `src/**/*.py` 匹配 `src/a.py` 与 `src/a/b/c.py`、`PurePosixPath.match` 的已知局限）？
3. **`stdio` 模式下真实 stdout 污染风险**：在 `vendor/AtlasRAG` 加载 `QwenEmbeddingProvider` / `BgeRerankerProvider`（底层调用 `torch`/`transformers`/`huggingface_hub`/`pymilvus`）时，是否会向 OS fd 1（而不仅是 Python `sys.stdout`）写出内容？如果会，最干净无副作用的防护方案是什么？
4. **Milvus collection / 多个人项目共存**：不改 `vendor/AtlasRAG` 的前提下，个人用户若在不同目录切换不同项目文档，是否有简单干净的隔离方式（例如在配置中确认 `STRATA_MILVUS_COLLECTION` 或 PG schema 隔离），还是保持单工作区单库并文档说明即可？请从反过度设计角度给出建议。
5. **与 `main` 分支的关系及任何隐藏遗漏**：以上设计是否还有过度设计或遗漏的关键边界？
