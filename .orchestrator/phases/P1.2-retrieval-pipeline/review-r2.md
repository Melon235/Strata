# 总结论：通过

对比 Strata `4b92cce..545ef1a` 的全部 5 个改动文件，5 项采纳问题均已闭合，未发现本次修复引入新的高、中风险缺陷。M-01 按分诊裁决维持原有锁范围，L-01 的宿主归档已核实。

## 逐项复核

| 编号 | 结论 | 源码和测试依据 |
| --- | --- | --- |
| H-01 | 已闭合 | `src/strata/models.py:645` 识别共用前缀、重复前缀及斜杠两侧有空格的并列编号，`:662` 仅在当前观察声明的关系集合内补查独立数字。子段和父段均调用同一引用检查（`src/strata/adapters/atlasrag_adapter.py:1250`、`:1383`）。反向 ACL 测试取冻结 3939 第 328–333 行的真实子段及其关系，断言 BGE、父段展开均零调用，回执仅含授权源 3939。另一测试让 verifier 对两个同属 3329 的父段给出含 `KEP-3329/3939` 的冲突摘要，确认 verifier 已调用、响应全空且未进入业务发布。见 `tests/test_probe_and_acl.py:764`、`:786`、`:824` 和 `tests/test_router_and_verifier.py:419`。 |
| H-02 | 已闭合 | `src/strata/adapters/atlasrag_adapter.py:1000` 保留锁后首次到期检查。`:1122` 在所有授权查询和逐依赖身份核对完成后再次取时钟，检查与 `yield` 之间没有异步等待。verifier 和发布都经过这道门（`:1130`、`:1140`）。可控时钟测试恢复真实读门和发布方法，在第二次物理文档查询完成时将时钟推进到恰好等于 `exp`。分别启用、关闭 verifier，断言零派发、全空错误回执，且两次取得的连接均已归还。见 `tests/test_probe_and_acl.py:555`、`:577`、`:634`。 |
| M-02 | 已闭合 | 自由文本中的目录简写要求连字符后以字母开头，规范路径单独识别（`src/strata/models.py:648`）。正例取冻结 3329 第 371 行，将 `40-42` 同时放入冲突点和逐字摘录，实际调用生产校验器并得到 `CONFLICT_DETECTED` 和两份证据。未选 KEP 的目录、规范路径和并列编号仍有拒绝断言。见 `tests/test_router_and_verifier.py:448`、`:487`、`:419`。 |
| M-03 | 已闭合 | `tests/test_probe_and_acl.py:999` 经真实 `StrataService`、`AtlasRagAdapter.search_children`、Dense/BM25 检索器和 `RerankerService` 运行。五个故障组分别触发 Dense、BM25 的 `UNAVAILABLE`、缺少 reranker、真实 BGE 未初始化、评分异常导致候选池降级。底座转换点见 `vendor/AtlasRAG/src/atlasrag/services/local_evidence/retrieval.py:150`、`:189`，同目录 `reranking.py:62` 及 `vendor/AtlasRAG/src/atlasrag/providers/reranker/bge.py:168`。测试核对底层调用及全空错误回执。健康空召回对照同时要求 `INSUFFICIENT_EVIDENCE`、有效 stamp 和一次发布复核（`tests/test_probe_and_acl.py:1039`）。 |
| M-04 | 已闭合 | 当 `(repo, commit)` 偏离冻结默认值，`src/strata/config.py:72` 在构造目标前检查宿主是否显式提供 `COMMIT`、`COMMIT_TS`、`VERSION`，缺项即报错。测试覆盖只改 SHA、只改仓库、三元组分别缺项、完整切换后采用新切面并清空旧 tag，以及非法版本。见 `tests/test_probe_and_acl.py:356`、`:388`、`:427`。 |

## 分诊与宿主证据

- **M-01 已按裁决核对。** 适配器 diff 仅增加 `yield` 前的到期检查。本地 BGE 评分仍在 PG 读事务退出后执行，外置 verifier 继续使用持锁派发门。见 `src/strata/adapters/atlasrag_adapter.py:1122`、`:1272`、`:1290`。
- **L-01 已闭合。** 逐一匹配宿主日志和 JUnit 中的 14 个用例，结果为 **14 passed in 630.05s**，零失败、错误或跳过。默认排序 T3 用例的 `kep_3939_one_hop_bge_scores` 属性保存了 10 个不同父段 ID 及实得分数，范围为 **0.529385–0.994979**。测试先筛出从 3329 一跳到达的 3939 父段，再断言至少一项进入最终证据。见 `g3-integration-r2.log:12`、`:26`、`g3-junit-r2.xml:1` 及 `tests/test_retrieval_integration.py:347`。

## 独立验证

- 在离线沙箱运行 `.venv/bin/python -m pytest -p no:cacheprovider -q`，**101 passed, 25 deselected**。运行 `.venv/bin/python -m ruff check --no-cache src tests` 通过，`.venv/bin/python -m mypy --cache-dir=/dev/null src` 检查 16 个源文件通过。G3 结果来自本提交的宿主归档。
- 使用冻结清单载入 3 篇 KEP，对全部 **52 个父段、316 个子段** 独立扫描已声明关系编号的 ASCII 标识符边界，并逐段与生产提取结果比较。两者一致，其中 2 个父段、3 个子段含已声明的关系编号。
- 主仓 HEAD 与 `main` 均为 `545ef1a5f3b25ba868804198387f76e621be0b9c`，`git diff --check 4b92cce 545ef1a` 通过。`vendor/AtlasRAG` 为 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`，`git status --porcelain --untracked-files=all` 输出为空。

高风险必须修正：无。中风险建议修正：无。低风险后续注意：无。本轮仅写入本报告，无待补验事项。
