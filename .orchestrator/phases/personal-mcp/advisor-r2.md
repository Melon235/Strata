# Strata Personal 设计复审 · 第 2 轮

## 总体结论

**需修订后进入下一轮。残余 5 项 P0、4 项 P1。** 单写者、两张业务表加一张单行绑定表、默认 stdio 管道和四服务 Compose 可以保留。最直接的阻塞是中断后回退到原文会重复构建当前修订，已用 vendor 真实恢复与候选准备函数复现。

基线为 `personal@871e45b`、`vendor/AtlasRAG@ddaddf0`、`mcp==2.3.0`。`v2` 指同目录 `design-v2.md`，`A/` 指 `vendor/AtlasRAG/src/atlasrag/`，`S/` 指 `.venv/lib/python3.11/site-packages/`。D、R 分别为物理文档和修订 ID。下表沿用 R1 编号，后文用 R2 编号统计独立修订。

## R1 逐项核对

| R1 项 | 结论 | v2 行号与依据 |
|---|---|---|
| P0-01 | 闭合 | 95–106、292–293 已分开检索枚举和存储 rank，先提交域行再首建。迁移须把同一 DSN 传给 `ATLASRAG_POSTGRES_DSN`，见 `vendor/AtlasRAG/migrations/env.py:12–19`、`tests/test_ingest_integration.py:271–289`。 |
| P0-02 | 首建闭合 | 155–159、170、179 已给三项版本、预计算和候选投影。相邻 YAML 影响同 R 结构的问题见 R2-P0-05。 |
| P0-03 | 部分闭合 | 160–161、175–194 单写者、待发布标记、先 Milvus 后 PG 的方向正确。恢复分支和发布前提见 R2-P0-03/04、R2-P1-01。 |
| P0-04 | 部分闭合 | 32–47、110–115、162–168、295 已区分漏扫和缺失，首次绑定与冲突删除仍有例外，见 R2-P0-01/02。 |
| P0-05 | 切分闭合 | 69–81、285 已覆盖三项上限、单行拆分和无缝拼合。实际配对超限的返回值见 R2-P1-03。 |
| P0-06 | 闭合 | 239–242、287–288 两端共享纯参数校验与业务返回，已去掉 HTTP slot。 |
| P0-07 | 闭合 | 244–247、288 合并配置后校验监听地址。保留 `::1` 时将 `[::1]:*` 及对应 Origin 加入本机默认列表，原默认值只含 IPv4 与 localhost（`src/strata/config.py:66–73`）。 |
| P1-01 | 部分闭合 | 83–89、286 的分段 glob 和四例符合预期。显式空值与缺键混淆，见 R2-P1-02。 |
| P1-02 | 部分闭合 | 40–47、221–225、287 的两遍解析、悬空取代、1-hop 过滤已闭合。`replaces` 方向见 R2-P1-02。 |
| P1-03 | 部分闭合 | 249–255、288、296 已延迟重依赖并要求真实握手。首次失败、取消和重试见 R2-P1-04。 |
| P1-04 | 闭合 | 16–17、274、289 限定直接依赖和实际连接。保留 vendor 未用配置占位值即可（`src/strata/ingestion/ingest_snapshot.py:111–139`）。 |
| 裁减 1 | 闭合 | 20、108–115、160–161 无后台修复、无发布日志。单行表只保存绑定，可保留。 |
| 裁减 2 | 闭合 | 19、201–205、218–227 移除 LLM 路由、复核及无客户端的冲突态。 |
| 裁减 3 | 闭合 | 21、213、235–237、267、294 映射仅显式交服务端读取，路径只作提示，默认同步。 |

## P0 必须修正

### R2-P0-01 · 首次绑定要晚于预检，已有库不能静默接入空索引

`v2:37–41,104–115,162–164,172–173` 允许先写绑定再发现扫描错误，空库会被错误根占用。只比对根与 collection 名也挡不住同名异端点。vendor 的 `initialize()` 会新建缺失集合，随后 PG 快捷分支仍可全报 `reused`。反向切换到新 PG 却沿用旧非空集合时，同 D/R 的候选构建会先删除原有向量（`A/providers/index/milvus.py:463–480`、`A/services/indexing/candidate.py:162–174`）。

**首次写入绑定前须在锁内完成预检。** 既有绑定只读核对。单行同时记录规范根、规范物化目录、无凭据的 Milvus 端点标识和 collection。绑定缺失但已有业务行，或初次绑定发现集合已有数据，拒绝接管。已有发布记录而集合缺失或为空时拒绝复用，提示恢复原索引或使用独立空库重建。可用 `health()` 和 `iter_all_projection()` 探测，提前退出关闭迭代器（`A/providers/index/milvus.py:756–774,971–979`）。读取端核对所属配置，stdio 纯 PG probe 无需连接 Milvus。G3 增加首次坏根后换根、同名换端点、新库误接旧集合和索引丢失。

### R2-P0-02 · 冲突删档必须服从排除保护

`v2:36–41,165–168` 存在可执行的相反指令。已入库 `a.md(id=X)`，此次排除 a，同时新增 `b.md(id=X)`，候选集合内没有重复 ID，但按同 ID 搬家会删除仍存在的 a。空白跳过同理。

**先对整批冲突做判定。** 用同一份旧行快照生成冲突集合并按旧 D 去重。只有旧路径已确认缺失，或旧路径本次也获准入库且明确改 ID，才可替换。旧路径被排除、跳过、无法确认，或 `--no-sync` 需要删旧行时，整批写前报错。先预计算全部替代文档，再统一删冲突旧行，最后写新行。G3 覆盖上述反例、同路径改 ID、双文件交换 ID 与无冲突普通更新。

### R2-P0-03 · 清理异目标候选后必须重新分支

`v2:180–184,294–295` 只测了正常 A→B→A。若 A 已发布、B 在解析时中断、源码回到 A，`reset_stale_candidate(D,A)` 后已是 `READY/current=A`。按第 183 行继续 build，`prepare_candidate` 会拒绝当前 R（`A/services/sync/recovery.py:274–312`、`A/services/ingestion/persistence.py:268–284`）。实际状态枚举也没有 `BUILDING`（`A/repositories/postgres/records.py:37–45,195–203`）。

**3c 以 `building_revision_id` 判定候选。** 异目标先 reset，再重读并从头判定。目标已为 READY/current 时走核验分支。同目标的 PARSED、CHUNKED、INDEXING 按现有恢复边界 resume，其余可重建阶段才走 runner（`src/strata/adapters/atlasrag_adapter.py:1571–1604`）。G3 补测 B 在发布前中断再恢复 A，断言本次不重建 A、无 B 残留、下次复用。

### R2-P0-04 · 清理与发布前缺少成功判定，3e 调用缺必填参数

`v2:184–188,194` 未明示检查构建结果。vendor 可正常返回 `FAILED` 或 `SOURCE_MUTATED`，且无文档或无 current 时 `cleanup_non_current` 也会返回真（`A/graphs/indexing/contracts.py:18–39`、`A/graphs/indexing/document_build.py:84–97`、`A/services/sync/recovery.py:241–259`）。第 188 行按原样调用缺少必填的 UTC `updated_at`，将抛 `TypeError`（`A/repositories/postgres/documents.py:169–196`）。

**3c–3e 统一检查发布条件。** 填写 `expected_pipeline_fingerprint` 和 `expected_revision_id`，runner 只接受 `outcome=="READY"` 且 D/R 完全匹配。所有分支在 3d 前及最终事务内均核实待办 D/R、`documents.ingestion_status='READY'`、`current_revision_id=R`、`building_revision_id IS NULL`。按既定顺序清 Milvus 非当前向量，成功后把 PG 旧行删除和 3e 放进同一事务。个人表按 `physical_revision_id`、vendor 两表按 `revision_id` 排除目标 R，先 chunks 后 document_elements。补 `updated_at=datetime.now(UTC)`。失败保持不可见，不清仍在构建的候选。验收两种非成功返回均不进入 3d/3e。

### R2-P0-05 · 相邻 YAML 改标题不能改变同一 R 的规范章节

`v2:66,72–73,170–182` 规定无标题正文或前导段使用 `(title,)`。仅改相邻 `kep.yaml.title` 时 Markdown 字节与 R 不变，预计算章节路径却可能改变。原地更新只动 Milvus，完整修复仍从 PG 旧 elements/chunks 重建，无法同步这次结构变化（`A/services/indexing/representation.py:115–126`、`A/services/sync/current_repair.py:179–211`、`A/services/ingestion/validation.py:405–417,987–993`）。

**§2.3 的规范章节路径、角色和切分仅由 Markdown 字节及稳定路径决定。** 无标题段用文内标题或文件 stem，外部标题只作展示字段。加测无 H1 的 README 只改相邻 YAML 标题，R、父子 ID、规范路径和向量不变，展示标题更新。

## P1 强烈建议

| 编号 | 残余问题与证据 | 最小修订和验收 |
|---|---|---|
| R2-P1-01 | `v2:181–187` 清旧前用 `iter_document_projection` 会同时读到新旧 R，等量错 ID、重复行及非元数据差异也缺分支。见 `A/providers/index/milvus.py:637–678,724–754`、`A/services/sync/current_repair.py:199–211,297–311`。 | 3c 用 Strong `iter_revision_projection(D,R)` 比较完整键集、重复与字段。完全相同跳过，只有结构化元数据不同才原地更新。其余可读取的投影差异走 `reconcile_current(D)`，该服务以 `published=True` 请求投影，须显式供应本次目标，不能依赖个人表已发布。读失败中止。3d 后再整档确认仅余目标 R。测新旧共存、等量错 ID、仅状态变更零嵌入。 |
| R2-P1-02 | `v2:54–55,66,285` 将显式空值当缺键，与非法值拒收冲突。`superseded-by/replaces` 容易把关系方向写反。见 `src/strata/models.py:339–342`。 | 仅键缺失默认 active。实测 `status:` 与 `status: null` 都解析为 None，均应同空串报错。写明 `replaces → supersedes`、`superseded-by → superseded_by`，测试 A replaces B 不使 A 失效。 |
| R2-P1-03 | `v2:78–80,219–227` 要求复核实际配对，但没有超限分支。实测 `"a b c d e f " * 860` 两套 tokenizer 都是 5,162 tokens，配 `"㍑" * 1024` 后 BGE 达 8,237。vendor 还会返回降级池和未评分尾部（`A/services/local_evidence/reranking.py:52–77`）。 | 按现有四态，实际送排对超限、召回 UNAVAILABLE、重排降级均返回全空 `SERVICE_ERROR`，不截断。未评分尾部跳过。有效高分父段为零返回 `INSUFFICIENT_EVIDENCE`，仅非空且全非现行、无合格替代时才返回过期态。复用 `src/strata/adapters/atlasrag_adapter.py:1221–1240,1294–1305`，G1 加入上述反例。 |
| R2-P1-04 | `v2:250–255,288` 只写退出清理。首个工具可以直接是 query，且 Milvus 创建后 BGE 失败或取消时，会话可能继续存活。SDK 在默认管道内进入一次 lifespan（`S/mcp/server/mcpserver/server.py:419–422,1074–1081`、`S/mcp/server/lowlevel/server.py:714–730`）。 | 两工具共用按需 PG 初始化。query 在锁内二次检查，用局部资源栈登记本次新增资源，全部成功才交给 lifespan。普通失败立即回收并返回空 `SERVICE_ERROR`，取消清理后传播，保留可用 PG，下一次可重试。退出按逆序各关一次，见 `A/providers/index/milvus.py:981–982`、`A/repositories/postgres/pool.py:41–47`。G1 测首次 query 直调、失败后 probe 仍可用、重试、并发、取消与 EOF。 |

## 部署取舍与核查边界

- **§6.2 取舍合理**。个人版在宿主运行 MCP，直接移除 v2:274 列出的三个企业版文件，并将依赖旧构建上下文的测试改为四服务与端口断言（`tests/test_cache_and_mcp.py:203–217,255–269`）。Compose 使用独立项目名 `strata-personal`，避免复用原 `strata-m1` 的命名卷（`deploy/docker-compose.yml:1,55–62,253–258`），保留 main 旧卷。
- **删档收尾**。按 v2:190–193，PG 提交后若进程退出，末步本地文件已无待办行可追踪。可在向量归零后、PG 最终删除前幂等移除物化副本，失败时保留不可见行供重试。源目录文件始终不动。
- **完成项与改动**。核对 R1 全部 14 项，只新增 `.orchestrator/phases/personal-mcp/advisor-r2.md`。未改业务源码、vendor 或提交 Git。
- **验证与假设**。`git status --short --branch --untracked-files=all`、`git rev-parse --short HEAD`、`git -C vendor/AtlasRAG rev-parse --short HEAD`、`nl -ba` 和 `rg -n` 核对基线与行号。`HF_HUB_OFFLINE=1 .venv/bin/python -IB -` 使用内存仓储和索引替身调用真实 `reset_stale_candidate` 与 `prepare_candidate`，重置后为 READY、current=A、building=None，强行再建于 `persistence.py:277` 抛 `InvariantViolationError`。另核对签名、PyYAML 和本地固定版本 tokenizer。假设个人版独占配置的工作区，没有外部并发写入者。上述探针未连接实际服务。

### 需要 Orchestrator 协助

实现后在宿主执行 `docker compose -f deploy/docker-compose.yml config -q`、`.venv/bin/python -m pytest -m integration`，并按 v2:292–296 验证独立 PG/Milvus、CUDA 和两种传输。真栈恢复、无辅助 stdio 握手及真实 Codex 调用仍待验。
