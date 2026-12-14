# 总结论：需修正

审查范围为 Strata `ded75b4..530e8ec` 的 16 个文件、锁定版 AtlasRAG 和本阶段宿主日志。共发现 **高风险 1 项、中风险 3 项、低风险 1 项**。本机冻结权重的实际文件没有全部映射进容器，会阻断入库和服务启动。另有一次可复现的取消丢失，以及构建上下文和 G2 验收缺口。未发现甲乙串键或已提交的撤权被旧缓存绕过。

宿主 G3 首轮 10 项通过，唯一失败项在修正断言后定向通过。宿主 Codex 双用户调用有实测记录。**Docker 容器化 GPU T6 和隔离容器内的 Codex 真调用仍待验，完整容器化 M1 尚未闭合。** 缺少 `nvidia-ctk` 本身不计为缺陷。

## 高风险必须修正

### H-01　默认模型挂载遗漏共享 blobs，入库与服务都读不到权重

- **位置**　`deploy/docker-compose.yml:40-46,134,203-208`，`deploy/Dockerfile:3-7`，`src/strata/mcp_server.py:303-308`。加载路径见 `vendor/AtlasRAG/src/atlasrag/providers/embedding/qwen.py:139-163` 和 `vendor/AtlasRAG/src/atlasrag/providers/reranker/bge.py:116-134`。
- **触发与影响**　使用宿主默认 HF 缓存和本次锁定的两个 revision。Compose 只挂载各模型的 `snapshots/<revision>` 与 `models--…/blobs`。对渲染后的挂载源逐文件执行了 `Path.resolve(strict=True)`。Qwen 的 `model.safetensors`、`tokenizer.json`，BGE 的 `model.safetensors`、`tokenizer.json`、`sentencepiece.bpe.model` 均经第二层相对符号链接指向共享的 `hub/blobs/<前两位>/<散列>`。容器内对应的 `/models/hub/blobs/` 没有挂载。`strata-ingest` 缺 2 个必要文件，`strata-mcp` 缺 5 个，离线加载无法补齐。即使已有 NVIDIA 运行时，按当前配置从空卷启动也会失败。
- **最小修正**　按锁定 revision 和实际使用的文件清单准备只含所需文件的只读目录，将链接解引用后保留 `models--…/snapshots/<revision>` 结构，或只补挂这 5 个共享目标到对应路径。入库侧只需 Qwen。避免挂整个 HF 主目录。增加启动前检查，在两个服务各自的挂载视图内以运行用户实际打开权重和 tokenizer 文件，覆盖当前的两层链接布局。这一步无需 GPU。

## 中风险建议修正

### M-01　最终读取 fence 与外层取消同时完成时，已取消的 HTTP 请求仍可发送业务正文

- **位置**　`src/strata/cache.py:398-403`，`src/strata/pipeline/service.py:81-93,441-455`，`src/strata/mcp_server.py:212-221`。现有测试见 `tests/test_cache_and_mcp.py:535-545,974-1026`。
- **触发与影响**　项目锁定 Python 3.11。本机 3.11.16 的 `asyncio/tasks.py:470-479` 中，`wait_for` 收到外层取消而子任务已结束时直接返回子任务结果。让 fence 读取在返回前唤醒等待者，等待者在外层恢复前取消它，5 次均得到 `cancel() == True`、正常 fence 返回值和 `cancelling() == 1`。再用真实 MCP SDK、G1 的 ASGI 入口和模拟 Redis/PG，在 HIT 最后一次读 fence 时安排同一时序，实际收到了响应头和 `OK` 正文，随后才退栈，任务的 `cancelled()` 为假。现有测试覆盖 Redis 自身抛取消、取锁中取消及发送中取消，漏掉了这个交界点。该问题会让已取消请求继续写缓存或交付，未观察到 ACL 越权。
- **最小修正**　在 `read_write_fence` 中保留 Redis 异常分类，使用 `async with asyncio.timeout(timeout_sec)` 在当前任务直接等待 `store.get_write_fence()`，避免 `wait_for` 的子任务竞争。补一个可控时序回归，要求外部取消传播、最终门未发头、写门未继续 CAS、栈与合并槽清空。保留真正超时的原有旁路或拒发语义。

### M-02　构建上下文的目录级放行重新纳入了评测材料

- **位置**　`deploy/Dockerfile.dockerignore:1-18,34-36`，`deploy/docker-compose.yml:3-5`，`deploy/Dockerfile:16-22`，`design-final.md:167-168,190`。
- **触发与影响**　以仓库根为构建上下文时，`!vendor/` 和 `!vendor/AtlasRAG/` 会连同子树放行。末尾只排除名为 `eval`、`evals`、`tests` 的目录，未覆盖实际的 `docs/stages/`、`benchmarks/evaluation/`。本机 Docker SDK 7.2.0 的 `PatternMatcher` 对已跟踪的 `vendor/AtlasRAG/docs/stages/stage-09-diagnostic-50/evaluation_panel_20_gold.json`、`vendor/AtlasRAG/docs/stages/stage-09-deepeval-run/production_captures.jsonl` 和 `vendor/AtlasRAG/benchmarks/evaluation/capture.py` 均返回未排除。当前 Dockerfile 逐项复制，未发现这些文件进入最终镜像。缺口在构建上下文的排除规则。
- **最小修正**　去掉宽泛的 `!vendor/`、`!vendor/AtlasRAG/`、`!data/`、`!data/snapshots/`，保留具体文件与必需源码、迁移目录例外。内存中以同一匹配器核对后，上述 3 项均被排除，源码、迁移、清单与映射仍放行。补一组正反例，并在宿主 BuildKit 中确认构建所需文件齐全。

### M-03　G2 未记录 Milvus 隔离，所附 CPU 命令无法复现服务就绪

- **位置**　`design-final.md:189-191`，`worker-report.md:48-85`，`g2-docker-isolation.log:9-18,43-60`，`deploy/docker-compose.yml:32-38,106-135`，`src/strata/mcp_server.py:306-308,324-326`，`vendor/AtlasRAG/src/atlasrag/providers/reranker/bge.py:76-81,110-111`。
- **触发与影响**　日志证明了三段网络属性、宿主回环及测试容器可达健康端点、PG/Redis 的正反连通性和公网阻断。日志没有启动 Milvus 的记录，也没有对其 IP 和 19530 端口的隔离断言。Worker 给出的复现步骤设置 `STRATA_RERANKER_DEVICE=cpu` 后启动真实服务。锁定版 `BgeRerankerProvider(device="cpu")` 在构造时即抛 `ValueError`，本机已复核。仅凭这些步骤无法复现日志中的健康服务，也无法认定 §3 G2 的 Milvus 项已实测。
- **最小修正**　归档本次网络实测所用的实际 Compose 覆盖配置和命令。无 GPU 时可保持生产网络接线，用明确标注的轻量健康端点做网络验证，补上后端到已就绪 Milvus 的可达正对照和 `agent-sandbox` 到同一 IP、端口的阻断记录。不要为此修改 BGE 的 CUDA 契约。真实模型服务与容器化 T6 仍单独验收。

## 低风险后续注意

### L-01　超限回包沿用完整请求 ID，错误响应本身仍可能超过配置上限

- **位置**　`src/strata/mcp_server.py:94-96,184-198,228-265`，`tests/test_cache_and_mcp.py:944-970`。
- **触发与影响**　将允许的 `mcp_max_response_bytes` 设为 1024，使用真实 SDK 和合法工具请求。字符串 ID 长 1300 个 ASCII 字符时，安全 HTTP 500 包实长 1386 字节，500 个汉字时为 3086 字节。原业务正文已丢弃，且仅发一次头，但新生成的 JSON 绕过了缓冲上限。默认配置下请求上限远小于响应上限，影响主要集中在收紧响应额度的部署。
- **最小修正**　发头前检查新生成错误包的编码长度，过长则改为固定小包并用 `id: null`，或在工具执行前拒绝无法容纳的请求 ID。补长字符串 ID 断言，检查最终字节数和单次发头。

## 已核对的实现与测试

| 项目 | 复核结果 |
|---|---|
| 缓存键与载荷 | `src/strata/cache.py:63-165,201-247,278-326` 与 `src/strata/pipeline/service.py:305-341,385-420` 确认先路由后查键。工具名加 5 个摘要覆盖权限、代次、完整切面、模型与检索配置和实际路由。先比较 fence 摘要及绑定键与原始字节的 HMAC，再按工具分型解析及核对内嵌 fence。错误回执不能写入。跨键换包和损坏载荷有解析调用次数及重算断言，见 `tests/test_cache_and_mcp.py:320-358`。 |
| 新鲜度与锁序 | `src/strata/cache.py:362-389,438-489` 先比独立可信值，恢复后要求三方全等且为 TRUSTED，失配当次旁路，只有显式 enforce 能更新可信值。vendor 的轮换与 ensure 分支见 `vendor/AtlasRAG/src/atlasrag/runtime/cache_freshness.py:55-69,97-127`。`src/strata/pipeline/service.py:433-470` 仅在 CAS 成功后置写入标志，确定失配时返回全空错误，网络失败先退写栈再等待 owner。认证、授权和脚本异常有独立分支。回滚和单连接池测试有实际交错控制，见 `tests/test_cache_and_mcp.py:470-532,595-667`。 |
| 合并与交付 | `src/strata/cache.py:495-528` 仅共享回执和写入标志，各调用者独立取得 grant 与指标。`src/strata/adapters/atlasrag_adapter.py:994-1019,1103-1148`、`src/strata/pipeline/service.py:72-93`、`src/strata/mcp_server.py:212-242,266-279` 的正常顺序为 PG 共享锁和依赖复核、限时确认预期 fence、复核过期时间、持锁发送至末次返回。取消边界见 M-01。 |
| MCP 契约 | `src/strata/mcp_server.py:90-107,142-182,375-426` 与 `tests/test_cache_and_mcp.py:790-874,903-940` 覆盖单次生命周期、认证失败 401、安全头、SDK 请求限额 413、两工具只读注解、额外参数 `-32602` 且服务调用零次、合法调用各一次及双格式一致。缺 grant 的业务结果被替换为空错误。中间件只读原始 arguments，保留协议层 `_meta`。 |
| 宿主 G3 | `g3-e2e-r1.log:8-20,64-71` 记录 10 通过、1 失败。`530e8ec` 只改测试。`src/strata/adapters/atlasrag_adapter.py:1717-1725,1736-1739,1759-1765` 确认 reused 表示已发布观察重放。`tests/test_e2e_revocation.py:506-546` 改为对照 PG 原始物理二元组，保留代次、标记和 fence 断言。`g3-e2e-r2-t6marker.log:8-12` 记录该项通过，另 10 项未重跑。 |
| T1–T6 断言 | `tests/test_e2e_revocation.py:280-338,377-469,549-703` 与 `tests/test_retrieval_integration.py:215-250,636-667` 表明 T6 固定首轮候选，关联检索仍走真实模型，先验四个调用计数均非零再验 HIT 无增量。撤权检查旧令牌、等水位令牌及续签双用户。发送屏障查 PG 实际阻塞，断连由发送钩子注入。T3 默认排序组追踪一跳父段，T4 比对原文，T5 固定首段验证 1762 与 1761 边界，另测真实无关题。 |
| 部署与客户端 | `deploy/Dockerfile:1-29` 使用非 root 用户，服务无 raw 挂载。Compose 双内网、唯一回环映射、两种 profile、GPU 覆盖与凭据必填检查符合定稿。`AGENTS.md:5-18` 含四行编排、显式 history 及五态，`pyproject.toml:13` 为 `mcp>=2.3.0,<3.0.0`。`g3-codex-live.log:6-23,24-42` 记录宿主甲乙 list/get 与双工具真调用，探针分别返回 3329+3939 和 3329，两人均命中 3329 的 `03043b6dc8b2baa2d1a0464c769c73c013fbb82e`、L1354–1535。`worker-report.md:280-284,311` 给出容器组冻结断言并明确待验。 |

## 独立验证与交接

- **范围与改动**　按 M1 单进程、本机冻结子集和当前 HF 缓存审查。主仓 `main@530e8ecce07471381e967396a2069522e98e114f`，`git diff --check ded75b4 530e8ec` 无输出。执行 `git -C vendor/AtlasRAG rev-parse HEAD`、`git -C vendor/AtlasRAG status --short --branch` 和全量未跟踪检查，确认 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3` 干净。本轮仅新增 `.orchestrator/phases/P1.3-mcp-cache-deploy/review-r1.md`，未提交。
- **离线检查**　关闭字节码与工具缓存，执行 `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -p no:cacheprovider -q` 得 141 passed、36 deselected，耗时 6.84 秒。`.venv/bin/python -m ruff check --no-cache src tests` 通过，`.venv/bin/python -m mypy --cache-dir=/dev/null src` 通过，覆盖 18 个源文件。
- **部署检查**　以占位凭据执行 `docker compose -f deploy/docker-compose.yml --profile ingest --profile eval-sandbox config --format json`，再叠加 `-f deploy/docker-compose.gpu.yml`。两组渲染均成功，逐一置空四项必填凭据时两组均拒绝。另以只读 Python 脚本检查模型链接、忽略规则、取消竞争和真实 SDK 的超限回包。未在沙箱启动 Docker、PG、Redis、Milvus 或 GPU 服务。
- **需要 Orchestrator 协助**　修正后在宿主归档模型可读性检查、G2 实际接线和 Milvus 正反对照。缓存取消修正后建议在专用测试库运行 `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -m integration tests/test_e2e_revocation.py -vv -rs`。具备 NVIDIA 容器运行时后，再完成 GPU T6 和隔离 Codex 双用户冻结锚点核对。
