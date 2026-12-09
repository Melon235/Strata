# P1.0 设计稿（定稿 v2 / final）— 仓库初始化与 AtlasRAG Step 0 源码勘察

- 所属：阶段 1（M1 最小闭环）· 子阶段 P1.0
- 权威上位文档：`docs/strata_design_v0_3.md`（下称 v0.3）。**`docs/engineering-context-mcp-design.md` 是废弃稿，禁止参考、禁止提交。**
- 执行协议：`.orchestrator/PROTOCOL.md`
- 评审变更记录（吸收 `advisor-r1.md` 全部 6 条建议，收敛定稿）：
  - **#01 (P0)**：在 D3.2–D3.3 增补 KEP-3329 端到端映射示例（逻辑 KEP → 去重键 → 物理 document/revision → parent/child、重复导入、状态变更跨时间边界可见性、blob 与 1-based 行号回溯）。
  - **#02 (P0)**：改写 D3.1 与 D3.5，对比真实候选调用链，明确绕过 MCP 默认 `0.5` 门槛、在判空/父段选择前获取已授权逐子段 rerank 分数的接入点，并以“最高分 0.40 vs 阈值 0.35”用例追踪全路径与授权复核保留点。
  - **#03 (P0)**：将 D3.10 扩展至覆盖 P1.1 与 P1.2 全部授权读取路径（入库、探针元数据、子段召回、父段及关联/替代 KEP 回取），并用甲/乙双用户、切面内草案 active vs history、撤权后缓存复核三个样例验证。
  - **#04 (P0)**：升级 G1，增加用 `setuptools.build_meta.build_wheel` 在临时目录离线构建 wheel 并从仓库外隔离验证 `strata` 及全部子包可导入的硬验收。
  - **#05 (P1)**：明确 D2 使用绝对解释器路径 `/home/melon/projects/Strata/.venv/bin/python -m pytest`，G2 区分用例失败基线与收集/执行中断，G4 核对 `vendor/AtlasRAG` 分支、完整 SHA 与工作区干净。
  - **#06 (P1)**：校准 D3/G3 证据规则（已有接口附原签名、缺失项列查阅点与限制处、拟议签名标草案、运行依赖分必需/可选、资源占用无实测记“未测”）。

---

## 1. 目标

为后续 P1.1–P1.3 打地基：建立可离线构建安装的 Strata 工程骨架，并对锁定版本的 AtlasRAG 做**有源码证据的只读勘察**，把“Strata 需要的能力”与“AtlasRAG 真实已有能力”逐项对齐，输出差距清单与最小改造方案。本子阶段**不写任何 Strata 业务逻辑，不修改 `vendor/AtlasRAG`**。

## 2. 已由 Orchestrator 准备好的环境（无需也不得重做）

| 项 | 状态 |
|---|---|
| Strata 仓库 | `/home/melon/projects/Strata`，已 `git init`（`main`，已绑定远端 `origin`，尚无提交） |
| AtlasRAG | `vendor/AtlasRAG`，分支 `strata/m1`，锁定 `atlasrag-mcp@911380c5d349db2e4c52c8393f0a0e6a05fadb8e`，已可编辑安装至 `.venv` |
| Python | `/home/melon/projects/Strata/.venv/bin/python`（3.11.16），已装 AtlasRAG 锁定依赖（dev + indexing-embedding，torch 2.13.0+cu126）、`setuptools==84.0.0`、`wheel==0.46.3` 及 `mcp`、`pyjwt`、`pyyaml`（注意：无 `pip`、无 `build` 包，且沙箱无网络） |
| 模型 | `Qwen/Qwen3-Embedding-0.6B`、`BAAI/bge-reranker-v2-m3` 已在 `~/.cache/huggingface/hub` |
| `.gitignore` | 已忽略 `.venv/`、`vendor/AtlasRAG/`、`data/snapshots/raw/`、`build/`、`dist/`、`docs/engineering-context-mcp-design.md` 及 `.orchestrator/` 运行态 |

## 3. 交付物

### D1. 工程骨架
- `pyproject.toml`：
  - 项目名 `strata`，`requires-python = ">=3.11,<3.12"`，`[build-system]` 使用 `requires = ["setuptools>=83.0.0,<85.0.0"]` 与 `build-backend = "setuptools.build_meta"`，显式配置 src 布局包发现（`where = ["src"]`，`include = ["strata*"]`）。
  - 声明运行依赖：`atlasrag>=1.0.0`、`mcp>=1.20`、`pyjwt>=2.10`、`pyyaml>=6`、`pydantic>=2.12.0,<3.0.0`；并通过 `[tool.uv.sources]` 将 `atlasrag` 指向 `{ path = "vendor/AtlasRAG", editable = true }`（确保 wheel METADATA 标准合法且与 `uv` 兼容）。
  - 声明 dev 依赖组：`pytest`、`ruff`、`mypy`。
  - `[tool.pytest.ini_options]` 沿用 AtlasRAG 约定：`testpaths = ["tests"]`，`pythonpath = ["src"]`，默认 `-m "not integration"`，注册 `integration` marker。
- 目录骨架与空包：按 v0.3 §2.2 树创建 `src/strata/__init__.py`、`src/strata/adapters/__init__.py`、`src/strata/ingestion/__init__.py`、`src/strata/pipeline/__init__.py`，以及 `tests/`、`data/.gitkeep`、`deploy/.gitkeep`。**只建目录与 `__init__.py`，不建业务模块文件。**
- 冒烟测试 `tests/test_smoke.py`：断言 `import strata`、`strata.adapters`、`strata.ingestion`、`strata.pipeline` 与 `import atlasrag` 成功，且 `atlasrag.__file__` 位于 `vendor/AtlasRAG/src`。
- 最小 `README.md`：一句话定位 + 开发环境说明（`.venv` 路径、vendor 锁定提交 `911380c5d349db2e4c52c8393f0a0e6a05fadb8e`、阶段 1 范围）。

### D2. AtlasRAG 基线测试
- 在 `/home/melon/projects/Strata/vendor/AtlasRAG` 目录下运行：
  `/home/melon/projects/Strata/.venv/bin/python -m pytest`
- 在报告中记录：vendor HEAD SHA、退出码、`passed / failed / skipped / deselected / error` 计数，以及首个失败或收集错误详情。
- 区分两种状态：
  - 完整跑完（即使含可归因失败）→ 记录为“带失败基线”并逐项归因（环境/网络/服务 vs 代码）；
  - 收集或执行阶段中断 → 明确标为“基线未完成”，列出阻塞原因及供 Orchestrator 复跑的命令。
- **严禁修改 `vendor/AtlasRAG` 来让测试通过。**

### D3. 勘察报告 `docs/atlasrag-recon.md`
证据规范：
- 已存在且拟调用的接口：必须附相对 `vendor/AtlasRAG/src/atlasrag/` 的 `文件:行号` 与原样函数/模型签名；
- 缺失能力：列出实际查阅的入口、限制它的具体模型或调用点（`文件:行号`），不编造签名；
- 拟议适配层签名：单独标明为“草案”；
- 运行依赖：按 M1 实际路径区分“必需”与“可选”；资源用量注明已有配置或测量出处，无实测则记“未测”（本阶段不做部署或压测）。

必须覆盖以下 10 项：

1. **候选检索入口对比与接入点选型**：
   - 分别列出 `atlasrag.mcp.service`、`application/retrieval.py`、`graphs/retrieval`、`application/rag_core.py` 的真实调用路径与依赖注入需求，**不将其混为一谈**。
   - 选出 P1.2 能够在固定判空门槛（如 MCP 默认 `0.5`）、数量限制和父段选择之前，拿到**已授权、逐子段 Rerank 分数**的接入点，并说明选用该入口后哪些授权复核逻辑必须保留。
2. **索引侧与快照/去重/状态演进模型**：
   - Milvus collection schema（`providers/index/schema.py`、`projection.py`）：完整字段清单、标量过滤能力、dense + sparse/BM25 字段现状；Postgres 与 Milvus 的分工；入库流水线最小入口。
   - **实例追踪（以 KEP-3329 为例）**：给出逻辑 KEP → v0.3 §3.2 去重键 `(file_path, blob_sha, kep_status)` → AtlasRAG 物理 `document / revision` → `parent / child` 的对应关系；明确说明：
     1. 同一快照重复导入两次时哪些记录复用、哪些新增；
     2. 同一 README `blob_sha` 因 `kep.yaml` 状态变更产生新版本时，现有 `current_revision_id` 机制是否会导致旧时间切面不可见，应如何建模规避；
     3. 时间边界两侧（`t < valid_from_ts`、`valid_from_ts <= t < valid_to_ts`、`t >= valid_to_ts`）分别读到哪一份；
     4. 冻结 `manifest.json` / `kep.yaml` 各提供哪些字段、黑名单章节在何处剔除；现有接口无法承载的字段记入第 9 项。
3. **父子段结构与行号溯源**：
   - 原生 parent/child（或 section/chunk）存储结构与子段回查完整父段的方式；是否允许 Strata 绕过默认切分器、直接注入自定义 KEP 章节父子段。
   - 核对 `SourceAnchor` 等证据模型能否承载 Markdown `blob_sha` 与 1-based `line_start` / `line_end`，缺失部分记入第 9 项。
4. **ACL、前置过滤与元数据防泄露**：
   - ACL 数据模型（域、密级、主体、revision）、在 Milvus 表达式前置过滤 vs 召回后复核的执行点、调用方如何传入可信主体。
   - 是否支持追加组合前置过滤表达式：`valid_from_ts <= target_commit_ts < valid_to_ts`、`section_role in [...]`、`doc_id in [...]`、`kep_status` 等。
5. **混合召回、BM25 与 Rerank 阈值追踪**：
   - 语义 + BM25 实现位置与融合方式；`symbols` 精确匹配的实现方式；Reranker 接口与原始分数暴露点。
   - **边界追踪实例**：跟踪“最高子段 Rerank 分为 `0.40`、Strata 阈值 `STRATA_RERANK_MIN_SCORE=0.35`”这一用例，指明在选定接入点中：阈值过滤、按 `parent_id` 去重、拉取完整父段正文、以及授权复核各自发生在哪一步。
6. **缓存与撤权失效**：
   - `mcp/cache.py`、`mcp/revalidation.py`、`providers/cache/*` 的缓存键组成（是否含用户主体、切面参数、权限版本戳）。
   - 撤销用户对某篇 KEP 的访问权后，缓存命中在何处、依据什么重新裁决并立即失效。
7. **认证**：
   - `mcp/auth.py` 现有机制；评估是否复用于 Strata 的 HS256 JWT（`STRATA_JWT_SECRET`）或由 `src/strata/auth.py` 独立实现。
8. **运行依赖与资源评估**：
   - 列出 M1 必需 vs 可选的外部服务（Postgres/Redis/Milvus/MinIO/etcd/SearXNG）、`deploy/local/compose.yaml` 端口、必需环境变量与 Alembic 迁移入口；资源占用标明出处或记“未测”。
9. **差距清单与最小改造方案（核心产出）**：
   - 表格映射 v0.3 §2.1、§3.2、§4、§5.2 全部需求 → AtlasRAG 现状（已有 / 部分具备 / 缺失）→ 处置方式（直接复用 / 适配层包装 / vendor 最小扩展 / Strata 自行实现）→ 预计改动文件与不破坏原测试的保障策略。
10. **P1.1 / P1.2 适配层最小接口草案（`atlasrag_adapter.py`）**：
    - 在同一张表中列出五类操作的最小调用签名草案（标明为草案）与预期观察：
      1. 快照入库（自定义父子段 + 元数据写入）
      2. 探针元数据读取（不走向量召回，读取授权 KEP 标题/状态/里程碑）
      3. 子段混合召回与逐子段 Rerank
      4. 父段完整正文回取
      5. 关联（`see_also`）与取代（`superseded_by`）KEP 同权限回取
    - 每种读取均标明：可信主体、目标时间切面、授权检查点。
    - 给出三个推演样例的预期行为与检查点：
      - **样例 A（T1/T3 权限隔离）**：甲可读 3329 & 3939、乙仅可读 3329，探针标题与 `see_also`/`superseded_by` 关系 ID 如何对乙彻底剔除；
      - **样例 B（T4 4A 草案闸门）**：同一时间切面内存在一份甲有权查看的草案，`active` 返回空正文（`EXPIRED_OR_DRAFT_ONLY`）、`history` 返回授权原文及状态标注；
      - **样例 C（T6 撤权缓存）**：甲命中缓存后撤掉 3939 权限，二次查询依据何处重新裁决。

## 4. 验收标准（Gate）

- **G1（离线可构建与可安装性）**：
  1. 用预装 `setuptools.build_meta` 在临时目录（如 `/tmp/strata-wheel-check`）离线构建 Strata wheel，检查 wheel 内 `METADATA` 含 D1 全部运行依赖，且打包包含 `strata` 及 `adapters`、`ingestion`、`pipeline` 三个子包；
  2. 从仓库外工作目录（如 `/tmp`）使用 `/home/melon/projects/Strata/.venv/bin/python -I` 仅将该 wheel 插入 `sys.path`（不挂仓库 `src/`），导入 `strata` 及三个子包并断言 `__file__` 来自该 wheel，同时断言 `atlasrag.__file__` 来自锁定 `vendor/AtlasRAG/src`；
  3. 在 Strata 根目录运行 `/home/melon/projects/Strata/.venv/bin/python -m pytest`，`test_smoke.py` 全部通过；报告中记录完整命令、退出码与测试数。
- **G2（AtlasRAG 基线）**：按 D2 完成 vendor 默认测试运行与记录，区分带失败基线与收集/执行中断并给出归因。
- **G3（勘察报告质量）**：`docs/atlasrag-recon.md` 第 1–10 项完整，严格符合 D3 证据规范，D3.10 覆盖 P1.1 & P1.2 五类读取与三样例。
- **G4（仓库清洁度与提交）**：
  - Strata 根目录形成首个提交 `P1.0: bootstrap skeleton and AtlasRAG recon`（不包含废弃稿 `docs/engineering-context-mcp-design.md`、wheel 临时文件或 `.orchestrator` 运行态）；
  - `git -C vendor/AtlasRAG branch --show-current` 为 `strata/m1`，`git -C vendor/AtlasRAG rev-parse HEAD` 等于 `911380c5d349db2e4c52c8393f0a0e6a05fadb8e`，且 `git -C vendor/AtlasRAG status --short` 为空。

## 5. 明确不做

- 不实现 `config/auth/models/adapters/ingestion/pipeline/mcp_server` 任何业务代码。
- 不修改 `vendor/AtlasRAG`。
- 不启动 Docker、不连接外部服务、不下载 KEP 原文、不执行 `git push`。
