# 总结论：需修正

**只剩 M-03 的宿主命令归档未闭合。** H-01、M-01、M-02 已闭合。M-03 的 CPU 启动说明已更正，真实后端就绪和 Milvus 正反连通性都有实测记录。按 `triage-r1.md:29-33` 逐项核对，日志中缺少实际执行的宿主命令。补齐这一项即可复核，无需改业务代码。未发现本次提交引入新的高、中风险缺陷。

## 高风险必须修正

无。

## 中风险建议修正

### M-03　实测已补齐，宿主执行命令未随结果归档

- **位置**　`triage-r1.md:33`、`worker-fix-r1.md:39-44`、`g2-docker-isolation-r2.log:1-56,125-140,172-184`。
- **已核实**　修复报告明确废止 CPU reranker 启动步骤，符合 `vendor/AtlasRAG/src/atlasrag/providers/reranker/bge.py:79-81,110-111` 的 CUDA 要求。日志第 2–52 行保留了轻量 HTTP 服务、入库检查和 TCP 转发的覆盖配置。将该段经标准输入叠加至本次 Compose 重新渲染，确认网络、卷和服务依赖与基础配置相同。第 125–132 行记录五个后端全部健康。第 133–139、172–184 行记录双内网、回环入口、Agent 可访问健康端点、MCP 可连 PG、Redis 和 `milvus:19530`、Agent 访问 `172.24.0.6:19530` 及另两项后端受阻、两侧均无公网出口。
- **触发与影响**　按分诊要求复核同一 Milvus 实例的正反对照时，日志从覆盖 YAML 直接转入执行结果。第 10、37 行的 `command` 定义了容器内的 HTTP 和转发进程。档案中缺少宿主实际调用 Compose、取得 Milvus IP、执行两侧探测和逐文件读取的命令，无法从这份日志独立追溯负例 IP 如何对应正例服务。现有证据支持运行态隔离，未发现网络越权。
- **最小修正**　由 Orchestrator 将本轮实际运行的脱敏命令或原脚本附入 `g2-docker-isolation-r2.log`，保留 Compose 文件顺序、项目与 profile、IP 获取方式、两侧探测及文件读取命令。已有原脚本即可补档。若原命令已不可恢复，只需按现有覆盖配置重录 G2，并同时输出 Milvus 的服务名、解析 IP 和端口。无需重跑 G3。

## 低风险后续注意

**L-01 按分诊保留，非阻塞。** `src/strata/mcp_server.py:184-198,244-265` 未改动。收紧响应上限时，超长字符串请求 ID 仍可能使替代错误包超限。后续可在发头前检查编码长度，必要时退回带空 ID 的小型错误包。遵循 `triage-r1.md:35-36`，本轮不扩大修复范围。

## 其余采纳项复核

### H-01　已闭合

`deploy/docker-compose.yml:40-52,137-141,209-217` 精确补挂 Qwen 的 2 个共享文件和 BGE 的 3 个共享文件。MCP 使用全部 5 个，入库只用前 2 个，均为只读。未挂整个 HF 缓存或共享 blobs 目录。只有一次性入库任务保留冻结原文只读挂载，MCP 无 raw 挂载。

`tests/test_cache_and_mcp.py:203-237` 核对源、目标、只读属性和精确集合。以旧配置作对照时该测试失败。独立渲染基础、GPU 和 G2 覆盖配置，沿两层相对链接逐个检查挂载覆盖，打开本机文件并核对最终路径及大小。结果与 `g2-docker-isolation-r2.log:8,32,140-153,164-171` 的 UID 10001 记录一致，服务 **12/12**、入库 **6/6** 可读。该实测覆盖文件可读性，实际 GPU 模型启动仍须单独验收。

### M-01　已闭合

`src/strata/cache.py:398-404` 在当前任务内使用 `asyncio.timeout` 直接等待读取，消除了 Python 3.11 旧 `wait_for` 子任务完成与外部取消之间的竞争。`src/strata/cache.py:278-287,517-529` 保留超时分类、取消传播及合并槽清理。发布门与写门分别由 `src/strata/pipeline/service.py:81-93,437-455` 调用。

`tests/test_cache_and_mcp.py:1000-1060` 只在持门时唤醒取消者。HIT 先预热，再通过真实 MCP SDK 和 ASGI 入口，断言零发送。MISS 经过实际合并与写入流程，断言取消前存在合并槽，取消后退出栈、清空槽位，且未调用 put 或 CAS。PG 门与 Redis 使用离线替身。独立在内存中代入 `530e8ec` 的原函数，两例都因未抛 `CancelledError` 失败。换回本次函数，每例连续 **10/10** 通过。

另验证真实计时超时仍映射为 `DependencyTimeoutError`。写门超时返回新算结果、状态为 BYPASSED 且无预期 fence。认证、授权和 Redis 命令错误均返回全空 `AUTH_OR_SERVICE_ERROR`，四种情况均未执行 CAS。最终交付门超时、过期和轮换的两组用例亦通过，见 `tests/test_cache_and_mcp.py:646-688`。

### M-02　已闭合

`deploy/Dockerfile.dockerignore:1-32` 删除 4 个宽泛的父目录放行规则，保留 `deploy/Dockerfile:16-22` 的必要输入。`tests/test_cache_and_mcp.py:240-295` 的正反例在旧规则上会因评测金标文件被放行而失败。另用本地 Docker SDK 7.2.0 的 `PatternMatcher` 独立核对，10 项必需输入均放行，三份评测或采集文件以及 raw、tests、.orchestrator、.git 共 7 项均排除。主仓 18 个和 vendor 221 个已跟踪源码或迁移文件全部放行。

`g2-buildkit-context.log:3-7,17-27` 记录真实 BuildKit 使用临时检查 Dockerfile 执行 `COPY . /ctx`，报告 10 项存在、7 项排除。日志给出汇总计数，具体路径已由上述本地检查交叉核对。

## 验证范围与交接

| 检查 | 结果 |
|---|---|
| 提交与工作区 | `main@a090e1aff5e27c001fb6c59074ff02124939130f` 的父提交为 `530e8ec`。`git diff 530e8ec a090e1a` 仅涉及上述 Compose、忽略规则、缓存和离线测试 4 个文件。`git diff --check 530e8ec a090e1a` 无输出。 |
| vendor | `git -C vendor/AtlasRAG rev-parse HEAD strata/m1` 均为 `ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。`git -C vendor/AtlasRAG status --short --branch --untracked-files=all` 确认位于 `strata/m1`，工作区干净。 |
| 离线 G1 | `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -p no:cacheprovider -q` 得 145 passed、36 deselected，耗时 5.65 秒。对 `tests/test_cache_and_mcp.py` 以 `-k 'compose_binds or dockerignore_keeps or fence_read_completion or final_fence_and_expiry'` 复跑，10 passed、34 deselected。 |
| 静态检查 | `.venv/bin/python -m ruff check --no-cache src tests` 通过。`.venv/bin/python -m mypy --cache-dir=/dev/null src` 通过，覆盖 18 个源文件。 |
| Compose | 占位凭据下运行 `docker compose --env-file /dev/null -p strata-g2-r2 -f deploy/docker-compose.yml --profile ingest --profile eval-sandbox config -q` 和 `config --format json`。基础、叠加 GPU、叠加日志 YAML 均成功。自定义缓存根目录映射正确。基础和 GPU 配置各自逐一置空 4 项必填凭据均被拒绝。 |
| 宿主 G3 | `g3-e2e-r2.log:8-23` 与 `g3-e2e-junit-r2.xml:1` 的 11 个唯一用例按名称、顺序及源码位置核对一致，含 6 个 T6 用例和 T1–T5。**11 passed in 656.73s**，零失败、错误或跳过。`tests/test_retrieval_integration.py:142-153`、`tests/test_e2e_revocation.py:90-103` 有清理逻辑。PG 临时 schema 与 Redis DB 15 归零由宿主报告，所附日志和 XML 未列出清理后的计数。 |

复审按 M1 单进程、本机冻结模型与语料进行。沙箱未运行 Docker daemon 或真实基础设施。Docker 容器化 GPU T6 和隔离容器内 Codex 真调用仍待验，完整容器化 M1 尚未闭合，按 `design-final.md:198-200` 单列。本轮仅写入 `.orchestrator/phases/P1.3-mcp-cache-deploy/review-r2.md`，未修改业务源码，未提交 Git。
