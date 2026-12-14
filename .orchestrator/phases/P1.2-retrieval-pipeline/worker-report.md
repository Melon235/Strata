# Strata P1.2 · 确定性检索管线实现报告

Strata 本地提交为 `main@4b92ccecb37f098aebe00801c07aee4b175a2b3e`，提交说明为 `P1.2: implement deterministic retrieval pipeline and T1-T5`。80 项离线测试通过，Ruff 和 mypy 通过。G3 收集 14 项，沙箱因回环套接字权限跳过全部 14 项，真实服务验收待宿主机代跑。

## 交付文件

| 文件 | 内容 |
| --- | --- |
| `data/probe_map.yaml` | v0.3 §3.4 的两组路径映射及原始 rationale。 |
| `src/strata/config.py`、`src/strata/auth.py` | 可信宿主配置、目标快照、HS256 授权和读上下文。 |
| `src/strata/models.py`、`src/strata/adapters/atlasrag_adapter.py` | 请求、证据、回执和依赖契约，以及 PG 授权预选、AtlasRAG 检索与安全闸门。 |
| `src/strata/pipeline/probe.py`、`src/strata/pipeline/router.py`、`src/strata/pipeline/budget.py` | 纯 PG 探针、可注入路由、父段排序与原子预算。 |
| `src/strata/pipeline/verifier.py`、`src/strata/pipeline/service.py` | 4A 裁决、复核及冲突摘要、统一发布复核。 |
| `tests/test_probe_and_acl.py`、`tests/test_router_and_verifier.py` | 59 个新增离线用例。 |
| `tests/test_retrieval_integration.py` | 14 个 G3 用例，覆盖 T1–T5、关系、撤权、变更水位及取消。 |

本地提交包含以上 13 个文件。AtlasRAG 工作区干净，位于 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。

## 设计与安全边界

| 边界 | 实现及依据 |
| --- | --- |
| 可信输入与认证 | `src/strata/config.py:23`、`:37`、`:62` 从冻结清单和宿主环境绑定版本与切面。`src/strata/auth.py:55`、`:72` 使用 `JwtPrincipalResolver.resolve` 和固定 `clock_skew_seconds=0`，校验严格过期边界，并用 `KEP_DOMAIN` 与授权主体派生 scope。请求模型拒绝额外身份和切面字段，路径与状态形状见 `src/strata/models.py:370`、`:387`、`:413`、`:457`。 |
| PG 唯一安全闸门 | `src/strata/adapters/atlasrag_adapter.py:978` 先锁按域排序的 `domain_security_state FOR SHARE`，再锁 `strata_corpus_state` 的 `id=1`，随后才取时钟并核对 `exp`、`iat > min_token_iat`、epoch 与 generation。在同一连接中按精确半开区间、逻辑 ACL 与物理 current/ACL 预选 `(D,R,observation_id)`。`:1099` 重校读上下文与依赖，`:305` 回收连接，`:1131` 将发布事务交给调用方的 `AsyncExitStack`。P1.1 `authorized_at` 保留调用契约（`:955`）。 |
| 纯 PG 探针与业务状态发布 | `src/strata/pipeline/probe.py:61`、`:65` 对规范路径做边界匹配，投影授权现行元数据，记录参与判定的已授权依赖，空匹配也过发布闸门。`src/strata/pipeline/service.py:121` 统一发布四类业务状态，传递同一个 `publication` 并生成 `ReadContextStamp`。认证、授权、存储、模型或闸门错误返回空的 `AUTH_OR_SERVICE_ERROR`，回执依赖为空且 stamp 为 `None`。 |
| 检索、字面量与子段 Q1 | `src/strata/adapters/atlasrag_adapter.py:1163` 编译已发布物理对、目标时间与角色过滤。`:426` 对去重后的 Dense 问句做 RRF，`:444` 在同一授权物理对和角色内执行 PG 精确符号扫描，保留大小写与标识符边界，合并一次 BM25 的真实分值。`:1248` 整段排除含受限引用的 child，`:1270` 附近复核依赖和 PG 规范出处，`:1288` 使用锁定版 BGE 重排并丢弃无分尾部。 |
| 父段 Q1 与代次依赖 | `src/strata/adapters/atlasrag_adapter.py:1325` 先重校物理对与观察，再通过 `ParentContextService.expand` 回取整段并对照 PG 的 blob、章节与角色。`:394` 和 `:1381` 按原始关系检查子段和父段的显式引用，整段排除时只记已授权源观察，放行时记录支持源文链接的已授权目标观察。该检查覆盖显式 `history`。 |
| Q2、4A 与一跳 | `src/strata/models.py:619`、`:631` 做语义里程碑判定，适用性依赖原始 `superseded_by` 是否非空。`src/strata/adapters/atlasrag_adapter.py:545`、`:1425` 在授权快照图上做一跳或深度上限 5 的取代链追踪，并保存已授权经过节点。`src/strata/pipeline/service.py:188`、`:195` 只凭显式 `history` 放行历史正文，按观察去重展开。公开证据保留 `is_current_at_target` 与原始状态。 |
| 路由、预算与冲突 | `src/strata/pipeline/router.py:38` 在 M1 默认关停时走确定性路径，启用时只传问题、符号和路径，限时验证后可回退。`src/strata/pipeline/budget.py:21`、`:46`、`:77`、`:111` 固定缓存内 tokenizer，按完整父段排序、去重及计数，段数上限 3，首段超限直接判不足。`src/strata/pipeline/service.py:279` 与适配器 `:1125` 的 `hold_verifier_gate` 在限时外置调用期间维持共享事务。`src/strata/pipeline/verifier.py:62`、`:136` 只派发必要父段字段，冲突按两个不同的已选现行父段 ID 校验，支持两段来自同一 KEP。服务端限制摘录为 240 字符并校验逐字来源和 KEP 引用，再构造对外摘要。 |

实际复用的 vendor 入口包括 `mcp/config.py:86`、`mcp/auth.py:243`、`domain/mcp.py:123`、`repositories/postgres/domain_security.py:59`、`repositories/postgres/documents.py:147`、`services/local_evidence/scope.py:172`、`:208`、同目录 `retrieval.py:118`、`:176`、`fusion.py:61`、`reranking.py:46`、`parent_context.py:86`。模型缓存初始化接口见 `vendor/AtlasRAG/src/atlasrag/providers/embedding/qwen.py:115` 和 `vendor/AtlasRAG/src/atlasrag/providers/reranker/bge.py:95`。

## 验证

| 命令 | 实际结果 |
| --- | --- |
| `/home/melon/projects/Strata/.venv/bin/python -m pytest` | `105 items / 25 deselected / 80 selected`，`80 passed, 25 deselected in 2.91s`，0 失败、0 告警。 |
| `/home/melon/projects/Strata/.venv/bin/python -m ruff check src tests` | `All checks passed!`。 |
| `/home/melon/projects/Strata/.venv/bin/python -m mypy src` | `Success: no issues found in 16 source files`。 |
| `/home/melon/projects/Strata/.venv/bin/python -m pytest --collect-only -m integration tests/test_retrieval_integration.py` | `14 tests collected in 1.07s`。 |
| `HF_HUB_OFFLINE=1 STRATA_TEST_EMBEDDING_DEVICE=cuda STRATA_TEST_RERANKER_DEVICE=cuda /home/melon/projects/Strata/.venv/bin/python -m pytest -m integration tests/test_retrieval_integration.py -q -rs` | `14 skipped in 1.13s`。`127.0.0.1:15432` 与 `127.0.0.1:29530` 均返回 `PermissionError`。 |
| `git -C vendor/AtlasRAG status -sb`、`git -C vendor/AtlasRAG status --porcelain --untracked-files=all`、`git diff HEAD^ HEAD --check` | vendor 状态只有 `## strata/m1...origin/strata/m1`，porcelain 空输出，差异格式检查退出 0。 |

单独以 `HF_HUB_OFFLINE=1 PYTHONPATH=src /home/melon/projects/Strata/.venv/bin/python -` 调用生产 tokenizer，确认只计完整父段正文。四个冻结锚点的实际计数为 `JobSpec API` 1762、`Evaluation` 362、`Defaulting and validation` 91、`Preemption Retry Matrix` 96。T4 问句另用本地缓存 BGE 的 CPU FP32 抽样校对，表格 child 得 0.88071，抽取的 20 个 3329/3939 相关词候选最高为 0.01221。此抽样用于确定测试问句，实际 Milvus 候选与 CUDA 排序留待 G3。

集成断言入口见 `tests/test_retrieval_integration.py:257`、`:296`（T1、T2），`:329`、`:370`、`:566`（T3 真实排序归因、开关对照、取代链与环），`:411`、`:451`、`:500`（T4、T5、角色）。发布门的撤权、水位与续签、锁持有、等锁过期覆盖在 `:670`、`:715`、`:741`。Verifier 派发前撤权、等待结果以及主动取消后写者提交分别见 `:784`、`:822`。离线用例使用注入的轻量计数器，真实 tokenizer 使用本地缓存单独验证。

## 假设、遗留与需要 Orchestrator 协助

- 目标代码快照采用冻结清单默认值，可信宿主可覆盖 repo、commit、时间和版本。M1 路由与 verifier 默认关闭。后续运输层传入 `publication` 栈并在有界发送结束时关闭它。
- G3 需要已有 Postgres 17.8 和 Milvus 2.6.20、本地冻结原文，以及 CUDA 上已缓存的 Qwen3 `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3` 和 BGE `953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e`。测试按唯一 schema 与 collection 隔离，执行账号需有创建和清理权限。schema DSN 复用 `tests/test_ingest_integration.py:253` 的 `urlencode(..., quote_via=quote)`。P1.2 验收环境只需上述 PG/Milvus 和本地模型。
- 在宿主机运行下列命令，留存 14 项通过、失败、错误和跳过计数及真机 T3 BGE 轨迹。最终的 T1–T5 和并发闸门验收以该运行记录为准。

```bash
cd /home/melon/projects/Strata
HF_HUB_OFFLINE=1 \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata_local_dev@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_EMBEDDING_DEVICE=cuda \
STRATA_TEST_RERANKER_DEVICE=cuda \
/home/melon/projects/Strata/.venv/bin/python -m pytest -m integration tests/test_retrieval_integration.py -vv -rs --junitxml=/tmp/strata-p12-g3.xml -o junit_family=xunit1
```
