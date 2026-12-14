# Strata Personal 设计终审 · 第 3 轮

## 总体结论

**通过，可定稿为 design-final.md。残余 P0 为 0 项，P1 为 0 项。** R2 的 5 项 P0、4 项 P1 和补充建议均已在设计层面闭合，未发现新增阻塞项。可交 Worker 实施。

基线为 `personal@871e45b`、`vendor/AtlasRAG@ddaddf0`、`mcp==2.3.0`。下表行号指同目录 `design-v3.md`，`A/` 指 `vendor/AtlasRAG/src/atlasrag/`，`S/` 指 `.venv/lib/python3.11/site-packages/`。

## 逐项核对

| R2 编号 | 结论 | v3 依据与验收落点 |
|---|---|---|
| R2-P0-01 | 闭合 | 111–118、163–177、216、313。持锁预检后首次绑定，核对根、物化目录、端点和集合。新库拒接非空集合，已有发布记录时拒接空或缺失集合。探测先于自动建集合，符合 `A/providers/index/milvus.py:463–480,756–774,971–979`。 |
| R2-P0-02 | 闭合 | 36–41、169–179、305、312–313。用同一旧行快照按旧物理文档去重，整批核准后先清冲突再写新行。排除、跳过、无法确认缺失及 `--no-sync` 下的冲突均写前拒绝。覆盖同路径改 ID 和交换 ID。 |
| R2-P0-03 | 闭合 | 188–198、313。异目标候选重置后重读并重新分支。离线复核 A 已发布、B 解析中断、文件回到 A，重读命中 READY/current=A 且无在建候选，避开重复构建。见 `A/services/sync/recovery.py:274–312`、`A/services/ingestion/persistence.py:268–284`。 |
| R2-P0-04 | 闭合 | 198–209、305。校验构建结果及目标 D/R，非成功结果不得清理。清理前与最终事务内两次核对 READY、current、无在建候选和待办。先核验 Milvus，再在一个 PG 事务中清旧行、写侧表并发布。UTC 参数已补齐，见 `A/graphs/indexing/contracts.py:18–39`、`A/repositories/postgres/documents.py:169–196`。 |
| R2-P0-05 | 闭合 | 65–71、181–184、302、312。外部 YAML 标题只供展示，规范章节取文内 H1 或源文件 stem。仅改外部标题时保持修订、父子 ID 和向量不变。 |
| R2-P1-01 | 闭合 | 189–202、305。清旧前按目标修订核对完整投影，明确不变、仅元数据变化、其他可读差异和读取失败四种处理。修复可取待发布投影，清旧后再按整文档复核。见 `A/providers/index/milvus.py:668–692,724–754`、`A/services/sync/current_repair.py:199–211,297–311`。 |
| R2-P1-02 | 闭合 | 45–46、53–65、302。仅缺键默认 active，显式空值拒收。`replaces` 归入 `supersedes`，`superseded-by` 归入 `superseded_by`，方向与 `src/strata/models.py:339–342` 一致。 |
| R2-P1-03 | 闭合 | 230–240、304。实际送排对超长、召回不可用或重排降级均返回全空服务错误。跳过未评分尾部，零达标父段与全部非现行且无替代分开判定。 |
| R2-P1-04 | 闭合 | 262–269、306、314。两工具共用 PG 初始化，query 可首调。重资源成功才移交，异常释放后可重试，取消清理后传播，退出逆序关闭。SDK 默认管道包住 lifespan，见 `S/mcp/server/mcpserver/server.py:1074–1081`、`S/mcp/server/lowlevel/server.py:714–730`。 |

**补充建议均闭合。** 第 105 行向 Alembic 传同一 DSN（`vendor/AtlasRAG/migrations/env.py:12–19`）。第 210–215 行先隐藏、强一致确认向量归零、移除物化副本，最后删除 PG 记录，失败时保留重试依据。第 257–258、285、306 行补齐 IPv6 回环白名单。第 288–291、308–309 行采用独立项目名 `strata-personal` 和四服务 Compose，同步移除旧构建文件并替换旧测试。

## 实施备忘（非阻塞）

- 第 70 行的 ID 稳定性以**同一相对路径和管线指纹**为前提。stem 取原文文件名，不能取物化后的 `doc.md`。保留 vendor 的 D/R、来源范围与内容散列派生规则（`A/domain/ingestion/source.py:124–145`、`A/domain/ingestion/chunks.py:322–358`）。预检按内存字节和预定路径计算，3b 落盘后再构造要求文件已存在的 `SourceFile`（`A/domain/ingestion/source.py:80–89,162–183`）。
- 第 105–107、177 行首次绑定与域行可在同一 PG 事务提交，避免中断后只留下绑定。集合探测只将确认不存在视为缺失，连接错误直接中止。第 198 行的两项预期值传给 `BuildRequest`，`initial_security` 传给 runner，沿用 `src/strata/adapters/atlasrag_adapter.py:1624–1635`。
- 第 231–235 行保留现有空候选提前返回（`src/strata/adapters/atlasrag_adapter.py:1261–1265`）。实测正常空池经重排仍为 `RRF` 且未降级（`A/services/local_evidence/fusion.py:147–153`、`A/services/local_evidence/reranking.py:52–56`）。仅对实际送排的非空池断言 `RERANKER`，避免把正常无命中报成服务错误。

## 核查记录与边界

- **完成项与改动**　已逐项核对 `advisor-r2.md` 与 `design-v3.md`，仅新增 `.orchestrator/phases/personal-mcp/advisor-r3.md`。未改业务源码、vendor 或提交 Git。
- **离线验证**　用 `git status --short --branch --untracked-files=all`、`git rev-parse --short HEAD`、`git -C vendor/AtlasRAG rev-parse --short HEAD`、`nl -ba`、`rg -n` 核对基线和行号。`HF_HUB_OFFLINE=1 .venv/bin/python -IB -` 核对接口签名、YAML 空值和空池排序。用内存仓储及索引替身调用真实候选重置函数，以 v3 条件验证回退分支，另模拟局部栈失败、取消、成功移交和逆序关闭，断言均通过。
- **假设与遗留**　按单工作区独占后端、单写者运行。离线探针只验证相关接口与分支，个人版实现及真栈验收仍待执行。

### 需要 Orchestrator 协助

定稿无需额外依赖。实施后按第 299–314 行执行 G1–G3，宿主补跑 `docker compose -f deploy/docker-compose.yml config -q`、`.venv/bin/python -m pytest -m integration`，验证 PG/Milvus 故障恢复、CUDA、HTTP Codex 和无辅助 stdio 双工具调用。
