# Strata Personal 设计评审 · 第 1 轮

## 总体结论

**需修订后进入下一轮。共 7 项 P0、4 项 P1。** 保留独立分支、两张业务表、显式增量入库和双传输。现有 vendor 已提供所需构建、清理和原地更新接口。修订重点是让空库首建、中断重跑、默认删档和两种传输都满足设计承诺。

评审基线为 `personal@871e45b`、`vendor/AtlasRAG@ddaddf0`、本地 `mcp==2.3.0`。下文 `v1` 指同目录 `design-v1.md`，`A/` 指 `vendor/AtlasRAG/src/atlasrag/`，`S/` 指 `.venv/lib/python3.11/site-packages/`，`适配器` 指 `src/strata/adapters/atlasrag_adapter.py`。D、R 分别指物理文档 ID 和物理修订 ID。

## §8 五问结论

1. **Q1 · 同路径可覆盖，普通更新不要先删整文档。** D 取规范物化相对路径，R 取 D、原始文件字节 SHA-256 和管线指纹。只改相邻 `kep.yaml` 不换 R，同一指纹下 A→B→A 回到原 R 属于预期行为。跨项目同路径共享 D、解析规则变更未升指纹才是这里的实际风险。候选构建只清目标 R，发布切换 current，旧 Milvus 向量及 PG 修订行仍可保留。见 `A/domain/ingestion/source.py:124–145`、`A/services/ingestion/identity.py:49–90`、`A/services/indexing/candidate.py:153–174`、`A/services/indexing/publication.py:49–78`。清理与恢复见 P0-03。
2. **Q2 · 未知非空字符串归 draft 并告警，路径按完整 POSIX 分段匹配。** 只有缺省状态默认 active。Python 3.11 实测 `PurePosixPath.match("src/**/*.py")` 对 `src/a.py`、`src/a/b.py`、`src/a/b/c.py`、`test/src/a/b.py` 依次为假、真、假、真，首尾和深度都不满足要求。具体约定见 P1-01。
3. **Q3 · 已测加载路径未见 fd 1 输出，直接使用 SDK 默认 stdio。** 两个 provider 未见主动向 stdout 打印，不能据此保证所有原生库和 CUDA 路径安静。SDK 默认真实管道会复制协议 fd，服务期将 fd 1 导向 stderr，退出恢复。传显式流会跳过，复制失败有降级路径。使用 `MCPServer.run(transport="stdio")`，取消逐次全局重定向和锁，重依赖在 SDK 接管后导入。见 `A/providers/embedding/qwen.py:115–169`、`A/providers/reranker/bge.py:95–141`、`S/mcp/server/mcpserver/server.py:1074–1081`、`S/mcp/server/stdio.py:106–179`。实测边界见文末。
4. **Q4 · 单工作区单库，允许显式换整组配置。** 每项目独立 PG database、Milvus collection 和数据目录，与 main 分离。增加 `STRATA_MILVUS_COLLECTION`，默认 `strata_personal`。在 Strata 统一构造 `MilvusIndexProvider(..., collection_name=...)` 供读写、清理和状态检查使用。vendor 支持自定义名，默认组合仍传 `atlas_chunks`。仅隔离 PG 不能隔离同 D 的向量删除。见 `A/providers/index/milvus.py:52,238–241,411–419,911–918`、`A/providers/index/schema.py:30`、`A/runtime/composition.py:348–350`。
5. **Q5 · personal 独立演进，保留 vendor 必需的数据约束。** 删除 Strata 的用户、授权、撤权和缓存流程。无需企业版兼容开关、租户路由、后台同步或分布式事务。下列问题均可在 Strata 一侧解决。

## P0 必须修正

### P0-01 · 空库首次写入与检索使用两种不同的密级表示

`v1:72–78,132–133` 的 `ClassificationLevel.PUBLIC` 不存在。实测将整数 0 传给 `ResolvedRetrievalScope.classification_ceiling` 会触发 `ValidationError`。此外，缺少自定义域行时，首次插入 documents 会由触发器抛出 SQLSTATE 23514。见 `A/domain/enums.py:123–138`、`A/services/local_evidence/scope.py:172–189`、`vendor/AtlasRAG/migrations/versions/20261207_0003_stage13_document_epoch.py:52–73`。

**改入 §3.1**。迁移 vendor 至 head 后，在首个构建前提交 `DomainSecurityRepository(conn).ensure_domain("strata-personal")`（适配器:620–626）。检索用 `ClassificationLevel.PUBLIC_INTERNAL`，写入 `initial_security` 用其 `classification_rank()` 即 0。G3 从空库首次 ingest 到实际命中，禁止依赖 main 预置行。

### P0-02 · 首次索引在侧表写入前就需要子段投影

`v1:129–133` 只写了构建后落表。候选与核验都用 `published=False` 加载元数据，缺 provider 得到空映射。此时即使构建成功，固定时间过滤也匹配不到缺少有效区间的子段。见 `A/services/indexing/records.py:21–40`、`A/services/indexing/candidate.py:153–160`、`A/services/indexing/verification.py:152–168`、`A/services/local_evidence/scope.py:250–269`。

**改入 §3.3**。按同一份物化字节预计算解析结果与子段 ID，接入个人 Markdown parser、`chunk_builder` 和 `strata_metadata_provider`（适配器:1604–1637）。候选与恢复均可读本次待发布投影，逐个子段提供 `doc_id`、`kep_status=doc_status`、`section_role` 和固定区间，缺项即失败（`A/domain/indexing/models.py:128–143`）。配置个人版 parser、chunker、projection 三项版本，行为变化时更新相应版本，指纹单独变化也走重建（`A/config/fingerprint.py:7–35`）。

### P0-03 · 更新、重投影与删档要能从中断点重跑

若 vendor 已发布而侧表尚未提交，盲重跑相同 R 会被拒绝。若先提交新状态哈希再中断，下一次可能误报 `reused`。`CurrentIndexRepairService` 只检查 current，失配时可删掉当前向量并重新嵌入。见 `v1:127–137`、`A/services/ingestion/persistence.py:268–284`、`A/services/sync/current_repair.py:179–211,240–267`。

**替换 §3.3 的发布顺序**，复用现有两表和 `published`。

1. 每工作区一次只许一个 ingest，独立 PG 会话锁覆盖扫描到清理。vendor 文档锁始于 build 内部，覆盖不到物化替换和整批删档（`A/application/document_build.py:185–211`）。预检通过后先持久化待办 D/R 和 `published=false`，首次创建也要能追踪。对同 D 在同目录原子换文件，原只读快照写法会拒绝变更（适配器:161–183）。
2. 传预期指纹和 R，检查 `READY/current==目标R`。重跑若已满足则直接补投影与清理，同目标 building 按阶段恢复，异目标先 `reset_stale_candidate`（适配器:1562–1644）。状态单改走 `upsert_structured_metadata_in_place` 并强一致核对完整期望投影（适配器:1646–1708）。若删向量后中断且原文件重现，当前向量缺失才走完整修复，修复时提供目标投影。仅在变化不影响章节路径、角色和索引文本时允许纯 PG 更新。
3. 调 `DocumentRecoveryRunner.cleanup_non_current(D)`，返回假不得发布。它只清 Milvus，PG 旧行另按修订删除，排除 current 和 building。最终事务更新个人侧表并置 true。所有复用、探针、精确匹配、向量召回与扩展均限定已发布且匹配 current 的 D/R。见 `A/application/index_sync.py:188–215`、`A/services/sync/recovery.py:241–272`、`A/repositories/postgres/chunks.py:197–205`、`A/repositories/postgres/elements.py:137–145`、`A/services/local_evidence/scope.py:244–249`。
4. 整档删除先置不可见，再 `delete_document` 并强一致确认各 R 归零，最后删 PG 与物化件（`A/services/sync/deletion.py:80–102`）。PG 实表为 `document_elements`（`A/repositories/postgres/elements.py:76–99`）。G3 注入 vendor 发布后、重投影中、删除向量后中断，重跑断言仅目标 R 可见、旧向量归零，再跑才计复用。另测 A→B→A 与并发 ingest。

### P0-04 · 默认 sync 不能把切项目或漏扫解释成删档

`v1:32–40,121–137,214–218` 的默认后端共享且 D 不含项目根。换目录就可能覆盖同名文件、清空其余文档。仅查显式 ID 也漏掉 `a.md` 与 `a/README.md` 同为 `a`。vendor 自身也区分扫描失败与确认缺失（`A/services/sync/reconciliation.py:101–135`）。

**改入预检**。首次入库绑定规范根目录与工作区配置，非空库根不匹配即拒绝并提示切换 Q4 配置。先收齐所有最终 ID 和路径，含派生 ID、KEP、相邻 YAML 的越界检查，重复或读取失败在写前终止。只删确认消失的路径，排除项和跳过项不可推断为删除。`--no-sync` 下若更名需删除冲突旧行则报错。验收换根、越界、子目录不可读、临时排除与派生 ID 冲突均无误删。

### P0-05 · 65,535 字节不能保证模型可处理

`v1:64–66` 的反例为 `"x = 1\n" * 3000`，仅 18,000 字节。实测 Qwen 15,001 tokens，BGE 与 `x?` 配对 9,006 tokens，两者默认上限均为 8,192，均禁用截断。见 `A/providers/embedding/profile.py:10–14`、`A/providers/embedding/qwen.py:225–241`、`A/providers/reranker/bge.py:79–85,180–195`。

**改入 §2.3 和 G1**。按最终索引文本同时校验 UTF-8 字节、Qwen 含特殊符号长度及 BGE 预留问题空间后的长度，重排前复核实际问题对。优先沿换行拆，超长单行按字符边界拆并保留同一原始行号。测试上述反例和无换行多字节长行，子段无缝覆盖父文、通过 `validate_chunk_set`（`A/services/ingestion/validation.py:995–1025`）。输出仍执行完整父段预算。

### P0-06 · 双传输必须解除 HTTP 上下文依赖

`v1:193–195` 保留的中间件与两个工具都调用 `_delivery_slot.get()`。无 ASGI 上下文时，合法 probe 已复现 `LookupError: strata_delivery_slot`（`src/strata/mcp_server.py:87–107,381–413`）。

**改入 §5**。两种传输共享工具注册和直接返回业务响应的处理函数。中间件只校验已知工具的原始 `arguments`，移除 slot、授权和 grant 读写。两端都测合法调用、额外字段返回 `-32602`、`include_alternatives` 与 `token_budget` 正常透传。

### P0-07 · 免鉴权 HTTP 必须限制监听地址

`v1:187–198,221` 允许覆盖 host。现入口将其直接交给 uvicorn，Host/Origin 仅校验请求头且允许缺 Origin，无法保证只在本机监听（`src/strata/mcp_server.py:429–436`、`S/mcp/server/transport_security.py:72–80,110–123`）。

**改入 §5.2**。最简方案固定绑定 `127.0.0.1`，去掉 host 覆盖项。如保留则 CLI 和环境变量合并后统一拒绝非回环地址。验收覆盖 `0.0.0.0`、`::` 和局域网地址，保留现有 Host/Origin 校验。

## P1 强烈建议

| 编号 | 问题与依据 | 可直接并入的修改 |
|---|---|---|
| P1-01 | 未知状态与 glob 语义不确定（v1:42–49,153–155，Q2 实测） | 非空未知值保留 `raw_status`，告警带文件和值。空串、非法类型预检报错。统一仓库相对路径，拒绝绝对路径、反斜杠和 `..`。大小写敏感，全路径锚定，尾斜杠按目录段匹配，`*` 不跨段，独立 `**` 匹配零至多段。Q2 四例期望真、真、真、假，补测 `src/auth/` 不命中 `src/authz/`。 |
| P1-02 | 关系解析与扩展可能绕过现行规则（v1:46–51,169–170）。真实 KEP-3329 的 `kep.yaml:21–22` 引用 `/keps/sig-apps/3939-…`，已有解析支持 `replaces`（`src/strata/models.py:304–312,340–342`） | 两遍扫描，先建 ID 表，再解析 ID、根相对路径、显式 `./` 同目录路径与 KEP 别名。歧义报错，悬空 `superseded_by` 仍使来源失效。`supersedes` 仅作声明，不从草案反推旧件失效。将解析后的关系计入 `metadata_hash`。取代链与一跳均复用当前模式、角色、阈值和发布过滤，测 active→draft 不回流（`src/strata/pipeline/service.py:508–547`）。 |
| P1-03 | 创建 Milvus 客户端会访问服务，握手百毫秒无依据（v1:205，`S/pymilvus/milvus_client/milvus_client.py:80–99`） | stdio 初始化只注册工具，probe 按需取 PG，首次 query 再初始化 Milvus 与模型，HTTP 保留预热。G1 真实子进程验证 Milvus 不可用时仍能握手及纯 PG probe，记录冷启动耗时。 |
| P1-04 | G1 若要求环境完全没有 PyJWT/Redis 则无法通过（`S/mcp-2.3.0.dist-info/METADATA:31`、`vendor/AtlasRAG/pyproject.toml:12`）。vendor 配置仍要求若干字段（`A/config/models.py:56–69,87–101`） | 验收限定 Strata 无直接依赖、无鉴权或缓存路径、无 Redis 连接、无需真实密钥。内部使用合法的未用占位值（`src/strata/ingestion/ingest_snapshot.py:111–139`），无需启动相应服务。 |

## 反过度设计裁减建议

- 不新增修复后台任务或发布日志表。采用 P0-03 的单写者与下次 ingest 补完机制，接受更新中的单篇文档短暂不可见。
- 首版仅开放确定性查询。若没有实际 LLM 客户端，去掉路由与复核开关，明确冲突状态暂不可达（v1:150,166,172,222，`src/strata/pipeline/service.py:556–561`）。
- `probe_map` 只由服务端显式配置并读取，删除未定义跨进程持久化的 `ingest --probe-map` 和旧 KEP 映射自动探测。查询的 `file_paths` 仅作提示。G3 用默认同步命令，删除未定义的 `--sync`（v1:160,183,218,246）。

## 核查记录与边界

- **完成项与改动**。完成五问、接口和门禁复核。仅新增 `.orchestrator/phases/personal-mcp/advisor-r1.md`，未改业务源码、vendor 或提交 Git。
- **已执行**。`git rev-parse --short HEAD`、`git -C vendor/AtlasRAG rev-parse --short HEAD` 核对基线，`rg -n`、`nl -ba` 核对上述调用点。`.venv/bin/python -IB -` 离线内联探针验证密级、glob、中间件及两套本地 tokenizer，结果见上。另以子进程捕获 PyMilvus 导入、Qwen CPU 加载和 BGE tokenizer 加载，原始 stdout 为 0 字节。沙箱 CUDA 不可用，未完成 BGE GPU 加载。
- **遗留与假设**。真实管道的最小 SDK 子进程首次普通握手超时。在测试进程事件循环增加 20 ms 定时唤醒后，initialize、tools/call 共两帧可解析，生命周期和工具中注入的 `os.write(1, ...)` 与工具的 `print` 均进入 stderr。此结果只验证分流，未证明无辅助握手通过。假设每个 stdio 进程仅运行一个 SDK 服务，生产代码不加定时唤醒。

### 需要 Orchestrator 协助

实现后在宿主执行 `docker compose -f deploy/docker-compose.yml config -q`、`.venv/bin/python -m pytest -m integration`，按 G3 补验空库更新与中断恢复、真实 CUDA 模型、HTTP Codex 调用及无辅助 stdio 客户端握手与两工具调用。本轮未执行上述真栈验收。
