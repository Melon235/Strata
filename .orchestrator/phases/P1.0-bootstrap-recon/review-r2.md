# 总结论：需修复新增中风险后复审

首轮 **H-01、H-02、M-01、M-02、M-03、M-04 全部已闭合**。本轮发现 **1 项新增中风险 R2-M-01**：修订后的响应缓存键遗漏会改变结果的一跳展开决策。修订勘察报告中的分键规则和一个验收样例即可处理。

审查对象为 `5343427fe399bfd27ee46a51a682c47291db1284`，已核实父提交为 `305836da5c876fa9d05305bb6d9dc90dcf9b2af5`。下表的修订位置均指该提交的 `docs/atlasrag-recon.md`；vendor 源码位置相对 `vendor/AtlasRAG/src/atlasrag/`。

## 高风险必须修正

无。

## 中风险建议修正

### R2-M-01　同一问题的不同一跳展开决策使用相同的响应缓存键

**位置**　`docs/atlasrag-recon.md:107`。对照父提交同文件第 92 行、修订后的第 157、176、178 行，以及 `docs/strata_design_v0_3.md:237`、`:241`。

**触发条件**　甲有权读 3329 和 3939。两次 auto 查询的主体、权限、切面、问题、改写查询、模型和最终展示策略完全相同，直接命中都是 3329。第一次路由决定沿 `see_also` 展开，结果含 3939 并被缓存。第二次的 `expand_1hop=false`。父提交把“路由决策”列入键，修订稿改列显式 mode 和最终展示策略，所列分量无法区分这两次调用。

**影响**　第二次可能收到本次检索计划未选择的 3939 正文；反向执行时又可能漏掉应展开的 3939。两个 KEP 都已授权且现行，载荷签名、fence、PG 依赖复核和 4A 均可正常通过。这里出错的是证据选择。

**修正建议**　在 §6 明确将实际执行的 `expand_1hop` 和 `rewritten_queries` 纳入主查询响应键的摘要，并在 §10 加入上述同题对照。仅切换一跳开关就应得到不同缓存键，两次结果各自与绕过缓存执行一致。可沿用现有请求摘要，不需要增加缓存组件。

::code-comment{title="[P2] 用实际的一跳展开决策区分响应缓存" body="两次 auto 调用可有相同展示策略与改写查询，却选择不同的 see_also 展开范围。请将实际执行的路由决策纳入键，并对照两次结果与各自无缓存时的证据集合。" file="/home/melon/projects/Strata/docs/atlasrag-recon.md" start=107 priority=2}

## 低风险后续注意

无。

## 首轮六项复核

| 编号 | 结论 | 修订位置与复核依据 |
|---|---|---|
| H-01 | 已闭合 | 第 98、160、168、178、186–190 行。服务端保留显式 mode，auto 即使预测 history 仍执行 4A。B 的三行分别覆盖 active、误判的 auto 和显式 history；只有最后一种交付已授权的草案正文。命中历史缓存也要按本次请求重新裁决。符合 v0.3 第 19 行。 |
| H-02 | 已闭合 | 第 109–111、151、172、192–194 行。发布与撤权先锁同一条逻辑 KEP 的 PG ACL 记录。撤权同步已发布物理行与受影响域 epoch；新物理行初始 ACL 为空，发布时在事务内重读授权版本。C 覆盖两种提交次序及同一 JWT 对新旧切面的查询。底座的物理文档更新和域 epoch 更新确为独立仓库操作，见 `repositories/postgres/documents.py:169`、`repositories/postgres/domain_security.py:135`。单条 PG 记录与事务满足本轮甄别边界。 |
| M-01 | 已闭合 | 第 46–55、63、77–79、174–176 行。每个 child 仅一条向量。PG 精确区间选出 (D,R,observation_id)，两路检索同时使用 PG 物理对与 Milvus 外包区间。10/19 选 O₁，20/29 为空，30/39 选 O₂，40 为空。扩区先核验投影再发布，缩区先关闭 PG 可见性。提交、里程碑及关系取自所选观察，blob 和行号取自不可变段。底座按成对 D/R 编译过滤，见 `services/local_evidence/scope.py:221`。 |
| M-02 | 已闭合 | 第 107、113–117、154、178 行。专用带类型的 store 使用独立键空间，HMAC 绑定键和完整封装，在当前 fence 上原子写入，命中后由 PG 复核依赖。单一 freshness owner 负责建立与轮换 fence，文中明确冷启动旁路、验签失败重算以及权限读取失败时的行为。已对照 `providers/cache/keys.py:95`、`providers/cache/redis.py:336`、`mcp/cache.py:127`、`runtime/cache_freshness.py:69`、`mcp/server.py:246`。原问题所要求的存储兼容与完整性边界已落实。 |
| M-03 | 已闭合 | 第 57、79、152、162–164 行。首选 A 沿用 v2 JSON，专用写入映射添加经过校验的子对象，全库核验从 PG 独立构造期望，区分普通行与 KEP。源码的确接受、写入和读回该 JSON，且有嵌套路径过滤先例，见 `providers/index/models.py:253`、`providers/index/milvus.py:389`、`providers/index/projection.py:87`、`services/local_evidence/scope.py:203`。备选 B 指明固定 collection 名称的装配点、兼容性检查及构建、恢复、核验、修复、同步和双路检索的注入位置。 |
| M-04 | 已闭合 | 第 67–69、150、174–175 行。KEP parser 在持久化前以规范文本保留表格、空行与表后 Note，生成 TEXT_PARENT/TEXT_CHILD，仅检索 TEXT_CHILD。样例从第 14 行命中回取第 10–16 行完整父段并按 blob 核对。与原生表元素、文本 span 限制及默认检索类型相符，见 `providers/parsing/markdown.py:335`、`services/ingestion/validation.py:410`、`domain/indexing/models.py:201`、`services/local_evidence/scope.py:160`。 |

## 验证记录与交付边界

- **提交范围**　核对 `git diff --name-status 305836d..5343427` 及 `git diff 305836d..5343427 -- docs/atlasrag-recon.md`。除勘察文档外，提交仅归档修复任务指定的五份既有阶段材料。工作区勘察文档与目标提交相同，`git diff --check 305836d..5343427` 通过。
- **源码证据**　使用项目解释器 `.venv/bin/python -B -` 直接读取两个 Git 版本的文档，独立解析路径、行号和附录声明。全文 271 处引用、213 个不同位置，其中 49 个位置为本次新增。逐项定位新增引用并核对相关调用上下文。用 AST 和 Python 词法边界比对 105 个声明的声明头及所列模型字段，其中新增 23 个，均与锁定源码一致。
- **vendor 锁定**　`git -C vendor/AtlasRAG branch --show-current` 为 `strata/m1`，`git -C vendor/AtlasRAG rev-parse HEAD` 为 `911380c5d349db2e4c52c8393f0a0e6a05fadb8e`。相对 HEAD 的 `git diff --exit-code HEAD` 退出 0，`git status --porcelain=v1 --untracked-files=all` 输出为空。
- **测试**　根目录执行 `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -p no:cacheprovider`，退出 0，1 passed。vendor 全量基线沿用首轮记录。本轮的“已闭合”指 P1.0 勘察结论和验收推演，业务联调留待实现阶段。
- **改动文件**　仅新增 `.orchestrator/phases/P1.0-bootstrap-recon/review-r2.md`。
- **遗留与协助**　仅 R2-M-01 待修订后复核。无需 Orchestrator 补装依赖或代跑服务。
