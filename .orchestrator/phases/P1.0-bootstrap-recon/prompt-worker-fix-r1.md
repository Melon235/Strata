【Strata · P1.0 · 审查修复任务 · 第 1 轮】

你是 Strata 项目的实现者（Worker）。请根据 Orchestrator 的风险甄别结论，定向修订 `docs/atlasrag-recon.md` 以闭合 P1.0 第 1 轮审查中确认合理的 6 项发现。**仍遵守 P1.0 范围：不实现任何业务代码，不修改 `vendor/AtlasRAG`，不执行 `git push`。**

请先阅读：
1. 执行协议：/home/melon/projects/Strata/.orchestrator/PROTOCOL.md
2. 审查报告：/home/melon/projects/Strata/.orchestrator/phases/P1.0-bootstrap-recon/review-r1.md
3. 甄别结论与边界约束：/home/melon/projects/Strata/.orchestrator/phases/P1.0-bootstrap-recon/triage-r1.md
4. 待修订文件：/home/melon/projects/Strata/docs/atlasrag-recon.md

定向修订要求（逐条闭合，正文、§9 差距表、§10 草案与样例 A/B/C 保持前后一致）：
1. **H-01（`auto` 路由不得绕过 4A）**：在 §9–§10 明确仅显式 `mode="history"` 放行草案/失效正文；`mode="auto"` 下即使路由模型返回 `history`，服务端仍按 4A 确定性硬闸门裁决。在样例 B 增补一行推演：`mode="auto"` 修复请求 + 路由输出 `history` + 仅命中授权草案 → 预期 `EXPIRED_OR_DRAFT_ONLY`、`evidences=[]`（保留显式 `mode="history"` 正例）。
2. **H-02（逻辑 KEP 权威 ACL 与发布一致性，保持最小设计）**：在 §6、§9、§10 指定 Strata PG 侧表中按逻辑 KEP 维护唯一权威 ACL 记录及版本号；撤权事务在同一 PG UoW 内更新逻辑 ACL、已有物理行 ACL 与受影响域 epoch；`ingest_snapshot` 在发布事务内读取最新逻辑 ACL（或比对版本，过期重裁），未发布物理行默认空 ACL。在样例 C 增补“开始导入 → 撤权提交 → 新版本发布”变体，验证同一合法 JWT 在新旧切面均无 3939。不要引入重型分布式锁或复杂并发框架。
3. **M-01（不连续有效期的单向量过滤与观察级出处）**：在 §2、§4、§9、§10 消除自相矛盾——明确 Milvus 标量存该 `(D,R)` 所有已发布观察的外包覆盖区间 `[min_from, max_to)`，双路搜索强制与 PG 按精确区间预选的 `(D,R)` 集合求交；PG 返回命中的 `observation_id`，观察级元数据（`doc_commit_sha`、`latest_milestone`、`see_also`、`supersedes`、`superseded_by`）从该观察取，不可变 `blob_sha`/`line_start`/`line_end` 从 `(D,R,chunk_id)` 取；说明扩展外包区间的发布顺序及边界点（如 10/19/20/29/30/39/40）验收规则。
4. **M-02（独立 Strata 缓存边界、HMAC 与 fence 生命周期）**：核实 `providers/cache/keys.py:95`、`providers/cache/redis.py:329`、`mcp/cache.py:99,145`、`mcp/service.py:300`、`runtime/cache_freshness.py:69`、`mcp/server.py:246` 后，在 §6、§9、§10 明确 Strata 使用独立类型化 `StrataEvidenceCacheStore`（不向企业接口传不兼容键/模型），保留键+payload 完整性校验（HMAC）、当前 fence 上原子写入、命中后 PG 全依赖复核，明确谁初始化/轮换 fence 以及冷 Redis/完整性校验失败时的旁路或 fail-closed 行为；企业缓存接口保持原契约。
5. **M-03（对比 v2 `structured_metadata` JSON 预过滤 vs 独立 collection，落实最小改造与装配入口）**：核实 `runtime/composition.py:145,348`、`providers/index/milvus.py:389,495`、`providers/index/projection.py:87`、`services/local_evidence/scope.py:203` 后，在 §2、§4、§9 显式对比两条路径：
   - 路径 A：沿用现有 `atlas_chunks` v2 ACL schema，在 `structured_metadata` JSON 中增加 Strata 有类型元数据键 + `scope.py` 有类型 JSON 路径前置过滤 + 独立期望投影（不改原 v2 schema 序列化和企业端点）；
   - 路径 B：独立 collection，给出必须使用物理列的实证理由以及显式构造 `MilvusIndexProvider(collection_name=...)` 覆盖入库/检索/核验/修复的全部装配点。
   基于真实源码约束给出明确选型与共存验收点（若新增了未在附录列出的 vendor 接口位置，一并核对行号与声明）。
6. **M-04（含 Markdown 表格小节的父段表示）**：核实 `providers/parsing/markdown.py:335`、`services/ingestion/validation.py:410`、`domain/indexing/models.py:201`、`services/local_evidence/scope.py:160` 后，在 §3、§9 明确 Strata `kep_parser` 在持久化前将准入 H3/H4 小节（含内嵌 Markdown 管道表格与表后 Note/例外）统一构建为规范文本元素保留原始 Markdown 表格文本，生成 `TEXT_PARENT` 与 `TEXT_CHILD`，并将 Strata 检索限定为 `TEXT_CHILD`（不改 vendor 原生 `TABLE` 管线）；补一例“含表 + 表后 Note”的回取与行切片验证推演。

验证与提交要求：
1. 重跑针对 `docs/atlasrag-recon.md` 的结构、全部源码 `文件:行号` 存在性、以及附录 AST 声明校验脚本；确保 0 失效引用、10 节齐全。
2. 在 Strata 根目录重跑 `/home/melon/projects/Strata/.venv/bin/python -m pytest` 确认冒烟测试仍通过，并确认 `vendor/AtlasRAG` 仍干净且位于 `strata/m1@911380c5d349db2e4c52c8393f0a0e6a05fadb8e`。
3. 在 Strata 主仓 `main` 提交本次修复：`P1.0: address review-r1 findings in AtlasRAG recon`（暂存 `docs/atlasrag-recon.md` 以及 `.orchestrator/phases/P1.0-bootstrap-recon/` 下本轮新增的 `worker-impl-r1.md`、`prompt-review-r1.md`、`review-r1.md`、`triage-r1.md`、`prompt-worker-fix-r1.md`；不要暂存被忽略文件或废弃稿；**禁止 `git push`**）。

报告产出：
将修复与验证报告写入 `/home/melon/projects/Strata/.orchestrator/phases/P1.0-bootstrap-recon/worker-fix-r1.md`（逐条对照 H-01/H-02/M-01/M-02/M-03/M-04 列出修订位置、关键变更、校验命令与结果、commit SHA）。
最后一条回复只写报告的绝对路径。
