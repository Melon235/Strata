# Strata Personal

Strata Personal 为本地 Coding Agent 检索 Markdown、ADR、RFC 和 KEP。两个只读 MCP 工具返回适用的设计文档及完整父段，附文件相对路径、原始行号和原文件 SHA-256。服务端提供本机回环 HTTP 和 stdio，无需凭据。

## 三步上手

1. 在 Python 3.11 环境安装本仓与 `vendor/AtlasRAG`，然后启动基础设施。以下命令适用于依赖、构建工具和模型均已预置的项目环境。底座锁定 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。
   ```bash
   uv pip install --offline --no-build-isolation --no-deps --python .venv/bin/python -e vendor/AtlasRAG -e .
   docker compose -f deploy/docker-compose.yml up -d --wait
   ```
2. 选择项目的 Markdown 根目录并同步。`ingest` 自动迁移当前 PG 库，更新新旧修订并清理确认删除的文档。
   ```bash
   export STRATA_DOCS_DIR=/absolute/path/to/project/docs
   export STRATA_DATA_DIR=/absolute/path/to/project/.strata-data
   HF_HUB_OFFLINE=1 .venv/bin/strata ingest
   .venv/bin/strata status --json
   ```
3. 沿用第 2 步的路径选择传输方式。HTTP 在启动时加载模型，stdio 在首个探针时连接 PG，首个查询时再连接 Milvus 并加载模型。
   ```bash
   HF_HUB_OFFLINE=1 .venv/bin/strata serve --transport http
   ```

以上 CLI 调用也可使用 `.venv/bin/python -m strata`。PG 和 Milvus 默认连接本机 Compose 提供的服务。已绑定的工作区需沿用最初绑定的 `STRATA_DOCS_DIR` 和 `STRATA_DATA_DIR` 绝对路径，切换到 stdio 时将同样的路径填入 Codex 配置。

### 硬件与模型

查询需要可用的本地 NVIDIA CUDA 设备和本地缓存的 Qwen3-Embedding-0.6B、BAAI/bge-reranker-v2-m3 锁定快照。BGE 固定使用 CUDA FP16，设备用 `STRATA_RERANKER_DEVICE=cuda` 或 `cuda:N`。入库可将 `STRATA_EMBEDDING_DEVICE` 设为 `cpu`，仍需两种本地 tokenizer。模型由维护者提前准备，工具运行时只读本地模型缓存。

## Codex 接入

在 Codex 的 `config.toml` 中从以下两种配置选择一种。

```toml
[mcp_servers.strata]
url = "http://127.0.0.1:8080/mcp"
```

```toml
[mcp_servers.strata]
command = "/absolute/path/to/Strata/.venv/bin/python"
args = ["-m", "strata", "serve", "--transport", "stdio"]
env = { HF_HUB_OFFLINE = "1", STRATA_DOCS_DIR = "/absolute/path/to/project/docs", STRATA_DATA_DIR = "/absolute/path/to/project/.strata-data" }
```

HTTP 支持 `127.0.0.1`、`localhost` 和 `::1`。可用 `--port` 选择独立端口，默认 8080，健康检查在 `/healthz`。用 `codex mcp list` 核对挂载。

## 多项目配置

每个项目使用独立的 PG database 或 schema、Milvus collection 和物化目录。为各项目保留一组环境变量，入库、状态查询和服务启动时使用同一组。

| 配置 | 默认值 | 建议的第二项目值 |
|---|---|---|
| `STRATA_DOCS_DIR` | `./docs` | `/work/project-b/docs` |
| `STRATA_POSTGRES_DSN` | `postgresql://strata:strata@127.0.0.1:15432/strata` | 指向已创建的独立数据库或 schema |
| `STRATA_MILVUS_URI` | `http://127.0.0.1:29530` | 同一 Milvus 实例可使用独立集合 |
| `STRATA_MILVUS_COLLECTION` | `strata_personal` | `strata_project_b` |
| `STRATA_DATA_DIR` | `./.strata-data` | `/work/project-b/.strata-data` |

首次成功预检后，PG 绑定源目录、物化目录和 Milvus 端点及集合。更换项目时切换整组配置。用 `ingest --exclude 'drafts/' 'src/**/*.md'` 或 `STRATA_EXCLUDE_GLOBS`（逗号分隔）排除文档。被排除和跳过的已入库文档保留。`--no-sync` 保留已移除路径并拒绝需要替换旧记录的身份冲突。

## Frontmatter 速查

```yaml
---
id: retry-policy
title: Retry policy
status: accepted
applies_to: [src/retry/, "tests/**/test_retry.py"]
see_also: [observability, ./backoff.md]
supersedes: old-retry-policy
version: "2.1"
---
```

| 字段 | 说明 |
|---|---|
| `id` | 独立且唯一的文档 ID。缺省按路径派生，`adr/README.md` 派生为 `adr`。 |
| `title` | 缺省取首个 H1 或原文件 stem。 |
| `status` | 缺省为 `active`。支持 active、draft、deprecated、superseded 及常见同义值。未知值归 draft 并告警。 |
| `applies_to` / `paths` | 探针匹配用的相对 POSIX 路径或 glob。尾斜杠按完整目录段匹配。 |
| `see_also`、`supersedes`、`superseded_by` | ID、相对路径或 KEP 别名。`superseded_by` 非空使来源失效，`supersedes` 只记录声明。 |
| `version` / `milestone` / `latest_milestone` | 展示版本。 |

纯 Markdown 也可直接入库。没有 Frontmatter 的 `README.md` 支持同目录 `kep.yaml`。显式设置 `STRATA_PROBE_MAP_PATH` 或 `serve --probe-map PATH` 可补充路径映射。映射 YAML 形如 `mappings: [{paths: ["src/retry/"], doc_ids: ["retry-policy"]}]`。

默认查询仅交付现行段落。显式 `mode="history"` 可读历史和草案。`include_alternatives` 和 `token_budget` 可逐次覆盖，预算范围 100–16000 tokens，超预算父段整段跳过。
