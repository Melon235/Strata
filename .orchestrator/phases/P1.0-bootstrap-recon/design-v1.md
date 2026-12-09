# P1.0 设计稿 v1 — 仓库初始化与 AtlasRAG Step 0 源码勘察

- 所属：阶段 1（M1 最小闭环）· 子阶段 P1.0
- 权威上位文档：`docs/strata_design_v0_3.md`（下称 v0.3）。**`docs/engineering-context-mcp-design.md` 是废弃稿，禁止参考。**
- 执行协议：`.orchestrator/PROTOCOL.md`

## 1. 目标

为后续 P1.1–P1.3 打地基：建立可安装的 Strata 工程骨架，并对锁定版本的 AtlasRAG 做**有证据的源码勘察**，把“Strata 需要的能力”与“AtlasRAG 真实已有能力”逐项对齐，输出差距清单与最小改造方案。本子阶段**不写任何 Strata 业务逻辑**。

## 2. 已由 Orchestrator 准备好的环境（无需也不得重做）

| 项 | 状态 |
|---|---|
| Strata 仓库 | `/home/melon/projects/Strata`，已 `git init`（`main`，尚无提交） |
| AtlasRAG | `vendor/AtlasRAG`，分支 `strata/m1`，锁定 `atlasrag-mcp@911380c5d349db2e4c52c8393f0a0e6a05fadb8e`，可编辑安装 |
| Python | `.venv`（3.11.16），已装 AtlasRAG 锁定依赖（dev + indexing-embedding，torch 2.13.0+cu126）及 `mcp`、`pyjwt`、`pyyaml` |
| 模型 | `Qwen/Qwen3-Embedding-0.6B`、`BAAI/bge-reranker-v2-m3` 已在 `~/.cache/huggingface/hub` |
| `.gitignore` | 已存在：忽略 `.venv/`、`vendor/AtlasRAG/`、`data/snapshots/raw/`、`.orchestrator` 运行态 |

## 3. 交付物

### D1. 工程骨架
- `pyproject.toml`：项目名 `strata`，`requires-python = ">=3.11,<3.12"`，src 布局（`src/strata/`），声明运行依赖（`atlasrag`（path 指向 `vendor/AtlasRAG`，editable）、`mcp`、`pyjwt`、`pyyaml`、`pydantic`）与 dev 依赖（`pytest`、`ruff`、`mypy`）；pytest 配置沿用 AtlasRAG 的约定：默认 `-m "not integration"`，注册 `integration` marker。
- 目录骨架与空包：严格按 v0.3 §2.2 树（`src/strata/{adapters,ingestion,pipeline}/__init__.py`、`src/strata/__init__.py`、`tests/`、`data/`、`deploy/`）。**只建目录与 `__init__.py`，不建业务模块文件。**
- 1 个冒烟测试 `tests/test_smoke.py`：断言 `import strata` 与 `import atlasrag` 成功，并断言 `atlasrag` 加载自 `vendor/AtlasRAG/src`。
- 最小 `README.md`：一句话定位 + 开发环境说明（`.venv`、vendor 锁定提交）。

### D2. AtlasRAG 基线测试
- 在 `vendor/AtlasRAG` 内用 `.venv/bin/python -m pytest` 跑**默认（非 integration）测试集**，记录通过/失败/跳过数。
- 若有失败：判断是环境原因（网络、GPU、缺服务）还是代码原因，写入报告；**不要修改 AtlasRAG 来让测试通过**（本子阶段 AtlasRAG 零改动）。

### D3. 勘察报告 `docs/atlasrag-recon.md`
每一项都必须给出 `文件:行号` 证据与真实签名（类型标注原样摘录），并标注 **已有 / 部分具备 / 缺失**：

1. **整体架构与入口**：Strata 可直接调用的最高层 Python 入口（不经 HTTP）是什么——`atlasrag.mcp.service`、`application/retrieval.py`、`graphs/retrieval`、`application/rag_core.py` 之间的调用链；各需要哪些依赖注入（配置、Provider、Repository）。
2. **索引侧**：Milvus collection schema（`providers/index/schema.py`、`projection.py`）——字段清单、是否支持任意标量元数据、是否有 dense + sparse/BM25 字段；文档入库流水线（解析 → canonical → 切分 → 嵌入 → 发布）的入口与最小调用方式；Postgres 中存储的内容与 Milvus 的分工。
3. **父子段结构**：是否原生支持 parent/child（或等价的 section/chunk 层级），如何由子段回取完整父段；切分是否可以由调用方**完全自定义**（Strata 要自己按 KEP 章节切分并提供行号）。
4. **ACL 与前置过滤**：ACL 的数据模型（主体/资源/授权表达）、在检索哪一层执行（Milvus 表达式前置过滤 vs 召回后过滤）、调用方如何传入用户身份；是否支持追加自定义过滤表达式（Strata 需要 `valid_from_ts <= t < valid_to_ts`、`section_role in [...]`、`doc_id in [...]`）。
5. **混合召回与 Rerank**：语义 + BM25 的实现位置与融合方式；`symbols` 精确匹配能否通过 BM25 / 关键字字段实现；Reranker 接口、是否暴露原始分数（Strata 需要 `STRATA_RERANK_MIN_SCORE` 阈值）。
6. **缓存与撤权失效**：`mcp/cache.py`、`mcp/revalidation.py`、`providers/cache/*` 的缓存键组成；是否包含用户身份与**权限版本戳**；撤销权限后缓存如何失效。
7. **认证**：`mcp/auth.py` 的机制，是否可复用于 Strata 的 JWT（HS256，`STRATA_JWT_SECRET`）或 Strata 应自行实现。
8. **运行依赖**：启动检索所需的外部服务（Postgres/Redis/Milvus/MinIO/etcd）、`deploy/local/compose.yaml` 中的服务与端口、必需环境变量、Alembic 迁移入口；评估 GPU/内存占用。
9. **差距清单与最小改造方案**（核心产出）：对照 v0.3 §2.1、§3.2、§5.2 的 Strata 需求，表格列出：需求 → AtlasRAG 现状 → 结论（直接复用 / 适配层包装 / vendor 最小扩展 / Strata 自行实现）→ 预计改动文件。vendor 扩展必须是**最小改动**并说明如何保证原有测试不回归。
10. **对 P1.1 的建议**：`atlasrag_adapter.py` 应暴露的最小接口草案（仅签名 + 一句话职责，不实现）。

## 4. 验收标准（Gate）

- G1：`.venv/bin/python -m pytest`（Strata 根目录）通过冒烟测试。
- G2：AtlasRAG 默认测试集结果已记录；若有失败，均有归因。
- G3：`docs/atlasrag-recon.md` 第 1–10 项齐全，每条结论有 `文件:行号` 证据，无臆测签名。
- G4：Strata 仓库形成首个提交 `P1.0: bootstrap skeleton and AtlasRAG recon`；`vendor/AtlasRAG` 无改动（`git status` 干净）。

## 5. 明确不做

- 不实现 `config/auth/models/adapters/ingestion/pipeline/mcp_server` 任何业务代码。
- 不修改 `vendor/AtlasRAG`。
- 不启动 Docker、不连接外部服务、不下载 KEP 原文（P1.1 由 Orchestrator 准备）。
