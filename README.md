# Strata

Strata 为 Coding Agent 提供只读 MCP 服务，按用户权限和目标代码版本返回可追溯的工程设计条款。仓库也提供一套独立的评测工具，比较直接解题与额外提供完整适用规范两种条件。

## 先看实验

在检出或解压目录运行。第一条命令只依赖 Python 3.11 标准库。后两条在 Linux 运行，不需要任何凭据、模型、Docker 或数据库。

```bash
python3.11 -I -B -S delivery/recount.py
python3.11 -I -B -S delivery/bank.py selftest
python3.11 -I -B -S tests/test_public_delivery.py
```

**阶段 3 尚未放行。** 旧题的 Sol 原生组与 Oracle 组分别通过 6/8、8/8，两次差异均为空提交。旧题 Flash 有 6 个故障。新题 Flash 补充组共 15 位，冻结判分中只有 1 对可以比较功能。事后诊断不改变主判。P2.5 在题库冻结前停止，没有正式运行分母。直接给出条款的实验无法验证 Strata 自动检索的收益。

- [实验方法、逐位结果与复算边界](docs/experiments.md)
- [干净环境开发与 Codex Cloud 交接](docs/cloud-handoff.md)
- [私有候选建库、校验及匿名导出](docs/private-intake.md)
- [归档与提交核对](docs/release.md)
- [项目设计](docs/strata_design_v0_3.md) · [AtlasRAG 基线勘察](docs/atlasrag-recon.md) · [Go 判题器](docs/p2_1_oracle_benchmark.md)

## 开发与服务

使用 Linux、Python 3.11 和独立虚拟环境。在已准备好依赖缓存的干净目录，可先运行最小评测单元。完整开发和外部资源准备另见[开发说明](docs/cloud-handoff.md)。

```bash
python3.11 -I -B -S delivery/bootstrap.py eval
HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q tests/test_oracle_benchmark.py tests/test_flash25_design.py
```

完整开发固定使用 [Melon235/AtlasRAG](https://github.com/Melon235/AtlasRAG/tree/ddaddf0eed61d936b47e82b62f40b1addef3fbb3)，路径为 `vendor/AtlasRAG`。M1 快照入库要求迁移至 `20261207_0003` 的 PostgreSQL、Milvus v2 ACL collection、本地 Qwen 模型及已核验的语料。仅在单独授权的开发环境配置服务连接后运行。新建文档默认拒绝读取，入库返回观察编号和物理版本复用结果。

```bash
HF_HUB_OFFLINE=1 .venv/bin/python -m strata.ingestion.ingest_snapshot --manifest data/snapshots/manifest.json
```

`STRATA_MILVUS_URI` 默认指向 `http://127.0.0.1:29530`，`STRATA_EMBEDDING_DEVICE` 默认使用 `cpu`。可用 `STRATA_KEP_SUBSET` 限制导入范围。M1 服务配置与评测授权彼此独立。
