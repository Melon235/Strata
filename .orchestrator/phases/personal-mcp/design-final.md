# Strata Personal（`personal` 分支）设计方案 v3（准定稿）

> **修订说明（v2 → v3）**：完整闭合 `advisor-r2.md` 全部 **5 项残余 P0**（`R2-P0-01` ~ `R2-P0-05`）、**4 项 P1**（`R2-P1-01` ~ `R2-P1-04`）以及 IPv6 默认白名单、Compose 独立项目名、删档物化清理顺序与迁移 `ATLASRAG_POSTGRES_DSN` 传参细节。基线：`personal@871e45b`、`vendor/AtlasRAG@ddaddf0`、`mcp==2.3.0`。

---

## 1. 定位、裁减边界与单工作区隔离

### 1.1 核心定位
- 分支：`personal`（从 `main@871e45b` 切出），面向**个人开发者本地日常编码**的无权限工程设计上下文 MCP 工具。
- 底座：复用 `vendor/AtlasRAG`（严格保持 `strata/m1@ddaddf0` **零改动**），支持任意个人项目的 Markdown / ADR / RFC / KEP 设计文档目录，提供**免鉴权本机回环 Streamable HTTP** 与 **`stdio`** 双传输协议。

### 1.2 彻底移除与裁减项
| 裁减项 | 说明 |
|---|---|
| `src/strata/auth.py`、JWT/Bearer 鉴权、`pyjwt` 直接依赖、`PrincipalContext`、`min_token_iat`、`epochs` | 个人单机工具无需身份与令牌撤权；`pyproject.toml` 移除 `pyjwt` 直接依赖，运行路径无鉴权逻辑 |
| `src/strata/cache.py`、Redis 服务、`StrataEvidenceCacheStore`、`write_fence`、single-flight | 零 Redis 连接与缓存依赖；内部传给 `AtlasRAG.RuntimeConfig` 的未用字段保留合法静态占位值，不连接相应服务 |
| `strata_kep_acl`、`strata_observations`、`strata_content_versions`、`strata_corpus_state`、Q1 受限引用剥离、`manifest.json` | 全部文档归本人可见；以本地文档目录当前状态为单一事实源 |
| LLM 路由（`router.py`）、LLM 冲突复核（`verifier.py`）、`CONFLICT_DETECTED` 态及死开关 | 首版仅保留确定性检索与状态/原子预算管线 |
| `deploy/Dockerfile`、`deploy/Dockerfile.dockerignore`、`deploy/docker-compose.gpu.yml`、`strata-ingress`、三网隔离、`agent-sandbox` | 个人版在宿主机运行 MCP，仅保留四服务个人开发 Compose（独立项目名 `strata-personal`） |
| 后台文件监听/修复守护进程、发布 WAL 表、`ingest --probe-map`、自动探测旧 KEP `data/probe_map.yaml`、`--sync` 冗余标志 | 单写者会话锁 + 下次 `ingest` 恢复；`probe_map` 仅由服务端显式配置读取；默认开启删档同步，仅保留 `--no-sync` |

### 1.3 多项目隔离与硬件声明
- 每个个人项目通过独立配置组隔离：`STRATA_POSTGRES_DSN`（独立 database 或 schema）、`STRATA_MILVUS_COLLECTION`（默认 `strata_personal`，与 `main` 的 `atlas_chunks` 隔离）、`STRATA_DATA_DIR`（独立物化目录，默认 `./.strata-data`）。
- 在 Strata 一侧统一将 `collection_name=config.milvus_collection` 传入 `MilvusIndexProvider(..., collection_name=...)`，覆盖读写、核验、修复、清理与状态检查全链路。
- `vendor/AtlasRAG` 的 `BgeRerankerProvider` 要求显式 CUDA 设备（`bge.py:79-81`）；个人分支不改动 vendor，在配置校验与 `README.md` 中明确声明本地 CUDA 要求。

---

## 2. 通用个人设计文档解析、路径匹配与两遍预检（`src/strata/ingestion/doc_parser.py`）

### 2.1 目录扫描与预检（写前零副作用）
- 规范根目录：`docs_root = input_dir.resolve(strict=True)`，必须为已存在目录。
- 递归扫描 `*.md` / `*.markdown`（大小写不敏感，按规范相对 POSIX 路径排序）。
- 默认跳过目录：`.` 开头隐藏目录、`node_modules`、`__pycache__`、`vendor`、`dist`、`build`、`target`；支持可选 `--exclude` / `STRATA_EXCLUDE_GLOBS`（逗号分隔 POSIX glob，复用 §2.4 匹配器）。
- **严格区分扫描失败、跳过/排除与确认缺失**：
  - 扫描期间若任意非跳过目录/文件不可读（`PermissionError`/`OSError`），或任何命中文件（含相邻 `kep.yaml`）经 `resolve(strict=True)` 越界出 `docs_root`，**立刻中止并报错，写前零变更（连首次工作区绑定也不写入）**；
  - 完整无错扫描后记录三类集合：`admitted`（有效文档）、`skipped`（空/纯空白文件）、`excluded`（命中 `--exclude` 或默认跳过目录）；
  - 删档同步仅对“既不在 `admitted`/`skipped`/`excluded` 中，且确认磁盘路径 `(docs_root / rel_path)` 已不存在”的旧记录执行。
- **两遍扫描与关系解析**：
  - **第一遍**：读取并解析全部候选文件，校验 `status` 与 frontmatter 合法性，生成全部最终 `doc_id`（显式 `id`、KEP `KEP-<num>` 或路径派生 ID）并校验全局唯一性——若出现任何重复（包括 `a.md` 与 `a/README.md` 同派生为 `a`），写前报错中止。同时构建全量查找表：`by_doc_id`、`by_rel_path`、`by_kep_alias`（支持 `/keps/<sig>/<num>-...`、`KEP-<num>`、纯数字 KEP 编号）。
  - **第二遍**：解析每篇文档的 `see_also`、`supersedes`、`superseded_by`：
    - 支持目标形式：精确 `doc_id`、相对 `docs_root` 路径、显式 `./` 或 `../` 相对当前文档目录路径（须校验不越界出 `docs_root`）、或 KEP 别名；
    - 命中多个不同目标（歧义）直接预检报错；
    - 悬空引用保留规范化原始字符串并输出 warning，不阻塞入库；**悬空的 `superseded_by` 仍保留在 `superseded_by` 数组中并使来源文档归为 `superseded`**；
    - **`replaces` 方向约定（R2-P1-02）**：`kep.yaml` 中 `replaces` / `supersedes` 一律映射到 `supersedes`（仅作声明，绝不使来源文档 A 失效，也不反推旧文档失效）；`superseded-by` 映射到 `superseded_by`（非空即标记来源文档为 `superseded`）；
    - 将**解析归一化后的关系数组**与元数据共同计入 `metadata_hash`。

### 2.2 三级元数据提取与状态归一化（R2-P1-02）
1. **YAML Frontmatter**（文件首行精确 `---` 起，至闭合 `---` 或 `...` 止；非合法 YAML 映射时预检报错）：
   - `id`（可选非空字符串，无控制字符，`<= 128` 字符）；缺省按相对 POSIX 路径去扩展名派生（`a/b/README.md` → `a/b`，根 `README.md` → `README`，`adr/001-auth.md` → `adr/001-auth`）；
   - `title`（可选非空字符串）；缺省取正文首个 H1，再缺省取文件名 stem；
   - `status`（**仅当 `status` 键不存在时**默认 `doc_status="active", raw_status="active"`）：
     - 若 `status` 键存在但值为 `None`（例如 `status:` 或 `status: null`）、空串、纯空白或非字符串 → **预检直接报错（`ValueError`）**；
     - 非空字符串大小写不敏感归一化并保留 `raw_status`：
       - `{"active", "implemented", "implementable", "accepted", "approved", "final", "stable", "current"}` → `"active"`
       - `{"draft", "proposed", "provisional", "wip", "rfc", "in-progress", "experimental"}` → `"draft"`
       - `{"deprecated", "rejected", "obsolete", "withdrawn", "archived", "replaced"}` → `"deprecated"`
       - `{"superseded"}` → `"superseded"`
       - 其他未知非空字符串 → 保守归一化为 `"draft"`，保留 `raw_status`，并记录含文件路径与原始值的 warning；
     - 若 `superseded_by` 非空，最终 `doc_status` 强制归为 `"superseded"`；
   - `applies_to`（可选，别名 `paths`）：字符串或字符串列表，须通过 §2.4 路径模式校验；
   - `see_also`、`supersedes`、`superseded_by`（可选）：字符串或字符串列表；
   - `version`（可选，别名 `milestone` / `latest_milestone`）：字符串，默认 `""`。
2. **相邻 `kep.yaml` 兼容**：无 frontmatter、文件名为 `README.md` 且同目录存在 `kep.yaml`（先做越界软链校验）时，解析 `kep-number`（`KEP-<num>`）、`title`（仅作展示字段，见 §2.3）、`status`、`see-also`、`supersedes`/`replaces`（均入 `supersedes`）、`superseded-by`（入 `superseded_by`）、`latest-milestone`。
3. **纯 Markdown 无元数据**：`doc_status="active"`、`raw_status="active"`、路径派生 `doc_id`、首个 H1 或文件名 stem 派生 `title`。

### 2.3 通用 Markdown 切分、规范章节独立性与三界限子段护栏（R2-P0-05）
- **规范结构仅依赖 Markdown 字节与稳定路径（R2-P0-05）**：
  - `section_path`、`section_role`、父/子段边界与 `chunk_id` **严格仅由 `.md` 原始字节和其文件 stem 决定**，绝不依赖外部 `kep.yaml.title`；
  - 无任何标题或前置导语父段的规范 `section_path` 取 Markdown 文内首个 H1（若无 H1 则取文件 stem，如 `README` / `001-auth`）；外部 `kep.yaml.title` 仅写入 `strata_personal_docs.title` 供展示，因此只改 `kep.yaml.title` 时 `R`、父子 ID、规范路径与向量 100% 不变。
- **1-based 原始行号保真**：Frontmatter 所占全部行计入正文偏移，精确处理裸空 `##` 与 `` ``` `` / `~~~` 围栏代码块。
- **章节范围与角色**：
  - 保留全部非空 H1–H4 父段（仅含标题行且紧跟下级子标题的容器标题不产出空父段）；
  - 父段自身或其任一祖先标题归一化后命中 `{"alternatives", "alternatives considered", "rejected alternatives", "considered options", "non-goals", "non goals", "out of scope", "trade-offs rejected", "备选方案", "否决方案", "非目标"}` → `section_role = "rejected_alternatives"`，其余为 `"normative"`。
- **三界限 Token + 字节安全子段切分**：
  - 按空行先切自然段，对每段计算最终子段索引文本的三项硬上限：
    1. UTF-8 字节数 `<= 60_000`（低于 `INDEX_TEXT_MAX_BYTES = 65_535`）；
    2. 本地 Qwen3 tokenizer（`add_special_tokens=True`）`<= 7_800`（低于 8,192）；
    3. 本地 BGE tokenizer（`add_special_tokens=True`）`<= 5_500`（低于 8,192 且为查询预留充足空间）。
  - 超限时优先沿 `\n` 合并为满足三项上限的连续子段；无换行超长单行按 Unicode 字符边界二分切分并保留同一原始 `line_start == line_end`；确保子段 `start_char`/`end_char` 首尾无缝覆盖父文并通过 `AtlasRAG` `validate_chunk_set`。
  - 输出仍严格执行完整父段原子预算（绝不截断返回给 Agent 的父段）。

### 2.4 统一 POSIX 路径与分段 Glob 匹配规范
- 适用于 `applies_to`、`probe_map.yaml` 与 `--exclude`，不使用 `PurePosixPath.match`：
  - 仅接受仓库相对 POSIX 路径：拒绝 `/` 开头、反斜杠 `\`、NUL 字符、空段与 `.`/`..` 段；
  - 大小写敏感、全路径首尾锚定；
  - 尾斜杠目录前缀（`src/auth/`）：按完整目录段匹配（命中 `src/auth/a.py`，不命中 `src/authz/a.py`）；
  - 无通配符非尾斜杠模式（`src/auth` 或 `src/auth.py`）：`path == pat or path.startswith(pat + "/")`；
  - 含通配符模式按 `/` 分段编译正则：`*` 匹配单段零至多非 `/` 字符，`?` 匹配单非 `/` 字符，独立段 `**` 匹配零至多任意段（`src/**/*.py` 对 `src/a.py`/`src/a/b.py`/`src/a/b/c.py`/`test/src/a/b.py` 依次为 `T/T/T/F`；非独立 `**` 如 `a**b` 预检报错）。

---

## 3. 简化存储、工作区强绑定与可恢复同步协议

### 3.1 内部固定单域与空库初始化
- 内部常量（对外完全隐藏）：
  - `PERSONAL_DOMAIN = "strata-personal"`
  - `PERSONAL_CLASSIFICATION_LEVEL = ClassificationLevel.PUBLIC_INTERNAL`
  - `PERSONAL_CLASSIFICATION_RANK = PERSONAL_CLASSIFICATION_LEVEL.classification_rank()`（即 `0`）
  - `PERSONAL_PRINCIPALS = ("personal",)`
  - `PERSONAL_VALID_FROM_TS = 0`、`PERSONAL_VALID_TO_TS = OPEN_ENDED_TS`（`253402300799`）
  - 检索固定 `target_commit_ts = 1`、`authorized_domains = (PERSONAL_DOMAIN,)`、`classification_ceiling = ClassificationLevel.PUBLIC_INTERNAL`。
- **空库首建顺序**：
  1. 执行 `vendor/AtlasRAG` Alembic 迁移至 `head`（显式将当前 `STRATA_POSTGRES_DSN` 传入环境变量 `ATLASRAG_POSTGRES_DSN`，见 `vendor/AtlasRAG/migrations/env.py:12-19`）并执行 `apply_personal_schema(conn)`；
  2. 首个构建前提交 `DomainSecurityRepository(conn).ensure_domain(PERSONAL_DOMAIN)`；
  3. 仅在完成工作区与集合安全性校验（见 §3.3）后初始化 `MilvusIndexProvider(..., collection_name=config.milvus_collection)`。

### 3.2 PG 侧表（`src/strata/ingestion/schema.py`，1 张工作区绑定单行表 + 2 张业务表）
```sql
CREATE TABLE IF NOT EXISTS strata_personal_workspace (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    docs_root TEXT NOT NULL,
    data_dir TEXT NOT NULL,
    milvus_endpoint TEXT NOT NULL,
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
> 注：`milvus_endpoint` 为剥离任何用户名/密码后的规范端点标识（`f"{scheme.lower()}://{host.lower()}:{port}"`）。

### 3.3 单写者、安全绑定与可恢复增量同步协议（R2-P0-01 ~ R2-P0-04 / R2-P1-01）
- **个人版管线指纹**：
  - `strata_parser_version = "strata-personal-parser-v1"`
  - `strata_chunker_version = "strata-personal-chunker-v1"`
  - `strata_projection_format_version = "strata-personal-projection-v1"`
- **步骤 0 · 单写者 PG 会话锁**：
  - 整次 `ingest` 在独立 PG 会话上获取非阻塞 `pg_try_advisory_lock(PERSONAL_INGEST_LOCK_KEY)`，冲突立即失败退出。
- **步骤 1 · 锁内只读核对 + 全量预检 + 集合安全校验（R2-P0-01）**：
  1. 读取 `strata_personal_workspace`、`strata_personal_docs` 快照：
     - 若绑定存在：严格比对 `(docs_root, data_dir, milvus_endpoint, milvus_collection)` 四元组，任一失配立即报错并提示切换独立 PG DB + `STRATA_MILVUS_COLLECTION` + `STRATA_DATA_DIR`；
     - 若绑定缺失但 `strata_personal_docs` 已有业务行：拒绝接管并报错；
  2. 执行完整两遍扫描与全部文档预计算（`doc_id` 唯一性、越界校验、状态校验、关系解析、三界限子段切分与投影预计算）——**任何预检失败立即中止，不写入绑定行、不建 Milvus 集合、零落盘**；
  3. 探查目标 Milvus 集合状态（在调用 `initialize()` 自动建空集合**之前**通过 `health()` / 集合存在性检查及 `aclosing(iter_all_projection())` 取首条即关闭）：
     - 若本次为**初次绑定**（绑定缺失且无业务行），但目标 Milvus 集合已存在且非空 → **拒绝接管**（防止新 PG 误接其他项目的非空集合并删掉其向量）；
     - 若 PG 已有 `published=TRUE` 记录，但目标 Milvus 集合缺失或为空 → **拒绝进入复用分支并中止报错**，提示恢复原索引或切至独立空库重建；
  4. **步骤 1b · 冲突旧行整批判定（R2-P0-02）**：
     - 基于步骤 1 读取的同一份 `strata_personal_docs` 旧行快照，收集所有冲突旧行（同 `file_path` 异 `doc_id`、或同 `doc_id` 异 `file_path`）并按旧 `physical_document_id` 去重；
     - 逐条校验许可条件：仅当旧 `file_path` 已**确认从磁盘消失**（不在 `admitted`/`skipped`/`excluded` 且磁盘不存在），或旧 `file_path` 本次也在 `admitted` 中获准入库且明确改 ID（含同路径改 ID、双文件交换 ID）时，才允许替换；
     - 若任一冲突旧行对应路径处于 `excluded`、`skipped`、无法确认缺失，或处于 `--no-sync` 模式 → **整批写前报错中止，零删除、零写入**；
  5. **全部预检与冲突校验通过后**，若为初次绑定，才写入 `strata_personal_workspace` 单行记录并调用 `MilvusIndexProvider.initialize()` 与 `ensure_domain(PERSONAL_DOMAIN)`。
- **步骤 2 · 统一执行冲突旧行清理**：
  - 在写入新文档前，按下方**整档删除协议**先清理步骤 1b 核准的全部冲突旧行（从而 `a.md↔b.md` 交换 ID 或同路径改 ID 零 PK/UNIQUE 碰撞）。
- **步骤 3 · 逐文档发布与中断恢复（R2-P0-03 / R2-P0-04 / R2-P1-01）**：
  - 物化路径：`objects/<sha256(file_path)>/doc.md`，确定稳定 `D = derive_document_id(...)` 与 `R = derive_revision_id(D, content_sha256, fingerprint)`。
  - **快捷分支**（仅当旧快照存在同 `(doc_id, file_path)` 且 `published=TRUE` 且本轮未触发冲突删除）：
    - **完全未变（`reused`）**：`(content_sha256, metadata_hash, pipeline_fingerprint, physical_document_id, physical_revision_id)` 匹配，且 PG `documents` 为 `READY / current==R / building is None` 且安全元数据匹配，且步骤 1 已确认集合非空 → 跳过；
    - **仅纯 PG 元数据变更（`metadata_updated`）**：`content_sha256`、`doc_id`、`doc_status`、`pipeline_fingerprint`、`R`、全部规范章节路径/角色/子段文本均未变（含仅改相邻 `kep.yaml.title`），且 `READY / current==R / building is None` → 单 PG 事务更新 `strata_personal_docs` 保持 `published=TRUE`（零向量化）。
  - **统一可恢复发布链路（3a–3e）**：
    - **3a · 持久化待办并置不可见**：PG 事务 `UPSERT strata_personal_docs`（写入目标 `D`、`R` 与新元数据，置 `published=FALSE`）。
    - **3b · 原子覆盖物化文件**：同目录临时文件 `replace` 覆盖 `objects/<sha256(file_path)>/doc.md`。
    - **3c · 按 `building_revision_id` 与状态分支构建/恢复/核验（R2-P0-03 / R2-P0-04 / R2-P1-01）**：
      - 构造绑定本次预计算投影的 `PersonalMarkdownParser`、`chunk_builder` 与 `strata_metadata_provider`（不依赖 `strata_personal_docs.published=TRUE`）；
      - 读取 `stored = DocumentRepository(conn).get_by_id(D)`：
        1. **异目标候选先重置再重读**：若 `stored is not None` 且 `stored.building_revision_id is not None` 且 `stored.building_revision_id != R` → 调用 `reset_stale_candidate(D, R)`，**然后重新读取 `stored` 并从本步顶端重新分支**；
        2. **目标已是 `READY` 且 `current_revision_id == R` 且 `building_revision_id is None`**（含 vendor 已发但侧表未提交、`A→B(中断)→A` 重置后、仅改 `kep.yaml.status`、删向量中断后原文件重现）：
           - 用 Strong `iter_revision_projection(D, R)` 读取目标修订完整投影并与预期投影逐项比对（完整 `chunk_id` 键集、无重复行、非元数据字段与 `structured_metadata`）；读取本身失败直接中止；
           - 完全一致 → 跳过嵌入与更新；
           - 仅 `structured_metadata` 不同（如 `doc_status` 单改，键集无缺漏无重复）→ 调用 `upsert_structured_metadata_in_place` 并以 Strong `iter_revision_projection(D, R)` 复核完整期望投影（零重嵌入）；
           - 其余可读取投影差异（缺向量、等量错 ID、重复行、非元数据失配）→ 调用 `CurrentIndexRepairService.reconcile_current(D)`（显式传入供应本次目标投影的 `strata_metadata_provider`，满足其 `published=True` 请求），再强一致复核；
        3. **同目标候选恢复**：若 `stored is not None` 且 `stored.building_revision_id == R` → 若处于 `PARSED`/`CHUNKED`/`INDEXING` 按恢复边界 `resume`，其余可重建阶段交 `DocumentBuildRunner`；
        4. **首次构建或新修订构建**：调用 `DocumentBuildRunner`（显式传 `expected_pipeline_fingerprint=fingerprint`、`expected_revision_id=R`、`initial_security=(PERSONAL_DOMAIN, PERSONAL_CLASSIFICATION_RANK)`），**严格断言 `result.outcome == "READY"` 且返回 `(D, R)` 完全匹配**；遇到 `FAILED`、`SOURCE_MUTATED` 或任何其他结果立刻中止报错（保持 `published=FALSE`，不进入 3d/3e，不清在建候选）。
    - **3d · 发布前条件复核与 Milvus 非当前修订清理（R2-P0-04 / R2-P1-01）**：
      - 复核 PG 中 `documents.ingestion_status == 'READY'`、`current_revision_id == R`、`building_revision_id IS NULL` 且 `strata_personal_docs` 待办仍为 `(D, R)`；
      - 调用 `DocumentRecoveryRunner.cleanup_non_current(D)`，返回值非 `True` 立即中止不得发布；
      - 调用 Strong `iter_document_projection(D)` 确认整文档在 Milvus 中仅余目标修订 `R`（无旧修订残留）。
    - **3e · 单事务 PG 旧行清理与最终发布（R2-P0-04）**：
      - 在**同一 PG 事务**内：
        1. 再次锁检 `documents`（`READY`、`current_revision_id == R`、`building_revision_id IS NULL`）与 `strata_personal_docs` 待办 `(D, R)`；
        2. 清理旧修订 PG 行（排除目标 `R`）：先删 `strata_personal_chunks WHERE physical_document_id = D AND physical_revision_id <> R`，再删 AtlasRAG `chunks WHERE document_id = D AND revision_id <> R`，再删 `document_elements WHERE document_id = D AND revision_id <> R`；
        3. 写入/校对 `(D, R)` 的 `strata_personal_chunks`；
        4. 调用 `DocumentRepository(conn).update_security_metadata(D, domain_id=PERSONAL_DOMAIN, classification_rank=PERSONAL_CLASSIFICATION_RANK, acl_principals=list(PERSONAL_PRINCIPALS), updated_at=datetime.now(UTC))`；
        5. 更新 `strata_personal_docs` 全部字段并置 `published = TRUE`。
- **步骤 4 · 删档同步（默认开启，`--no-sync` 跳过）与整档删除协议**：
  - 仅针对步骤 1 确认磁盘已消失的旧记录执行**整档删除协议**（按 R2 删档收尾顺序，防中断留下孤儿物化文件）：
    1. PG 事务将 `strata_personal_docs.published` 置为 `FALSE`（立刻隐藏）；
    2. 调用 `MilvusIndexProvider.delete_document(D)`，并用 Strong `iter_document_projection(D)` 确认全部修订归零（否则中止报错，下次重跑续清）；
    3. **在 PG 最终删除前**幂等移除本地物化副本 `objects/<sha256(file_path)>/doc.md`（若删除失败则中止报错，保留不可见行供重试；绝不触碰源 `docs_root` 文件）；
    4. 同一 PG 事务内按顺序删除 `strata_personal_chunks`、`strata_personal_docs`、AtlasRAG `chunks`、`document_elements`、`documents` 中该 `D` 的全部行。
- **读取一致边界**：所有复用、探针、精确匹配、向量召回与关系扩展均限定 `strata_personal_docs.published = TRUE` 且匹配 AtlasRAG `documents(ingestion_status='READY', current_revision_id=physical_revision_id)`，并核对当前服务配置与 `strata_personal_workspace` 一致（`stdio` 纯 PG `probe` 不连 Milvus，仅核对 PG 侧绑定）。

---

## 4. 确定性检索管线与双只读 MCP 工具契约（R2-P1-03）

### 4.1 状态码与公开模型（`src/strata/models.py`）
- 状态码 `StrataStatus`（4 态）：`OK`、`INSUFFICIENT_EVIDENCE`、`EXPIRED_OR_DRAFT_ONLY`、`SERVICE_ERROR`。
- **工具 1：`probe_design_constraints`**（`readOnlyHint=True`）
  - 入参（`extra="forbid"`）：`file_paths: tuple[RelativePosixPath, ...]`（1–20 项，经 §2.4 校验）。
  - 逻辑：纯 PG 读取全部已发布且现行（`doc_status == "active"` 且 `superseded_by == '{}'`）的 `strata_personal_docs`，合并文档自带 `applies_to` 与服务端显式配置的 `probe_map.yaml`（若有），按 §2.4 匹配。
  - 返回：`{status: "OK" | "SERVICE_ERROR", constraints: [{doc_id, title, file_path, doc_status, version, matched_paths}]}`。
- **工具 2：`query_design_context`**（`readOnlyHint=True`）
  - 入参（`extra="forbid"`）：`decision_question`（1–1024 字符）、`file_paths`（0–20 项，仅作提示）、`symbols`（0–20 项，区分大小写标识符边界字面量精确匹配）、`mode: Literal["auto", "active", "history"] = "auto"`、`include_alternatives: bool | None = None`、`token_budget: int | None = None`（显式传入允许 `[100, 16000]`）。
  - **确定性分支与降级规则（R2-P1-03）**：
    1. 混合召回：Dense（Qwen3）+ BM25 + PG 区分大小写标识符边界字面量精确匹配 → RRF 融合；**任一召回分支 `UNAVAILABLE` 或融合 `pool.degraded` 直接返回全空 `SERVICE_ERROR`**；
    2. 重排前核验：逐条校验实际配对 `(decision_question, child.retrieval_text)` 经 BGE tokenizer 编码长度 `<= 8_192`；**若任一实际送排对超限，绝不静默截断，直接返回全空 `SERVICE_ERROR`**；
    3. BGE Cross-Encoder 重排：**若 `ranked.degraded` 或 `ranked.ordering != CandidateOrdering.RERANKER` 返回全空 `SERVICE_ERROR`**；跳过 `rerank_score is None` 的未评分尾部；按 `>= rerank_min_score`（默认 `0.35`）聚合父段；
    4. 父段回取（`ParentContextService.expand` + `strata_personal_chunks` 行号内容核验）与 4A 状态闸门：
       - 若高分父段集合为空 → 返回 `INSUFFICIENT_EVIDENCE`；
       - `mode in ("auto", "active")`：仅放行 `is_current = (doc_status == "active" and not superseded_by)` 的父段；对非现行且有 `superseded_by` 的文档沿取代链（深度上限 5、防环）在**同样发布/现行/角色/阈值过滤下**检索现行替代父段；仅当高分父段非空且全为非现行、又无合格现行替代父段时 → 返回 `EXPIRED_OR_DRAFT_ONLY`（`evidences=[]`）；
       - `mode == "history"`：放行全部状态并标记 `doc_status` 与 `is_current`；
       - `see_also` 1-hop 展开：复用当前 `mode`（`active` 绝不回流 `draft`/`deprecated`/`superseded`）、角色、发布与阈值过滤；
    5. 原子父段 Token 预算（`QwenLocalTokenCounter`，最多 3 个完整父段，首段超限返回 `INSUFFICIENT_EVIDENCE` 不截断，后续超限整段跳过）；
    6. 任何其他基础设施或内部异常统一收口为全空 `SERVICE_ERROR`。
  - `EvidenceItem` 字段：`doc_id`, `title`, `file_path`, `content_sha256`, `section_path`, `section_role`, `line_start`, `line_end`, `doc_status`, `version`, `is_current`, `recall_reason`, `content`。

---

## 5. 双传输协议 MCP Server 与个人 CLI（R2-P1-04）

### 5.1 CLI（`src/strata/cli.py`，`pyproject.toml` `[project.scripts]` `strata = "strata.cli:main"`）
- `strata ingest [DOCS_DIR] [--no-sync] [--exclude GLOB ...] [--json]`
- `strata status [--json]`
- `strata serve [--transport http|stdio] [--host 127.0.0.1] [--port 8080] [--probe-map PATH] [--eager-load]`

### 5.2 共享工具注册层（零 HTTP 耦合）
- 两种传输共享同一 `MCPServer` 工具注册与直接返回 Pydantic 响应的处理函数（移除 `_delivery_slot`、授权、grant、跨 HTTP 持锁）；
- `_StrictToolArgsMiddleware` 仅按工具名校验 `params.get("arguments", {})`，拒绝额外/非法字段并返回标准 JSON-RPC `-32602`（`INVALID_PARAMS`）。

### 5.3 免鉴权回环 Streamable HTTP 模式
- **严格回环监听**：合并 CLI `--host` 与 `STRATA_MCP_HOST` 后，仅允许 `127.0.0.1`、`localhost`、`::1`（默认 `127.0.0.1`），拒绝 `0.0.0.0`、`::` 与任何非回环 IP；
- 默认 Host/Origin 白名单覆盖 IPv4、`localhost` 与 IPv6 回环：`("127.0.0.1:*", "localhost:*", "[::1]:*")` 与 `("http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*")`；
- 保留 `GET /healthz`、请求/响应字节上限与 P1.3 `L-01` 修复（响应溢出构造 500 错误包前校验编码长度，超限退回 `id: null` 固定小包）；
- 默认 `--eager-load`：在 lifespan 启动阶段初始化 PG、Milvus、Qwen3 与 BGE，退出时按逆序关闭。

### 5.4 `stdio` 模式与可恢复资源生命周期（R2-P1-04）
- 直接使用 `MCPServer.run(transport="stdio")`（利用 SDK 默认管道的协议 fd 复制与 `fd 1 → stderr` 重定向），不手写全局 stdout 锁；在重依赖懒导入前设置 `HF_HUB_DISABLE_PROGRESS_BARS=1`、`TQDM_DISABLE=1`、`TOKENIZERS_PARALLELISM=false` 与 `logging` 仅写 `stderr`。
- **分阶段按需初始化与原子资源移交（R2-P1-04）**：
  - `MCPServer` lifespan 进入一次，持有服务级已移交资源的 `AsyncExitStack`（退出时按逆序关闭每个资源最多一次，覆盖 PG 连接池、Milvus 客户端、模型引用）；
  - `initialize` 阶段不导入重依赖、不连 PG/Milvus；
  - **PG 懒初始化**：`probe_design_constraints` 与 `query_design_context` 共用同一 PG 初始化方法（`_pg_lock` 内二次检查，支持首次工具直接为 `query`；创建成功才移交给 lifespan 栈，失败/取消立即清理本次新建池）；
  - **Query 重资源懒初始化**：在 `_query_lock` 内二次检查；使用局部 `AsyncExitStack` 依次创建并登记本次新增资源（Milvus 客户端 + 工作区绑定核验 + Qwen3 + BGE），**仅当全部成功后才 `pop_all()` 移交给 lifespan 栈**；
  - **失败与取消语义**：任一步普通异常立即关闭局部栈释放本次新增资源（保留已健康的 PG 连接池不破坏），工具返回全空 `SERVICE_ERROR`，随后 `probe` 仍可正常调用、`query` 可再次重试；收到 `asyncio.CancelledError` 时先清理局部栈再向外传播取消信号。

---

## 6. 简化配置、个人 Compose 与开箱文档

### 6.1 零必填密钥配置（`src/strata/config.py`）
- `STRATA_POSTGRES_DSN`（默认 `postgresql://strata:strata@127.0.0.1:15432/strata`）
- `STRATA_MILVUS_URI`（默认 `http://127.0.0.1:29530`）
- `STRATA_MILVUS_COLLECTION`（默认 `strata_personal`）
- `STRATA_DOCS_DIR`（默认 `./docs`）
- `STRATA_DATA_DIR`（默认 `./.strata-data`）
- `STRATA_PROBE_MAP_PATH`（默认 `None`，仅显式配置读取）
- `STRATA_TOKEN_BUDGET`（默认 `1800`，允许 `[100, 16000]`）、`STRATA_RERANK_MIN_SCORE`（默认 `0.35`）、`STRATA_INCLUDE_ALTERNATIVES`（默认 `true`）
- `STRATA_EMBEDDING_DEVICE`（默认 `cuda`）、`STRATA_RERANKER_DEVICE`（默认 `cuda`）
- `STRATA_MCP_HOST`（默认 `127.0.0.1`，仅限回环）、`STRATA_MCP_PORT`（默认 `8080`）、`STRATA_MCP_MOUNT_PATH`（默认 `/mcp`）
- `STRATA_MCP_ALLOWED_HOSTS`（默认 `127.0.0.1:*,localhost:*,[::1]:*`）、`STRATA_MCP_ALLOWED_ORIGINS`（默认 `http://127.0.0.1:*,http://localhost:*,http://[::1]:*`）
- `STRATA_MCP_MAX_REQUEST_BYTES`、`STRATA_MCP_MAX_RESPONSE_BYTES`

### 6.2 个人基础设施 Compose（`deploy/docker-compose.yml`）
- 显式设置 `name: strata-personal`（独立命名卷，绝不与 `main` 的 `strata-m1` 卷混用）；
- 仅包含 `postgres`（`127.0.0.1:15432`）、`etcd`、`minio`、`milvus`（`127.0.0.1:29530`），无 Redis、无 ingress、无 agent-sandbox、无必填环境变量；
- 移除旧企业版 `deploy/Dockerfile`、`deploy/Dockerfile.dockerignore`、`deploy/docker-compose.gpu.yml`，并同步将旧容器测试更新为四服务与回环端口断言。

### 6.3 `AGENTS.md` 与 `README.md`
- `AGENTS.md`：更新为个人开发通用版 Tier 1 规则（先 `probe_design_constraints` 后按需 `query_design_context`，4 态处置）。
- `README.md`：3 步上手教程 + 多项目隔离切换方法 + Codex CLI（HTTP & stdio 双配置）+ Frontmatter 速查表 + 本地 CUDA 说明。

---

## 7. 验收门禁（G1–G3）

- **G1 离线单测 + 静态检查**：
  - 解析器与预检：纯 Markdown、YAML Frontmatter、相邻 `kep.yaml`、`status:`/`status: null`/空串报错、未知非空状态归 `draft`+告警、`replaces→supersedes` 不使来源失效、`superseded-by→superseded_by`、无 H1 的 README 仅改 `kep.yaml.title` 时规范路径/R/ID 不变、`a.md` vs `a/README.md` 派生冲突拒收、越界软链（含 `kep.yaml`）拒收、`"x = 1\n" * 3000` 及无换行超长多字节行三界限拆段（无缝覆盖父文且过 `validate_chunk_set`）；
  - Glob 匹配：`src/**/*.py` 四例 `T/T/T/F`，`src/auth/` 不命中 `src/authz/`，拒绝绝对路径/`\`/`..`；
  - 检索与状态分支：两遍关系解析、歧义报错、悬空 `superseded_by` 仍失效、`see_also` 1-hop `active→draft` 不回流、取代链防环、原子预算、`include_alternatives`/`token_budget` 透传与越界拦截、实际送排配对超 8192（如 `"a b c d e f " * 860` 配 `"㍑" * 1024`）及召回 `UNAVAILABLE`/重排降级均返全空 `SERVICE_ERROR`、未评分尾部跳过、无达标父段返 `INSUFFICIENT_EVIDENCE`、仅非空且全非现行无替代返 `EXPIRED_OR_DRAFT_ONLY`；
  - 同步状态机离线单测：构建返回 `FAILED`/`SOURCE_MUTATED` 不进 3d/3e、投影新旧共存/等量错 ID/仅状态单改零嵌入、`--no-sync` 冲突拒删、排除项保护（已入库 `a.md(id=X)` 被排除时新增 `b.md(id=X)` 整批写前报错）；
  - 双传输协议：HTTP 免鉴权、`-32602`、`/healthz`、拒绝 `0.0.0.0`/`::`/局域网地址、IPv6 `[::1]:*` 白名单、L-01 超限小包；`stdio` 真实子进程测 Milvus 不可用时握手与纯 PG `probe`（记录冷启动耗时）、首次直调 `query`、重资源初始化失败回收后 `probe` 仍可用且 `query` 可重试、并发与取消清理、EOF 退出按逆序各关一次；
  - 清洁度：`ruff check src tests`、`mypy src` 0 错；Strata `pyproject.toml` 无 `pyjwt` 直接依赖，无 `auth.py`/`cache.py`/Redis 连接；`vendor/AtlasRAG` 保持 `strata/m1@ddaddf0` 零改动。
- **G2 Compose 静态配置校验**：
  - 无环境变量执行 `docker compose -f deploy/docker-compose.yml config -q` 通过；核对 `name: strata-personal`、仅四服务、无 Redis/ingress/sandbox、全部发布端口限定 `127.0.0.1`。
- **G3 宿主机真栈 E2E（独立新 PG 库 + 新 `STRATA_MILVUS_COLLECTION` + CUDA Qwen3/BGE + 真实 Codex CLI）**：
  - 从**完全空库**首次 `strata ingest` 到实际命中查询；
  - 完整同步：首次入库 → 复跑全 `reused` → 仅改 `kep.yaml.title` 零嵌入 → 仅改 `kep.yaml.status` 原地重投影零嵌入 → 修改正文更新 → `A→B→A` 回退 → 同路径改 ID / 双文件 `a.md↔b.md` 交换 ID → 删除文档零幽灵召回；
  - 故障注入与防串库：vendor 发布后中断、B 发布前中断再恢复 A（不重建 A、无 B 残留、下次复用）、重投影中断、删向量中断、并发 `ingest` 拒收、首次坏根后换根、同名异端点、新库误接旧非空集合、已有库接入空/缺失集合、排除项保护（`a.md(id=X)` 被排除时新增 `b.md(id=X)` 零误删）、越界软链与不可读子目录零误删；
  - 双传输实测：宿主机免鉴权 HTTP 服务 + 真实 `codex exec` 双工具调用命中精确行号与 `content_sha256`；无辅助真实 `stdio` 客户端子进程握手 + `probe_design_constraints` + `query_design_context` 全通且 `stdout` 零杂讯。

---

## 8. 实施备忘（定稿自 `advisor-r3.md`）

1. **ID 稳定性与物化顺序**：无 H1 文档规范路径取**原始源文件 stem**（不得取物化文件名 `doc.md`），保持 vendor `D`/`R` 派生规则；预检阶段按内存字节与预定物化路径预计算，步骤 3b 原子落盘后再构造要求文件已存在的 `SourceFile`。
2. **首次绑定事务与集合探测**：初次绑定写入 `strata_personal_workspace` 与 `DomainSecurityRepository.ensure_domain(PERSONAL_DOMAIN)` 合并在**同一 PG 事务**提交；集合探测仅将“确认不存在”视作缺失，任何连接/网络异常立即中止；`expected_pipeline_fingerprint` 与 `expected_revision_id` 传入 `BuildRequest`，`initial_security` 传入 `DocumentBuildRunner`。
3. **空候选池早退**：保留检索空候选池在重排前直接返回 `()`（正常空池排序为 `RRF` 且未降级），仅对实际送排的**非空候选池**断言 `ranked.ordering == CandidateOrdering.RERANKER`，避免把正常无命中误报为 `SERVICE_ERROR`。
