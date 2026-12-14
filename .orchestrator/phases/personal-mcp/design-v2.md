# Strata Personal（`personal` 分支）设计方案 v2

> **修订说明（v1 → v2）**：完整吸纳 `advisor-r1.md` 全部 **7 项 P0**、**4 项 P1** 及 **3 项反过度设计裁减建议**；基于 `personal@871e45b`、`vendor/AtlasRAG@ddaddf0`、`mcp==2.3.0` 的源码与离线探针实证定型。

---

## 1. 定位、范围裁剪与非目标

### 1.1 核心定位
- 分支：`personal`（从 `main@871e45b` 切出），面向**个人开发者日常本地编码**的无权限工程设计上下文 MCP 工具。
- 底座：复用 `vendor/AtlasRAG`（严格保持 `strata/m1@ddaddf0` **零改动**），支持任意个人项目的 Markdown / ADR / RFC / KEP 设计文档目录，提供**免鉴权本机回环 Streamable HTTP** 与 **`stdio`** 双传输协议。

### 1.2 彻底移除与裁减项（反过度设计）
| 裁减项 | 说明 |
|---|---|
| `src/strata/auth.py`、JWT/Bearer 鉴权、`pyjwt` 直接依赖、`PrincipalContext`、`min_token_iat`、`epochs` | 个人单机工具无需身份/撤权；Strata `pyproject.toml` 移除直接 `pyjwt` 依赖，运行路径无鉴权逻辑（P1-04） |
| `src/strata/cache.py`、Redis 服务、`StrataEvidenceCacheStore`、`write_fence`、single-flight | 零 Redis 连接与缓存依赖；仅在内部传给 `AtlasRAG.RuntimeConfig` 必需的静态占位值（不连接相应服务，P1-04） |
| `strata_kep_acl`、`strata_observations`、`strata_content_versions`、`strata_corpus_state`、Q1 受限引用剥离、`manifest.json` 冻结快照 | 全部设计文档均对本人可见；以本地文档目录为单一事实源 |
| LLM 路由（`router.py`）、LLM 冲突复核（`verifier.py`）、`CONFLICT_DETECTED` 状态与相关配置开关 | 首版仅保留确定性检索与状态/预算管线，不留无客户端支撑的死开关（采纳 R1 反过度设计裁减） |
| `strata-ingress`、三网隔离、`agent-sandbox`、后台修复/监听守护进程、发布 WAL 表 | 单写者会话锁 + 下次 `ingest` 恢复即可；接受更新中单篇文档短暂不可见 |
| `ingest --probe-map`、自动探测旧 KEP `data/probe_map.yaml`、`--sync` 冗余标志 | `probe_map` 仅由服务端显式配置读取；默认开启删档同步，仅保留 `--no-sync` 关闭开关 |

### 1.3 单工作区单库与多项目隔离约定（Q4）
- 每个个人项目使用独立配置组：`STRATA_POSTGRES_DSN`（独立 database 或 schema）、`STRATA_MILVUS_COLLECTION`（默认 `strata_personal`，与 `main` 的 `atlas_chunks` 隔离）、`STRATA_DATA_DIR`（独立物化目录，默认 `./.strata-data`）。
- 在 Strata 一侧统一将 `collection_name=config.milvus_collection` 传入 `MilvusIndexProvider(..., collection_name=...)`，覆盖读写、清理、修复与状态检查全链路，避免仅隔 PG 时因同物理文档 ID 误删其他项目向量。
- 硬件说明：`vendor/AtlasRAG` 的 `BgeRerankerProvider` 要求显式 CUDA 设备（`bge.py:79-81`），个人分支不改动 vendor，在配置和 README 中明确声明本地 CUDA 要求。

---

## 2. 通用个人设计文档解析、路径匹配与两遍预检（`src/strata/ingestion/doc_parser.py`）

### 2.1 目录扫描与预检（P0-04 / P1-02）
- 规范根目录：`docs_root = input_dir.resolve(strict=True)`，必须为已存在目录。
- 递归扫描 `*.md` / `*.markdown`（大小写不敏感，按规范相对 POSIX 路径排序）。
- 默认跳过目录：`.` 开头隐藏目录、`node_modules`、`__pycache__`、`vendor`、`dist`、`build`、`target`；支持可选 `--exclude` / `STRATA_EXCLUDE_GLOBS`（逗号分隔 POSIX glob，复用 §2.4 匹配器）。
- **严格区分扫描失败、跳过/排除与确认缺失（P0-04）**：
  - 扫描期间若任意非跳过目录/文件不可读（`PermissionError`/`OSError`），或任何命中文件（含相邻 `kep.yaml`）经 `resolve(strict=True)` 越界出 `docs_root`，**立刻中止并报错，零写库、零删档**；
  - 仅对无 I/O 错误的完整扫描记录三类集合：`admitted`（有效文档）、`skipped`（空/纯空白文件）、`excluded`（命中排除规则或默认忽略目录）；
  - 后续删档同步仅对“既不在 `admitted`/`skipped`/`excluded` 中，且确认文件系统路径已不存在”的旧记录执行，绝不把临时 `--exclude`、空文件或读失败误判为删除。
- **两遍扫描与关系解析（P0-04 / P1-02）**：
  - **第一遍**：读取并解析全部候选文件，校验 `status` 字段类型/非空性，生成全部最终 `doc_id`（显式 `id`、KEP `KEP-<num>`、或派生 ID）并检查全局唯一性——若出现任何重复（包括派生冲突如 `a.md` 与 `a/README.md` 同为 `a`），在写前立刻报错中止。同时构建全量索引表：`by_doc_id`、`by_rel_path`、`by_kep_alias`（支持 `/keps/<sig>/<num>-...`、`KEP-<num>`、纯数字 KEP 编号）。
  - **第二遍**：解析每篇文档的 `see_also`、`supersedes`、`superseded_by`（同时兼容 `kep.yaml` 中的 `see-also`/`supersedes`/`superseded-by`/`replaces`）：
    - 支持引用目标为：精确 `doc_id`、相对 `docs_root` 的路径、显式 `./` 或 `../` 相对当前文档目录的路径（校验不越界出 `docs_root`）、或 KEP 别名；
    - 命中多个目标（歧义）直接预检报错；
    - 悬空引用保留规范化原始字符串并记录 warning，不中断入库；**特别约束**：悬空的 `superseded_by` 仍保留在 `superseded_by` 数组中并使来源文档归为 `superseded`（不因目标未入库而被误当现行文档）；
    - `supersedes` 仅作正向声明元数据，绝不反向推断把旧文档自动置为失效（避免草案误杀现行文档）；
    - 将**解析归一化后的关系数组**与元数据共同计入 `metadata_hash`。

### 2.2 三级元数据提取与状态归一化（P1-01）
1. **YAML Frontmatter**（文件首行精确 `---` 起，至闭合 `---` 或 `...` 止；非合法 YAML 映射时预检报错）：
   - `id`（可选非空字符串，无控制字符，`<= 128` 字符）；缺省由相对 POSIX 路径去扩展名派生（`a/b/README.md` → `a/b`，根 `README.md` → `README`，`adr/001-auth.md` → `adr/001-auth`）；
   - `title`（可选非空字符串）；缺省取正文首个 H1，再缺省取文件名 stem；
   - `status`（可选）：
     - 缺省（未声明该键或值为 `None`）→ `doc_status="active"`, `raw_status="active"`；
     - 非字符串或空/纯空白字符串 → 预检报错（`ValueError`）；
     - 非空字符串按大小写不敏感归一化并保留原始 `raw_status`：
       - `{"active", "implemented", "implementable", "accepted", "approved", "final", "stable", "current"}` → `"active"`
       - `{"draft", "proposed", "provisional", "wip", "rfc", "in-progress", "experimental"}` → `"draft"`
       - `{"deprecated", "rejected", "obsolete", "withdrawn", "archived", "replaced"}` → `"deprecated"`
       - `{"superseded"}` → `"superseded"`
       - **其他未知非空字符串** → 保守归一化为 `"draft"`，保留 `raw_status`，并在扫描报告与 stderr 输出含文件路径和原始值的 warning（P1-01）；
     - 若 `superseded_by` 非空，最终 `doc_status` 强制归为 `"superseded"`；
   - `applies_to`（可选，别名 `paths`）：字符串或字符串列表，须通过 §2.4 路径模式校验；
   - `see_also`、`supersedes`、`superseded_by`（可选）：字符串或字符串列表；
   - `version`（可选，别名 `milestone`/`latest_milestone`）：字符串，默认 `""`。
2. **相邻 `kep.yaml` 兼容**：无 frontmatter、文件名为 `README.md` 且同目录存在 `kep.yaml`（先校验不越界出 `docs_root`）时，解析 `kep-number`（`KEP-<num>`）、`title`、`status`、`see-also`、`supersedes`、`superseded-by`/`replaces`、`latest-milestone`。
3. **纯 Markdown 无元数据**：`doc_status="active"`、`raw_status="active"`、路径派生 `doc_id`、首个 H1 或文件名派生 `title`。

### 2.3 通用 Markdown 切分、精确行号与三界限子段护栏（P0-05）
- **1-based 原始行号保真**：Frontmatter 所占全部行计入正文起始行偏移，确保 `line_start` / `line_end` 与用户本地文件行号 1:1 一致；正确处理裸空 `##` 与 `` ``` `` / `~~~` 围栏代码块。
- **章节范围与角色**：
  - 保留全部有非空内容的 H1–H4 父段（仅含标题行且紧跟下级子标题的容器标题不产出空父段；无任何标题或前置导语作为单父段保留，路径取 `(title,)`）；
  - 当父段或其任一祖先标题归一化后命中 `{"alternatives", "alternatives considered", "rejected alternatives", "considered options", "non-goals", "non goals", "out of scope", "trade-offs rejected", "备选方案", "否决方案", "非目标"}`，`section_role = "rejected_alternatives"`，其余为 `"normative"`。
- **三界限 Token + 字节安全子段切分（P0-05）**：
  - 按空行先切自然段落，对每段计算最终写入 AtlasRAG 的子段文本的三项硬上限：
    1. UTF-8 字节数 `<= 60_000`（低于 AtlasRAG `INDEX_TEXT_MAX_BYTES = 65_535`）；
    2. 本地 Qwen3 tokenizer（`add_special_tokens=True`）长度 `<= 7_800`（低于 8,192 上限）；
    3. 本地 BGE Reranker tokenizer（`add_special_tokens=True`）长度 `<= 5_500`（低于 8,192 上限且为最长 1,024 字符的 `decision_question` 预留 `> 2,600` tokens 空间）。
  - 任一自然段超限时：优先沿换行符 `\n` 贪心合并为满足三项上限的连续子段；若单个无换行超长行仍超限，则按 Unicode 字符边界二分切分并保留同一原始 `line_start == line_end`；确保所有子段 `start_char`/`end_char` 首尾无缝覆盖父段全文（精确拼接等于 `parent.content`）并通过 `AtlasRAG` `validate_chunk_set`。
  - 重排前防线：在调用 `RerankerService.rerank` 前复核实际 `(question, child.retrieval_text)` 的 BGE 编码长度 `<= 8_192`，保证运行期零未捕获截断异常。
  - 输出仍严格执行**完整父段原子预算**（绝不截断返回给 Agent 的父段）。

### 2.4 统一 POSIX 路径与分段 Glob 匹配规范（P1-01）
- 适用于 `applies_to`、`probe_map.yaml` 与 `--exclude`，不依赖有缺陷的 `PurePosixPath.match`：
  - 所有输入路径与模式必须是仓库相对 POSIX 路径：拒绝绝对路径（`/` 开头）、反斜杠 `\`、NUL 字符、以及含 `..` 或 `.` 的非法段（预检报错）；
  - 大小写敏感、全路径首尾锚定；
  - 尾斜杠目录前缀模式（如 `src/auth/`）：按完整目录段前缀匹配（命中 `src/auth/a.py`、`src/auth/sub/b.py`，**绝不命中** `src/authz/a.py`）；
  - 无通配符非尾斜杠模式（如 `src/auth` 或 `src/auth.py`）：匹配精确路径或作为目录前缀匹配其下文件（`path == pat or path.startswith(pat + "/")`）；
  - 含通配符模式按 `/` 分段解析为完整正则：`*` 匹配单段内零至多非 `/` 字符（不跨段），`?` 匹配单非 `/` 字符，独立段 `**` 匹配零至多任意路径段（含空段，故 `src/**/*.py` 对 `src/a.py`、`src/a/b.py`、`src/a/b/c.py` 均为真，对 `test/src/a/b.py` 为假；含非独立 `**` 如 `a**b` 预检报错避免歧义）。

---

## 3. 简化存储、AtlasRAG 零改动接入与可恢复同步

### 3.1 内部固定单域与空库初始化（P0-01）
- 内部常量（对外完全隐藏）：
  - `PERSONAL_DOMAIN = "strata-personal"`
  - `PERSONAL_CLASSIFICATION_LEVEL = ClassificationLevel.PUBLIC_INTERNAL`
  - `PERSONAL_CLASSIFICATION_RANK = PERSONAL_CLASSIFICATION_LEVEL.classification_rank()`（即 `0`）
  - `PERSONAL_PRINCIPALS = ("personal",)`
  - `PERSONAL_VALID_FROM_TS = 0`、`PERSONAL_VALID_TO_TS = OPEN_ENDED_TS`（`253402300799`）
  - 检索固定 `target_commit_ts = 1`、`authorized_domains = (PERSONAL_DOMAIN,)`、`classification_ceiling = ClassificationLevel.PUBLIC_INTERNAL`。
- **空库首建顺序（P0-01）**：
  1. 执行 `vendor/AtlasRAG` Alembic 迁移至 `head`（或确认表结构就绪）并 `apply_personal_schema(conn)`；
  2. 在首个构建前显式提交 `DomainSecurityRepository(conn).ensure_domain(PERSONAL_DOMAIN)`，杜绝空库首次插入 `documents` 触发 SQLSTATE `23514`；
  3. 同步初始化 `MilvusIndexProvider(..., collection_name=config.milvus_collection)` 确保目标 collection 就绪。

### 3.2 PG 侧表（`src/strata/ingestion/schema.py`，2 张业务表 + 1 张工作区绑定单行表）
```sql
CREATE TABLE IF NOT EXISTS strata_personal_workspace (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    docs_root TEXT NOT NULL,
    milvus_collection TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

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

### 3.3 单写者可恢复增量同步协议（P0-02 / P0-03 / P0-04）
- **个人版管线指纹**：在 `RuntimeConfig.part_i` 中配置独立版本号：
  - `strata_parser_version = "strata-personal-parser-v1"`
  - `strata_chunker_version = "strata-personal-chunker-v1"`
  - `strata_projection_format_version = "strata-personal-projection-v1"`
  - 任意解析/分块/投影规则变更须递增对应版本号，指纹变化自动触发重建。
- **每工作区单写者 PG 会话锁**：
  - 整次 `strata ingest`（从工作区绑定检查、扫描、构建/修复到删档清理完毕）在独立 PG 连接上持有非阻塞 `pg_try_advisory_lock(PERSONAL_INGEST_LOCK_KEY)`；若被其他并发 `ingest` 占用，立刻失败报错并退出，绝不竞争覆盖物化文件或交错删档。
- **工作区绑定检查（P0-04）**：
  - 若 `strata_personal_workspace` 为空（且 `strata_personal_docs` 为空），写入当前 `(docs_root, milvus_collection)`；
  - 若非空且 `(docs_root, milvus_collection)` 与本次调用不匹配，**拒绝执行并提示切换 `STRATA_POSTGRES_DSN` + `STRATA_MILVUS_COLLECTION` + `STRATA_DATA_DIR`**。
- **冲突重命名 / 改 ID 预检（P0-04）**：
  - 对比待入库集合与现有 `strata_personal_docs`：若存在同 `file_path` 不同 `doc_id` 或同 `doc_id` 不同 `file_path` 的冲突旧行：
    - 默认模式（`sync=True`）：先按下方**整档删除协议**安全清理冲突旧行，再入库新行；
    - `--no-sync` 模式：写前直接报错拒绝，绝不静默删旧行。
- **单文档发布与中断恢复协议（P0-02 + P0-03）**：
  1. **物化与预计算**：物化路径为 `objects/<sha256(file_path)>/doc.md`，由其派生稳定 `D = derive_document_id(...)`；以本次原始文件字节计算 `content_sha256`、`R = derive_revision_id(D, content_sha256, fingerprint)`，并基于同一份字节预计算 `ParsedPersonalDocument`、全部父/子 `ChunkRecord` 与每个子段的预期 `StrataMetadataProjection(doc_id, kep_status=doc_status, section_role, valid_from_ts=0, valid_to_ts=OPEN_ENDED_TS)`（缺项即失败）。
  2. **快速判定分支**（仅当 PG 已有同 `(doc_id, file_path)` 记录且 `published=TRUE` 时才可走快捷路径）：
     - **完全未变（`reused`）**：`(content_sha256, metadata_hash, pipeline_fingerprint, physical_document_id, physical_revision_id)` 全匹配，且 AtlasRAG `documents` 为 `READY` 且 `current_revision_id == R`（并确认安全元数据匹配 `PERSONAL_DOMAIN`/`0`/`["personal"]`）→ 直接跳过。
     - **仅纯 PG 元数据变更（`metadata_updated`）**：`content_sha256`、`doc_id`、`doc_status`、`pipeline_fingerprint`、`R`、全部章节路径/角色/索引文本均未变（仅 `title`/`applies_to`/`see_also`/`supersedes`/`superseded_by`/`version`/`raw_status` 变化），且 AtlasRAG `READY/current == R` → 单 PG 事务更新 `strata_personal_docs` 并保持 `published=TRUE`，零向量化。
     - **其余全部情形（首次入库、正文变更、指纹变更、仅 `kep.yaml` 改 `doc_status`、或上次中断留下的 `published=FALSE` 恢复）**进入统一可恢复发布链路：
  3. **可恢复发布链路（步骤 3a–3e）**：
     - **3a · 持久化待办并置不可见**：PG 事务内 `UPSERT strata_personal_docs`（写入目标 `D`、`R`、目标元数据并置 `published=FALSE`），使单篇文档在更新/中断期间绝不暴露半成品且下次重跑可精确追踪待办目标 `D/R`。
     - **3b · 原子覆盖物化文件**：在同目录以临时文件写入原始字节后 `replace` 覆盖 `objects/<sha256(file_path)>/doc.md`（移除了 `main` 只读快照拒绝覆盖同路径的限制）。
     - **3c · 按 AtlasRAG 状态构建或原地重投影**：
       - 接入个人版 `PersonalMarkdownParser`、`chunk_builder` 与 `strata_metadata_provider`（将本次待发布投影逐子段提供给候选构建、核验与修复）；
       - 检查 AtlasRAG `DocumentRepository.get_by_id(D)`：
         - 若 `status == READY` 且 `current_revision_id == R`（例如上次 vendor 已发布但侧表未提交，或仅相邻 `kep.yaml` 改 `doc_status`，或 `A→B→A` 回到原 `R`，或上次删向量中断后原文件重现）：
           - 核验 Milvus 中当前 `R` 的投影：若仅 `structured_metadata` 失配（如 `doc_status` 变更）且全部向量 chunk 均存在，调用 `upsert_structured_metadata_in_place` 并经 `iter_document_projection` 强一致核对完整期望投影；若当前向量缺失/数量不全，调用 `CurrentIndexRepairService`（携带目标投影）重建当前向量并强一致核对；
         - 若存在其他 `BUILDING` 候选：若目标 `R` 相同按阶段恢复，若目标 `R` 不同先调用 `reset_stale_candidate`，再走 `DocumentBuildRunner`（`initial_security=(PERSONAL_DOMAIN, PERSONAL_CLASSIFICATION_RANK)`）完成构建与发布；
         - 否则直接运行 `DocumentBuildRunner` 构建并发布目标 `R`。
     - **3d · 清理非当前旧修订（Milvus + PG）**：
       - 调用 `DocumentRecoveryRunner.cleanup_non_current(D)` 清理 Milvus 中所有非 `current` 的旧修订向量；**返回值必须为 `True`，否则中止且不得置 `published=TRUE`**；
       - 在随后事务中删除 PG `strata_personal_chunks`、以及 AtlasRAG `chunks` 和 `document_elements` 中属于 `D` 且 `revision_id` 不等于 `current_revision_id`（且排除任何 `building_revision_id`）的旧修订行。
     - **3e · 最终原子发布**：在同一 PG 事务内写入/校对 `(D, R)` 的 `strata_personal_chunks`，确保 AtlasRAG `update_security_metadata(D, domain_id=PERSONAL_DOMAIN, classification_rank=0, acl_principals=["personal"])`，更新 `strata_personal_docs` 全部字段并置 `published=TRUE`。
- **整档删除协议（P0-03）**：
  1. PG 事务先将该文档 `strata_personal_docs.published` 置为 `FALSE`（立刻从读取视图隐藏）；
  2. 调用 `MilvusIndexProvider.delete_document(D)`，并通过 Strong `iter_document_projection(D)` 确认该 `D` 下全部 revision 向量归零（否则中止报错，下次重跑继续清）；
  3. 同一 PG 事务内删除 `strata_personal_chunks`、`strata_personal_docs`，以及 AtlasRAG `chunks`、`document_elements`、`documents` 中该 `D` 的全部行；
  4. 删除本地物化文件 `objects/<sha256(file_path)>/doc.md`（若存在）。
- **读取一致边界**：所有 `reused` 判定、探针、字面量精确匹配、向量召回与关系扩展，均严格限定 `strata_personal_docs.published = TRUE` 且 `(physical_document_id, physical_revision_id)` 匹配 AtlasRAG `documents.current_revision_id` 且 `status = 'READY'`。

---

## 4. 确定性检索管线与双只读 MCP 工具契约

### 4.1 公开模型与状态码（`src/strata/models.py`）
- 状态码 `StrataStatus`（4 态，全部可达、无认证/死冲突态）：
  - `OK`
  - `INSUFFICIENT_EVIDENCE`
  - `EXPIRED_OR_DRAFT_ONLY`
  - `SERVICE_ERROR`
- **工具 1：`probe_design_constraints`**（`readOnlyHint=True`）
  - 入参（`extra="forbid"`）：`file_paths: tuple[RelativePosixPath, ...]`（1–20 项，经 §2.4 规范校验）。
  - 逻辑：纯 PG 查询全部已发布且现行（`doc_status == "active"` 且 `superseded_by == '{}'`）的 `strata_personal_docs`，合并文档自身 `applies_to` 与服务端显式配置的 `probe_map.yaml`（若有），按 §2.4 规则匹配。
  - 返回：`{status: "OK" | "SERVICE_ERROR", constraints: [{doc_id, title, file_path, doc_status, version, matched_paths}]}`。
- **工具 2：`query_design_context`**（`readOnlyHint=True`）
  - 入参（`extra="forbid"`）：
    - `decision_question: Nonblank`（1–1024 字符）
    - `file_paths: tuple[RelativePosixPath, ...] = ()`（0–20 项，仅作提示元数据，不截断跨模块召回）
    - `symbols: tuple[Nonblank, ...] = ()`（0–20 项，区分大小写标识符边界字面量精确匹配）
    - `mode: Literal["auto", "active", "history"] = "auto"`
    - `include_alternatives: bool | None = None`（`None` 时采用服务端配置默认 `True`）
    - `token_budget: int | None = None`（`None` 时采用服务端配置默认 `1800`；显式传入允许区间 `[100, 16000]`）
  - 确定性管线：
    1. 混合子段召回：Dense（Qwen3-Embedding-0.6B）+ BM25 + PG 区分大小写标识符边界字面量匹配 → RRF 融合 → 重排前 BGE 长度核验 → BGE Cross-Encoder Rerank → 阈值过滤（`>= rerank_min_score`，默认 `0.35`）；
    2. 完整父段回取：`ParentContextService.expand` + `strata_personal_chunks` 行号与内容核验；
    3. **4A 状态硬闸门与关系扩展（P1-02）**：
       - `is_current = (doc_status == "active" and not superseded_by)`；
       - `mode in ("auto", "active")`：仅放行 `is_current=True` 的父段；若高分命中中含已取代文档，沿 `superseded_by` 取代链（深度上限 5、防环）在**同样发布/现行/角色/阈值过滤下**检索现行替代父段；若全部命中均非现行且无现行替代，返回 `EXPIRED_OR_DRAFT_ONLY` 与 `evidences=[]`；
       - `mode == "history"`：放行全部状态，并保留 `doc_status` 与 `is_current` 标注；
       - `see_also` 1-hop 展开：从已放行父段的 `see_also` 目标中，**严格复用当前 `mode`（`active` 绝不回流 `draft`/`deprecated`/`superseded`！）、角色、发布与重排阈值**补充高分关联父段；
    4. 原子父段 Token 预算：`QwenLocalTokenCounter`，最多 3 个完整父段，首段超预算直接返回 `INSUFFICIENT_EVIDENCE`（绝不截断），后续超限整段跳过；
    5. 任何基础设施或内部异常统一收口为全空 `SERVICE_ERROR`。
  - `EvidenceItem` 字段：`doc_id`, `title`, `file_path`, `content_sha256`, `section_path`, `section_role`, `line_start`, `line_end`, `doc_status`, `version`, `is_current`, `recall_reason`, `content`。

---

## 5. 双传输协议 MCP Server 与个人 CLI（P0-06 / P0-07 / P1-03）

### 5.1 CLI（`src/strata/cli.py` + `pyproject.toml` `[project.scripts]` `strata = "strata.cli:main"`）
- `strata ingest [DOCS_DIR] [--no-sync] [--exclude GLOB ...] [--json]`
- `strata status [--json]`
- `strata serve [--transport http|stdio] [--host 127.0.0.1] [--port 8080] [--probe-map PATH] [--eager-load]`

### 5.2 解除 HTTP 耦合的共享工具层（P0-06）
- 基于 `mcp.server.mcpserver.MCPServer`（`mcp>=2.3.0,<3.0.0`），两种传输共享同一套 `MCPServer` 构建函数与直接返回业务 Pydantic 模型的工具处理函数；
- 彻底移除 `_delivery_slot`、`DeliveryGrant`、`authorization`、`AsyncExitStack` 跨 HTTP 持锁逻辑；
- `_StrictToolArgsMiddleware` 仅按工具名校验 `params.get("arguments", {})`，拒绝非法/多余字段并返回标准 JSON-RPC `-32602`（`INVALID_PARAMS`），完全不依赖任何 ASGI 上下文。

### 5.3 免鉴权回环 Streamable HTTP 模式（P0-07）
- **严格回环监听**：CLI `--host` 与环境变量 `STRATA_MCP_HOST` 合并后，仅允许回环地址（`127.0.0.1`、`localhost`、`::1`，默认 `127.0.0.1`），传入 `0.0.0.0`、`::` 或局域网/公网 IP 时在启动前直接报错拒绝；
- 保留 `TransportSecuritySettings` 本机 Host/Origin 校验、`GET /healthz`（返回 `{"status": "ok", "service": "strata-personal"}`）、请求体与响应体字节上限保护（并闭合 P1.3 `L-01`：响应超限构造 500 错误包前校验编码长度，超限时降级为 `id: null` 固定小包）；
- 默认 `--eager-load`：在 ASGI `lifespan` 启动阶段预热 PG 连接池、Milvus 客户端、Qwen3 与 BGE 模型，退出时优雅关闭。

### 5.4 `stdio` 模式（Q3 / P1-03）
- **使用 SDK 原生默认 `stdio` 管道**：直接调用 `MCPServer.run(transport="stdio")`（不传自定义流，充分利用 `mcp==2.3.0` 内置的协议 fd 复制与 `fd 1 → stderr` 重定向机制），删除手工全局 stdout 锁与重定向；
- **真正分阶段懒加载（P1-03）**：
  - 启动 `strata serve --transport stdio` 时**不导入重型 `torch`/`transformers`/`pymilvus` 库，也不连接 PG 或 Milvus**，直接注册工具进入 SDK 事件循环；
  - 调用 `probe_design_constraints` 时仅按需打开 PG 连接池并查询（即使 Milvus 未启动也能秒级返回）；
  - 仅在首次调用 `query_design_context`（或显式传入 `--eager-load`）时，才在 `asyncio.Lock` 下延迟导入并初始化 Milvus 客户端 + Qwen3 + BGE 模型（且此时 SDK 已完成 `fd 1 → stderr` 接管，同时设置 `HF_HUB_DISABLE_PROGRESS_BARS=1`、`TQDM_DISABLE=1`、`TOKENIZERS_PARALLELISM=false`、logging 仅走 `stderr`）；
  - 退出 lifespan 时统一关闭已创建的 PG/Milvus 资源。

---

## 6. 简化配置、个人 Compose 与开箱模板

### 6.1 零必填密钥配置（`src/strata/config.py`）
- `STRATA_POSTGRES_DSN`（默认 `postgresql://strata:strata@127.0.0.1:15432/strata`）
- `STRATA_MILVUS_URI`（默认 `http://127.0.0.1:29530`）
- `STRATA_MILVUS_COLLECTION`（默认 `strata_personal`）
- `STRATA_DOCS_DIR`（默认 `./docs`）
- `STRATA_DATA_DIR`（默认 `./.strata-data`）
- `STRATA_PROBE_MAP_PATH`（默认 `None`，仅显式配置时读取）
- `STRATA_TOKEN_BUDGET`（默认 `1800`，允许 `[100, 16000]`）、`STRATA_RERANK_MIN_SCORE`（默认 `0.35`）、`STRATA_INCLUDE_ALTERNATIVES`（默认 `true`）
- `STRATA_EMBEDDING_DEVICE`（默认 `cuda`）、`STRATA_RERANKER_DEVICE`（默认 `cuda`）
- `STRATA_MCP_HOST`（默认 `127.0.0.1`，仅限回环）、`STRATA_MCP_PORT`（默认 `8080`）、`STRATA_MCP_MOUNT_PATH`（默认 `/mcp`）
- `STRATA_MCP_ALLOWED_HOSTS`、`STRATA_MCP_ALLOWED_ORIGINS`、`STRATA_MCP_MAX_REQUEST_BYTES`、`STRATA_MCP_MAX_RESPONSE_BYTES`

### 6.2 个人基础设施 Compose（`deploy/docker-compose.yml`）
- 仅包含 `postgres`（`127.0.0.1:15432`）、`etcd`、`minio`、`milvus`（`127.0.0.1:29530`）；无 Redis、无 ingress、无 agent-sandbox、无必填环境变量；移除旧 `deploy/docker-compose.gpu.yml`、`deploy/Dockerfile`、`deploy/Dockerfile.dockerignore`（或明确仅保留个人开发栈，避免过期企业版容器配置误导）。

### 6.3 `AGENTS.md` 与 `README.md`
- `AGENTS.md`：更新为个人开发通用版 Tier 1 规则（先 `probe_design_constraints` 后按需 `query_design_context`，4 状态处置：`OK`/`INSUFFICIENT_EVIDENCE`/`EXPIRED_OR_DRAFT_ONLY`/`SERVICE_ERROR`）。
- `README.md`：3 步快速上手 + 多项目配置切换说明（PG DB + `STRATA_MILVUS_COLLECTION` + `STRATA_DATA_DIR`）+ Codex CLI（HTTP & stdio 双配置）+ Frontmatter 速查表 + 本机 CUDA 要求说明。

---

## 7. 验收门禁（G1–G3）

- **G1 离线单测 + 静态检查**：
  - 解析器与预检：纯 Markdown、YAML Frontmatter、相邻 `kep.yaml`、`replaces` 别名、未知非空状态归 `draft` + 告警、空/非法状态报错、精确行号、裸空 `##`、围栏代码块、`rejected_alternatives` 识别、`"x = 1\n" * 3000` 及无换行超长多字节行三界限拆段（无缝覆盖父文并通过 `validate_chunk_set`）、重复 ID（含 `a.md` vs `a/README.md` 派生冲突）与越界软链（含 `kep.yaml`）写前拒收；
  - Glob 匹配：`src/**/*.py` 对 `src/a.py`/`src/a/b.py`/`src/a/b/c.py`/`test/src/a/b.py` 依次为 `T/T/T/F`，`src/auth/` 不命中 `src/authz/`，拒绝绝对路径/`\`/`..`；
  - 关系与检索管线：两遍解析、歧义报错、悬空 `superseded_by` 仍失效、`supersedes` 不反向失效、4A 铁律、`see_also` 1-hop `active→draft` 不回流、取代链防环、原子父段预算、`include_alternatives`/`token_budget` 单次透传与越界拦截、故障收口 `SERVICE_ERROR`；
  - 双传输协议：HTTP 免鉴权、`-32602`、`GET /healthz`、拒绝 `0.0.0.0`/`::`/局域网地址、L-01 超限小包；`stdio` 真实子进程验证 Milvus 不可用时仍能完成 `initialize` 与纯 PG `probe_design_constraints` 且额外字段返 `-32602`、记录冷启动耗时；
  - 清洁度：`ruff check src tests`、`mypy src` 0 错；Strata `pyproject.toml` 无 `pyjwt` 直接依赖，源码无 `auth.py`/`cache.py`/Redis 连接；`vendor/AtlasRAG` 保持 `strata/m1@ddaddf0` 零改动。
- **G2 Compose 静态配置校验**：
  - 无任何环境变量执行 `docker compose -f deploy/docker-compose.yml config -q` 通过；核对无 Redis/ingress/sandbox，全部暴露端口限定 `127.0.0.1`。
- **G3 宿主机真栈 E2E（独立新 PG 库 + 新 `STRATA_MILVUS_COLLECTION` + CUDA Qwen3/BGE + 真实 Codex CLI）**：
  - 从**完全空库**首次 `strata ingest`（无 main 预置域行）到命中查询；
  - 完整增量同步闭环：首次入库 → 复跑全 `reused` → 修改正文/状态/关系增量更新 → `A→B→A` 回退原内容 → 删除文档清理且零幽灵召回；
  - 故障注入与防误删：注入 vendor 发布后中断、重投影中中断、删向量后中断后重跑恢复（断言仅目标 R 可见、旧向量归零、再跑才计 `reused`）；验证并发 `ingest` 被会话锁拒绝；验证换根目录、越界软链、不可读子目录、`--exclude` 临时排除均无误删；
  - 双传输实测：宿主机免鉴权 HTTP 服务 + 真实 `codex exec` 双工具调用命中精确行号与 `content_sha256`；无辅助真实 `stdio` 客户端子进程握手 + `probe_design_constraints` + `query_design_context` 全通且 `stdout` 零杂讯。
