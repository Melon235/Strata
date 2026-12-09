# 总结论：需修复高或中风险后复审

P1.0 第 1 轮独立审查发现 **2 项高风险、4 项中风险**，均在 D3 勘察与接口草案。D1/G1、D2/G2、G4 通过核查。G3 需复审。以下问题可在本阶段通过修订勘察、接口约束和验收推演解决，无须提前实现 P1.1/P1.2。

审查对象为 Strata 首个提交 `305836da5c876fa9d05305bb6d9dc90dcf9b2af5`，对照 `strata/m1@911380c5d349db2e4c52c8393f0a0e6a05fadb8e`。下文 vendor 源码位置相对 `vendor/AtlasRAG/src/atlasrag/`。

## 高风险必须修正

### H-01　修复请求的 auto 路由可以跳过 4A

**位置**　`docs/atlasrag-recon.md:136`、`:139`、`:145`、`:157`。上位约束见 `docs/strata_design_v0_3.md:19`、`:237`、`:281`。

**触发条件与影响**　用户发起普通修复请求，使用默认 auto，路由器给出格式正确的 history，召回只命中已授权草案。草案把已判定的 intent 放入 ReadContext，只对 active 执行硬闸门，history 路径交付原文。这样一次路由误判就足以将草案注入修复上下文。B 只比较显式 active 与 history，两例均可通过而遗漏这一分支。

**修正建议**　在 §9–10 明确区分用户明确请求历史的依据与模型预测。仅有模型输出 history 不能放行历史正文。最简单的实现约定是仅显式 `mode="history"` 放行，auto 对含糊意图走 active。给 B 加一行验收推演：auto 修复请求、路由返回 history、仅命中授权草案，预期 `EXPIRED_OR_DRAFT_ONLY`、空证据，缓存与后置模型均遵守服务端裁决。保留显式 history 的正例。

::code-comment{title="[P1] 约束 auto 路由的历史正文权限" body="让服务端依据用户明确请求决定历史正文能否交付，并覆盖 auto 修复被误路由到 history 的验收分支。" file="/home/melon/projects/Strata/docs/atlasrag-recon.md" start=136 priority=1}

### H-02　撤权事务未覆盖随后发布的物理版本

**位置**　`docs/atlasrag-recon.md:94`、`:130`、`:149`、`:159`。底座见 `repositories/postgres/documents.py:169`、`repositories/postgres/domain_security.py:135`、`mcp/revalidation.py:134`。

**触发条件与影响**　C 的控制端更新当时已存在的所有物理文档并推进 epoch。与此同时，一个已经取得旧授权配置的导入任务为同一逻辑 KEP 创建新物理文档，并在撤权提交后发布。草案没有指定由撤权事务持久更新哪一条逻辑 KEP 授权记录，也没有规定发布者如何与该事务串行化。vendor 的文档权限更新按单个物理 ID 执行，epoch 本身不保存被移除的主体。若新文档沿用旧名单，PG 会按新 epoch 接受该行，缓存 miss 重新检索也可能重新交付已撤权的 KEP。C 的顺序读缓存样例覆盖不到这条路径。

**修正建议**　指定一处按逻辑 KEP 保存的当前 ACL 及版本。撤权和所有物理版本的可见发布共用该记录的锁或版本比较。撤权事务更新逻辑策略、已发布物理行及受影响域 epoch；发布新版本时在同一发布事务内读取最新策略或核对其版本，过期任务重新裁决。补充“开始导入 → 撤权提交 → 新版本发布”的 C 变体，验证同一合法 JWT 在新、旧切面的探针、正文与关系输出仍无 3939。保留新物理行默认空 ACL。

::code-comment{title="[P1] 将逻辑 KEP 的撤权绑定到新版本发布" body="只枚举当前物理文档会漏掉在途或后建版本。为导入和撤权指定同一份当前授权记录及发布时的版本检查。" file="/home/melon/projects/Strata/docs/atlasrag-recon.md" start=94 priority=1}

## 中风险建议修正

### M-01　不连续有效期缺少可执行的单向量过滤规则

**位置**　`docs/atlasrag-recon.md:44`、`:46`、`:64`、`:131`。底座见 `providers/index/schema.py:146`、`services/local_evidence/scope.py:221`。

**触发条件与影响**　同一三元组在 [10,20) 和 [30,40) 两次出现。报告正确要求 PG 保留两段区间，同时又要求每个 child 只有一条向量、该行有一对 from/to 标量。若标量保存其中任一段，另一段即使通过 PG 的 (D,R) 预选，也会被 Milvus 的 AND 条件滤掉。报告解释了如何阻止空档误命中，尚未说明如何保证两边都能召回。两个观察还可能有不同的文档提交、里程碑或关系，只用第 52 行的 (D,R,chunk_id) 无法选定这些字段的出处。

**修正建议**　在 §2、§9 给出一套一致的投影和联结规则。例如 Milvus 的一对标量存覆盖所有观察的外包区间 [10,40)，两路搜索都强制与 PG 按精确区间预选的物理对求交。PG 返回命中的观察 ID，出处和关系从该观察取，父段行号与 blob 从不可变段记录取。写明扩展区间的发布顺序。验收在 10、19、20、29、30、39、40 逐点检查，两个有效期均能召回，中间空档为空，向量计数不变。

::code-comment{title="[P2] 指定多段有效期的 Milvus 标量语义" body="PG 预选可以排除空档，还需给出能保留两侧有效期的索引条件，并按选中的观察返回出处。" file="/home/melon/projects/Strata/docs/atlasrag-recon.md" start=46 priority=2}

### M-02　独立缓存键空间和载荷无法直接复用现有 Redis 接口

**位置**　`docs/atlasrag-recon.md:92`、`:96`、`:133`。底座见 `providers/cache/keys.py:95`、`providers/cache/redis.py:329`、`mcp/cache.py:99`、`mcp/cache.py:145`。

**触发条件与影响**　将草案中的 Strata 专用键传给现有企业读写接口，双方都会先校验固定前缀和六个分量。换回企业键仍有响应模型约束。另写包装器时，差距表只列 PG 复核、fence 与 CAS，遗漏了原接口将键与序列化载荷绑定的 HMAC 验真步骤；PG 对引用的复核无法证明缓存中的正文、摘要或状态与原发布结果相符。独立装配时还需确定谁建立有效 fence，空 Redis 上服务读到空 fence 会报错，见 `mcp/service.py:300`。

**修正建议**　指定兼容的存储边界。可采用独立 Strata store，限定专用键和有类型的响应封装，保留键与 payload 的完整性校验、当前 fence 上的原子写入，以及命中后的 PG 全依赖复核。说明由谁初始化/轮换 fence，或如何接入现有 freshness 服务及其缓存旁路语义，见 `runtime/cache_freshness.py:69`、`mcp/server.py:246`。补充空缓存首次写、正常命中及完整性校验失败时的预期；企业接口保持原契约。

::code-comment{title="[P2] 落实 Strata 缓存与 vendor 的兼容边界" body="固定键校验、响应模型、载荷认证与 fence 初始化都会影响专用缓存能否安全读写，需在最小改造表中落实。" file="/home/melon/projects/Strata/docs/atlasrag-recon.md" start=133 priority=2}

### M-03　新增 collection 方案遗漏生产装配约束，最小性尚未成立

**位置**　`docs/atlasrag-recon.md:131`、`:141`。底座见 `runtime/composition.py:145`、`:348`、`providers/index/milvus.py:495`。

**触发条件与影响**　沿 vendor 生产装配传新 schema 时，构造器仍显式使用 `COLLECTION_NAME`，指向 `atlas_chunks`。若其中已有 v2 collection，初始化会按新 schema 比对并报错。报告说明了 enterprise mount 的版本守卫，却没有给出 Strata 专用 collection 的装配入口。原 schema 已有 JSON 字段，compiler 已使用嵌套 JSON 路径作前置过滤，写入与读回投影均传递该字段，见 `services/local_evidence/scope.py:203`、`providers/index/milvus.py:389`、`providers/index/projection.py:87`。现有类型确实限制业务键，但不能仅据此判定必须另建 schema 并修改全部 v2 分支。

**修正建议**　在 §9 比较两条路径。优先评估在现有 ACL schema 中增加 Strata 专用的有类型 JSON 元数据、过滤编译及独立期望投影，保留原类型序列化结果。若必须用独立 collection，给出选用专用物理列的理由和独立构造 `MilvusIndexProvider(collection_name=...)` 的位置，明确入库、检索、核验和修复使用同一实例或同一配置。验收包含既有 v2 collection 与新路径共存。

::code-comment{title="[P2] 明确专用 collection 的真实装配入口" body="默认生产装配固定使用 atlas_chunks。评估沿用现有 JSON 字段，或明确独立注入新 collection 的所有读写路径。" file="/home/melon/projects/Strata/docs/atlasrag-recon.md" start=131 priority=2}

### M-04　带 Markdown 表格的小节缺少完整父段映射

**位置**　`docs/atlasrag-recon.md:54`、`:82`、`:129`。底座见 `providers/parsing/markdown.py:335`、`services/ingestion/validation.py:410`、`domain/indexing/models.py:201`、`services/local_evidence/scope.py:160`。

**触发条件与影响**　一个准入 H3 小节包含正文、管道表格以及表后的适用例外。锁定版 Markdown parser 会生成 TABLE 元素，校验器拒绝文本父段的来源 span 指向 TABLE。原生表候选又没有 parent_id，而默认检索同时接受 TEXT_CHILD 和 TABLE。若沿用原表元素，按草案统一生成 TEXT_PARENT 引用时会丢表、无法回指，或在构建校验阶段被拒。仅增加自定义切分回调没有解决解析时的表示问题。

**修正建议**　明确 Strata 专用解析器如何在持久化前保留一份完整小节。例如将含表的小节按原 Markdown 文本建规范元素，在其内生成文本子段，并将 Strata 检索范围限定为 TEXT_CHILD。也可给出独立表到其完整小节的显式映射。用含表及随后的 Note 的冻结片段推演，验证表内命中能回到同一完整父段，原始行切片一致，原生 TABLE 管线继续通过。

::code-comment{title="[P2] 为章节内表格指定可校验的父段表示" body="原生 TABLE 不能作为文本父段来源，也没有 parent_id。需要在 KEP 解析时确定表示，再验证表格与例外可整体回取。" file="/home/melon/projects/Strata/docs/atlasrag-recon.md" start=54 priority=2}

## 低风险后续注意

无。

## 完成项与验证记录

| 检查 | 独立核查方法与结果 |
|---|---|
| D1/G1 | 读取 pyproject、README、冒烟测试、全部包文件。构建后端、五项运行依赖、dev 组、uv 本地源、src 发现与 pytest 配置符合定稿，四个包文件大小均为 0。根目录执行 `PYTHONDONTWRITEBYTECODE=1 /home/melon/projects/Strata/.venv/bin/python -m pytest -p no:cacheprovider`，退出 0，1 passed。 |
| wheel | 从 /tmp 用 `/home/melon/projects/Strata/.venv/bin/python -I -B -` 读取 Worker 现有 wheel。独立断言 METADATA 中项目名、Python 区间及五项依赖，核对临时构建输入与指定提交、wheel 内四个包文件与 Git 对象字节一致。仅把 wheel 加到 sys.path 后四个模块均从 wheel 导入，atlasrag 从锁定 vendor/src 导入，退出 0。本轮使用已有构建产物。 |
| G4 | `git log -1 --format='%H\|%P\|%s'`、`git ls-tree -r --name-only HEAD`、`git check-ignore`、vendor 的 `git status --short --branch`、`git rev-parse HEAD` 和 `git diff --exit-code HEAD`。主仓 main 首个提交、说明、22 个文件及忽略范围符合要求。已提交的编排规范、脚本与阶段材料符合 Worker 暂存说明。vendor 分支和完整 SHA 一致，工作区干净。审查开始时主仓另有未跟踪的 Worker 交接报告和本轮审查任务书。 |
| D2/G2 | 读取 Worker 记录的绝对解释器命令及原日志。正式日志 `/tmp/strata-p10-loopback.log:10`、`:231` 至 `:235` 显示 collected 4184、deselected 129、selected 4055，4052 passed、4 skipped、0 failed、0 error。4 次 skip 中 1 次发生在收集阶段，4052+3=4055。3 次缺 Playwright，1 次缺 deepeval。Worker 记录正式退出 0，耗时 417.14 秒。两次中断另列：首轮日志可数出 1493 个进度点，第二轮末行是 1987 passed、12 failed、1 skipped、129 deselected；正式计数未混入中断运行。本轮核对原日志，未重跑完整 vendor 基线。 |
| D3 检索与 ACL | 对照四个真实入口、PG ACL/current 检查、Milvus 双路过滤、RRF、BGE 和父段回读源码。企业服务第 388 行复核、391 行 rerank、394 行选择、398–401 行判空、402 行展开前复核的顺序成立。使用 `/home/melon/projects/Strata/.venv/bin/python -B -` 调用 vendor 自带的内存 Harness，设置评分为 0.40，观察 rerank 返回池并继续原服务，实得 `max=0.4 >= 0.35, MCP=EMPTY/AMBIGUOUS_LOCAL_EVIDENCE, expand=0`，退出 0。逐段阈值接入点成立。 |
| D3 回归抽查 | 在 vendor 根用同一解释器执行 `-m pytest -p no:cacheprovider -q`，环境设置 `PYTHONDONTWRITEBYTECODE=1`。选择 `tests/stage13/test_m3_revalidation_and_service.py` 的 `test_frozen_thresholds`、`test_local_identity_ranking_and_dual_filter`，以及 `tests/stage13/test_m4_evidence_cache_and_revocation.py::test_cached_hit_requires_fresh_pg_and_fence`。退出 0，7 passed。 |
| D3 其他结论 | 同 blob 改状态采用两个独立物理 document，各保留自己的 current，规避旧 revision 被排除的分析成立。同快照重放需在裸 build 前识别已发布键。默认 BM25 不提供区分大小写的完整符号保证；文本父段的 SourceAnchor 缺 Git blob 和行号。五项草案均有列出。A 的源和目标双侧授权、关系标识静默剔除，B 的显式模式对照，C 的已发布物理行撤权及域水位机制，与查阅的底座相符。 |

**改动文件清单**　仅新增 `.orchestrator/phases/P1.0-bootstrap-recon/review-r1.md`。

**假设与遗留问题**　按定稿把三样例视为后续行为推演。本轮以冻结源码、已有构建产物、原始日志及离线测试为证据；真实 KEP 原文、Milvus/PG/Redis 联调和 T1–T6 业务实测属于后续阶段。复审验收为上述六项在勘察正文、差距表和相应样例中一致闭合。

**需要 Orchestrator 协助的事项**　无需补装依赖或代跑服务。请将六项发现交给 Worker 修订勘察报告后送复审。
