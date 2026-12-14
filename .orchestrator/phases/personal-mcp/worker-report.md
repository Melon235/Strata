# Strata Personal 实现与验收报告

`personal` 本地提交 `49b9d7f825474abcc79016eeb1a3ae972a1c5af8`（`Personal: add local Markdown sync and dual-transport MCP`），共 45 个文件。`main` 仍指向 `871e45b2fe0bf71a6e69163cb7d5487072d5b03a`，`vendor/AtlasRAG` 在 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3` 且工作区干净。阶段过程文件留在 `.orchestrator/` 的工作区。本次提交仅在本地。

G1 离线测试 101 项通过，Ruff 与 mypy 通过。G2 在空环境下通过 Compose 静态校验。G3 的 6 项用例已收集，沙箱拒绝连接本机 PostgreSQL，真栈结果待宿主机验收。

## 完成项与代码定位

| 定稿范围 | 实现与校验位置 |
|---|---|
| §1、§6 个人版入口与部署 | `pyproject.toml:11` 移除 Strata 对 `pyjwt` 的直接依赖并保留 `mcp>=2.3.0,<3.0.0`，`pyproject.toml:18` 注册 `strata`。`src/strata/cli.py:18` 接入 `ingest`、`status`、`serve`。`deploy/docker-compose.yml:1` 设置独立项目名，`:10` 和 `:59` 为仅有的两个发布端口。`README.md` 和 `AGENTS.md` 记录使用方式、项目隔离、CUDA 前提和四态处置。 |
| §2 Markdown 解析与全批预检 | `src/strata/ingestion/doc_parser.py:168` 处理围栏、裸标题、章节继承与角色，`:258` 区分缺失和无效状态，`:273` 读取三种输入，`:371` 两遍解析关系及歧义，`:451` 对读取、源文件和 sidecar 软链、重复 ID 做写前检查，`:528`、`:571` 按 60,000 字节、7,800 Qwen tokens、5,500 BGE tokens 切分，保留完整字符覆盖和原始闭区间行号并通过 vendor 验证。`src/strata/paths.py:7`、`:19`、`:62` 提供统一 POSIX 路径校验和分段匹配。 |
| §3、§8 空库与四元组绑定 | `src/strata/ingestion/ingest.py:52` 用独立 PG 会话持有非阻塞写锁，`:67` 向 Alembic 子进程传同一 DSN，`:232` 完成全量预检、集合探测和冲突计划后才绑定。`src/strata/ingestion/schema.py:21` 以 `PUBLIC_INTERNAL.classification_rank()` 得到 `0`，`:227` 将首次绑定与 `ensure_domain` 放在同一事务。`src/strata/ingestion/ingest.py:85`、`:111`、`:118` 保留排除或跳过的旧行，拒绝 `--no-sync` 冲突和错接集合，仅将确认不存在视为缺失。 |
| §3、§8 可恢复发布与删除 | `src/strata/adapters/atlasrag_adapter.py:69`、`:106` 预计算原文路径对应的物化路径、D/R 和期望投影。`src/strata/ingestion/ingest.py:134` 原子落盘后才构造 `SourceFile`。`:171` 实现不变复用和纯 PG 元数据更新。`src/strata/adapters/atlasrag_adapter.py:228` 按 `building_revision_id` 处理候选，`:246` 区分精确复用、原地 JSON 更新和修复，`:317` 传固定安全元数据，`:320` 传构建指纹及修订号，`:334` Strong 验证整文档只剩目标修订。`src/strata/ingestion/schema.py:371` 单事务清旧行、写锚点、更新安全元数据并发布。`src/strata/ingestion/ingest.py:156` 按隐藏、向量强一致归零、移除物化副本及 PG 清理的顺序删档。 |
| §4、§8 只读检索 | `src/strata/pipeline/probe.py:29` 只访问 PG 中当前发布行并合并路径约束。`src/strata/pipeline/retrieval.py:125`、`:164` 融合 PG 精确命中、Dense 和 BM25，空池提前返回。实际送排的查询与子段配对检查 8,192 tokens 上限，仅接受 BGE 重排顺序，跳过未评分尾部。`:251` 回取完整父段并核验锚点、正文哈希及行数。`src/strata/pipeline/service.py:24`、`:53` 执行状态门、限深取代链与 1-hop。`src/strata/pipeline/budget.py:39` 固定本地 tokenizer，`:78` 按 Qwen 预算接纳最多三段完整父文。 |
| §5 HTTP 与 stdio | `src/strata/mcp_server.py:55` 在 SDK 工具入口严格校验原始参数，`:73` 共享工具注册，`:174`、`:194` 在 ASGI 发头前处理响应溢出，`:256` 接入无鉴权回环 Streamable HTTP、Host 和 Origin 白名单以及 SDK 请求限额。`src/strata/cli.py:49` 使用 SDK stdio 运行入口，`src/strata/runtime.py:27`、`:230`、`:251` 提供纯握手、按需连接 PG、原子移交重资源以及取消和 EOF 清理。 |

### 所用底座接口

- `vendor/AtlasRAG/migrations/env.py:13` 读取 `ATLASRAG_POSTGRES_DSN`。`vendor/AtlasRAG/src/atlasrag/repositories/postgres/domain_security.py:97` 声明 `DomainSecurityRepository.ensure_domain`，`vendor/AtlasRAG/src/atlasrag/repositories/postgres/documents.py:169` 声明 `DocumentRepository.update_security_metadata`。
- `vendor/AtlasRAG/src/atlasrag/domain/ingestion/source.py:124`、`:130`、`:187` 分别声明 `derive_document_id`、`derive_revision_id`、`SourceFile.from_knowledge_directory`。`vendor/AtlasRAG/src/atlasrag/services/indexing/build.py:90` 声明 `BuildResources` 的自定义 chunk builder 与投影扩展。`vendor/AtlasRAG/src/atlasrag/application/document_build.py:131` 定义接收 `initial_security` 的 runner，`vendor/AtlasRAG/src/atlasrag/graphs/indexing/contracts.py:18` 定义 `BuildRequest`。
- `vendor/AtlasRAG/src/atlasrag/services/sync/verification.py:53` 声明 `expected_current_projection`。`vendor/AtlasRAG/src/atlasrag/providers/index/milvus.py:637`、`:724`、`:742`、`:756` 分别声明原地 JSON 更新与三种 Strong 投影迭代。`vendor/AtlasRAG/src/atlasrag/application/index_sync.py:180`、`:188`、`:206` 声明恢复、清理和重置入口。`vendor/AtlasRAG/src/atlasrag/services/sync/current_repair.py:297` 声明 `reconcile_current`。
- `vendor/AtlasRAG/src/atlasrag/services/local_evidence/scope.py:172` 声明内部 `build_strata_scope`，`vendor/AtlasRAG/src/atlasrag/services/local_evidence/retrieval.py:223` 声明显式发布集混合召回。`vendor/AtlasRAG/src/atlasrag/services/local_evidence/reranking.py:46` 定义只评分候选池前段的重排语义，`vendor/AtlasRAG/src/atlasrag/services/local_evidence/parent_context.py:86` 声明完整父段回取。

## 提交文件清单

| 变更 | 文件 |
|---|---|
| 新增，13 个 | `src/strata/__main__.py`、`src/strata/cli.py`、`src/strata/ingestion/doc_parser.py`、`src/strata/ingestion/ingest.py`、`src/strata/paths.py`、`src/strata/pipeline/retrieval.py`、`src/strata/runtime.py`、`tests/conftest.py`、`tests/test_personal_integration.py`、`tests/test_personal_mcp.py`、`tests/test_personal_parser.py`、`tests/test_personal_retrieval.py`、`tests/test_personal_sync.py` |
| 修改，13 个 | `.gitignore`、`AGENTS.md`、`README.md`、`deploy/docker-compose.yml`、`pyproject.toml`、`src/strata/adapters/atlasrag_adapter.py`、`src/strata/config.py`、`src/strata/ingestion/schema.py`、`src/strata/mcp_server.py`、`src/strata/models.py`、`src/strata/pipeline/budget.py`、`src/strata/pipeline/probe.py`、`src/strata/pipeline/service.py` |
| 删除，19 个 | `data/probe_map.yaml`、`data/snapshots/manifest.json`、`deploy/Dockerfile`、`deploy/Dockerfile.dockerignore`、`deploy/docker-compose.gpu.yml`、`src/strata/auth.py`、`src/strata/cache.py`、`src/strata/ingestion/ingest_snapshot.py`、`src/strata/ingestion/kep_parser.py`、`src/strata/pipeline/router.py`、`src/strata/pipeline/verifier.py`、`tests/test_cache_and_mcp.py`、`tests/test_e2e_revocation.py`、`tests/test_ingest_dsn.py`、`tests/test_ingest_integration.py`、`tests/test_kep_parser.py`、`tests/test_probe_and_acl.py`、`tests/test_retrieval_integration.py`、`tests/test_router_and_verifier.py` |

## 离线实测

| 门禁 | 执行命令 | 输出 |
|---|---|---|
| G1 pytest | `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q` | `101 passed, 6 deselected in 12.06s`，0 失败、0 warning |
| G1 Ruff | `.venv/bin/python -m ruff check src tests` | `All checks passed!` |
| G1 mypy | `.venv/bin/python -m mypy src` | `Success: no issues found in 19 source files` |
| G1 可编辑安装 | `UV_CACHE_DIR=/tmp/strata-personal-uv uv pip install --offline --no-build-isolation --no-deps --link-mode=copy --reinstall-package strata --python .venv/bin/python -e .` | `Built strata @ file:///home/melon/projects/Strata`、`Installed 1 package in 2ms`。在 `/tmp` 执行 `.venv/bin/strata --help` 和 `.venv/bin/python -m strata --help` 的绝对路径，两次均列出 `ingest`、`status`、`serve`。 |
| G1 补充冷握手计时 | `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q tests/test_personal_mcp.py::test_cold_stdio_cli_does_not_import_heavy_providers --junitxml=/tmp/strata-personal-cold.xml -o junit_family=xunit1`（实跑 XML 采用 `/tmp` 下唯一临时文件名） | `1 passed in 2.91s`，从子进程启动至真实 SDK 握手 `0.802 s`。测试对 `torch`、`transformers`、`huggingface_hub`、`pymilvus`、`psycopg` 在握手前导入设断言。 |
| G2 Compose | `docker compose -f deploy/docker-compose.yml config -q`，再执行 `env -i PATH="$PATH" docker compose -f deploy/docker-compose.yml config -q` | 两个命令均退出 0，无输出。`config --services` 仅列 `minio`、`postgres`、`etcd`、`milvus`。`tests/test_personal_mcp.py:59` 校验项目名、四服务、无必填变量和两处回环绑定。 |
| Git | `git diff --check`、`git diff --cached --check`、`git diff HEAD^ HEAD --check`、`git -C vendor/AtlasRAG status --short --branch --untracked-files=all` | 三项 diff 检查无输出；vendor 仅输出 `## strata/m1...origin/strata/m1`。提交后 `git status --short --branch --untracked-files=no` 仅输出 `## personal`。 |
| G3 收集 | `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest --collect-only -q -m integration tests/test_personal_integration.py` | `6 tests collected in 2.29s` |
| G3 沙箱尝试 | `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -m integration tests/test_personal_integration.py -q -rs` | `6 skipped in 1.66s`。所有用例在本机 `127.0.0.1:15432` 连通性探测时收到 `PermissionError`。 |

## 假设与实现选择

- 显式 Probe Map 使用 `mappings: [{paths: [...], doc_ids: [...]}]`。匹配规则与文档的 `applies_to` 共用，默认配置无需映射文件。
- `STRATA_MILVUS_URI` 接受 HTTP(S) 端点。Milvus 数据库保持默认，项目以独立 collection 隔离。拒绝 URI 数据库路径、查询串及 fragment，使四元组中的端点和 collection 与实际访问一致。
- 文档哈希基于原始文件字节，检索文本使用 AtlasRAG 的 NFC 与 LF 规范表示。原文行号包含 Frontmatter 并以闭区间返回。
- 离线 SDK 测试在环境拒绝 asyncio 内部 socketpair 自唤醒写入时启用测试循环定时唤醒。该处理位于 `tests/conftest.py`，真实资源测试按原生 `python -m strata` 子进程运行。

## 遗留验收与需要 Orchestrator 协助

G3 在宿主机验收。使用有本地容器镜像的环境启动四服务，PG 角色需要能创建测试数据库，Milvus 需要允许创建并删除独立测试集合。提前缓存 vendor 锁定的 Qwen3 与 BGE 模型并提供可用 CUDA。完整验收包含真实 Codex CLI 与其已配置的模型账号。

```bash
cd /home/melon/projects/Strata
docker compose -f deploy/docker-compose.yml up -d --wait
HF_HUB_OFFLINE=1 \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_EMBEDDING_DEVICE='cuda' \
STRATA_TEST_RERANKER_DEVICE='cuda' \
STRATA_TEST_CODEX=1 \
/home/melon/projects/Strata/.venv/bin/python -m pytest \
  -m integration tests/test_personal_integration.py -vv -rs
```

用例覆盖完全空库和全量增量同步（`tests/test_personal_integration.py:184`）、发布前后恢复与重投影及删档中断（`:269`）、并发写入拒收和预检防串库（`:365`）、已发布库拒接空或缺失集合（`:436`）、真实回环 HTTP 与原生 stdio 证据核验（`:500`），以及 `codex exec` 双工具调用与实际行号及 SHA-256 对照（`:574`）。用例创建和清理独立 PG 数据库及 Milvus 集合。未配置 Codex 账号时可先运行前五项，完整 G3 需纳入最后一项。
