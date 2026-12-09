# Strata

Strata 为 Coding Agent 提供只读 MCP 服务，按用户权限和目标代码版本返回可追溯的工程设计条款。

开发使用仓库内的 Python 3.11 环境 `.venv/bin/python`，从仓库根执行 `.venv/bin/python -m pytest`。AtlasRAG 从 `vendor/AtlasRAG` 可编辑加载，锁定分支 `strata/m1` 和提交 `ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。

阶段 1 将以 KEP-3329、KEP-3939 和一份草案样例打通快照入库、授权探针与正文查询、时间切面过滤、撤权缓存和 Codex 调用。P1.0 交付工程骨架与[底座勘察](docs/atlasrag-recon.md)。

P1.1 入库使用已迁移到 `20261207_0003` 的 PostgreSQL、Milvus v2 ACL collection 和本地 Qwen 模型快照。配置 `STRATA_POSTGRES_DSN` 后，从 Strata 根目录运行下面的命令。

```bash
PYTHONPATH=src .venv/bin/python -m strata.ingestion.ingest_snapshot --manifest data/snapshots/manifest.json
```

`STRATA_MILVUS_URI` 默认指向 `http://127.0.0.1:29530`，`STRATA_EMBEDDING_DEVICE` 默认使用 `cpu`。`STRATA_KEP_SUBSET=3329,3939` 可限制本次导入的 KEP。新建文档默认拒绝读取，导入返回每份观察的 ID 与复用结果。
