# Strata P1.3 审查 R1 修复报告

`main` 提交 `a090e1aff5e27c001fb6c59074ff02124939130f`。提交包含下表四个代码、配置和测试文件。AtlasRAG 仍为干净的 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。本地提交未推送。

| 项目 | 修复与证据 |
|---|---|
| H-01 | `deploy/docker-compose.yml:46`、`:50` 逐文件只读挂载两个 Qwen 与三个 BGE 共享 blob。服务读取全部五项，入库经 `:215` 的别名仅挂两个 Qwen 文件。`tests/test_cache_and_mcp.py:203` 检查完整源路径、目标、只读属性和各服务的精确集合，同时检查服务态原文与整个 HF 缓存目录均未挂载。 |
| M-01 | `src/strata/cache.py:398` 在原 Redis 异常分类内用同任务 `asyncio.timeout` 读取 fence。`tests/test_cache_and_mcp.py:1002` 在 fence 读取返回前唤醒请求取消者。真实 MCP SDK 的 HIT 发布门传播取消、退出发布栈且发送零帧。MISS 写门传播取消、退出写栈、清空 single-flight 槽，`put_query` 和底层 CAS 调用均为零。`:649` 的真实超时拒发用例通过。 |
| M-02 | `deploy/Dockerfile.dockerignore:1` 保留默认排除和运行输入的精确例外，删除四个数据及 vendor 父目录的宽泛放行。`tests/test_cache_and_mcp.py:240`、`:255` 按 Docker 的父路径匹配及末条规则优先核对正反例，覆盖三份审查点名的评测与采集文件、原文路径及全部构建输入类别。项目虚拟环境未装 Docker Python SDK，测试匹配当前规则所用的路径通配符。 |

修复前的定向回归中，四项新增用例均复现失败。HIT 和 MISS 均收不到本应传播的 `CancelledError`。修复后四项全部通过。

## 离线验证

从 `/home/melon/projects/Strata` 执行。

| 命令 | 实测输出 |
|---|---|
| `.venv/bin/python -m pytest` | `collected 181 items / 36 deselected / 145 selected`，`145 passed, 36 deselected in 4.94s`，0 失败，0 告警。 |
| `.venv/bin/python -m ruff check src tests` | `All checks passed!` |
| `.venv/bin/python -m mypy src` | `Success: no issues found in 18 source files` |
| `.venv/bin/python -m pytest -q tests/test_cache_and_mcp.py -k 'compose_binds or dockerignore_keeps or fence_read_completion or final_fence_and_expiry' --tb=short` | `10 passed, 34 deselected in 2.06s` |
| `git diff HEAD^ HEAD --check` 与 `git -C vendor/AtlasRAG status --porcelain --untracked-files=all` | 均无输出。 |

Compose v5.2.0 使用占位凭据执行基础和 GPU 叠加配置校验，两次 `config -q` 均退出 0。

```bash
strata_check_env=(env STRATA_JWT_SECRET=strata-review-config-secret
  POSTGRES_PASSWORD=strata-review-config-password MINIO_ROOT_USER=strata-review-config-user
  MINIO_ROOT_PASSWORD=strata-review-config-minio-password)
"${strata_check_env[@]}" docker compose --env-file /dev/null -f deploy/docker-compose.yml \
  --profile ingest --profile eval-sandbox config -q
"${strata_check_env[@]}" docker compose --env-file /dev/null -f deploy/docker-compose.yml \
  -f deploy/docker-compose.gpu.yml --profile ingest --profile eval-sandbox config -q
```

额外用 `config --format json` 核对基础配置的默认缓存路径和 GPU 叠加下显式指定的缓存路径，均得到入库 2 项、服务 5 项精确只读文件挂载。

## 宿主机验收交接与 G2 复现更正

- 真实模型服务须保留 `STRATA_RERANKER_DEVICE=cuda`，叠加 `deploy/docker-compose.gpu.yml` 并使用可用的 NVIDIA 容器运行时。此前报告中的 CPU reranker 启动步骤作废。锁定版 BGE 在构造时要求 CUDA，初始化时检查设备可用性。见 `vendor/AtlasRAG/src/atlasrag/providers/reranker/bge.py:79`、`:110`。
- 无 GPU 的 G2 网络复跑使用明确标注的临时 Compose override，将 `strata-mcp` 入口替换为仅提供 `/healthz` 的轻量 HTTP 进程。沿用生产网络、卷和服务依赖。等 Postgres、Redis、etcd、MinIO、Milvus 就绪后，查验宿主回环和 agent 到 MCP 可达、MCP 到 `milvus:19530` 可达、agent 到同一 Milvus IP 和端口受阻。由 Orchestrator 将实际 override、命令和结果归档至 `g2-docker-isolation-r2.log`。
- 模型可读性检查从基础 Compose 用 `run --rm --no-deps --entrypoint python` 分别启动 `strata-ingest` 和 `strata-mcp` 的一次性检查进程。以镜像默认非 root 用户在锁定 snapshot 路径对 Qwen 两个文件及服务额外需要的 BGE 三个文件逐一 `open(..., "rb")` 并读取。宿主机 BuildKit 构建与实际挂载视图由 Orchestrator 验证。
- 宿主使用首轮相同的 PG、Milvus、Redis DB 15 和 CUDA 缓存，全量执行 `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -m integration tests/test_e2e_revocation.py -vv -rs`。M-03 宿主机验证与 L-01 记录保留原分诊安排。
