# Strata

Strata 为 Coding Agent 提供只读 MCP 服务，按用户权限和目标代码版本返回可追溯的工程设计条款。

开发使用仓库内的 Python 3.11 环境 `.venv/bin/python`，从仓库根执行 `.venv/bin/python -m pytest`。AtlasRAG 从 `vendor/AtlasRAG` 可编辑加载，锁定分支 `strata/m1` 和提交 `911380c5d349db2e4c52c8393f0a0e6a05fadb8e`。

阶段 1 将以 KEP-3329、KEP-3939 和一份草案样例打通快照入库、授权探针与正文查询、时间切面过滤、撤权缓存和 Codex 调用。P1.0 交付工程骨架与[底座勘察](docs/atlasrag-recon.md)。
