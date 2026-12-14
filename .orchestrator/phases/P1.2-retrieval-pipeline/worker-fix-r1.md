# Strata P1.2 · R1 修复报告

本地 `main` 提交为 `545ef1a5f3b25ba868804198387f76e621be0b9c`，提交说明为 `P1.2: close accepted review R1 findings`。本轮闭合 5 项采纳结论，新增 21 个离线用例。AtlasRAG 工作区干净，仍位于 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。

## 逐项修复

| 编号 | 修订与验证 |
| --- | --- |
| H-01 | `src/strata/models.py:645`、`:654`、`:662` 识别共享 `KEP-` 前缀的斜杠并列编号，并在观察已声明的关系集合中按 ASCII 词边界识别独立数字。`tests/test_probe_and_acl.py:764`、`:768` 检查连续和留空格的写法、标识符边界与规范路径。`:786` 用冻结 `KEP-3939/README.md:328–333` 的实际子段覆盖反向 ACL。仅授权 3939 时，整个子段在 BGE 前被剔除，回执依赖仅为授权源 3939。`tests/test_router_and_verifier.py:419` 验证两个已选父段同属 3329 时，冲突摘要中出现 `KEP-3329/3939` 会生成全空 `AUTH_OR_SERVICE_ERROR`。 |
| H-02 | `src/strata/adapters/atlasrag_adapter.py:1000` 保留拿锁后的首次到期检查，`:1122` 在授权查询与逐依赖核对之后、交出事务之前再次检查 `now < exp`。`tests/test_probe_and_acl.py:547` 用可控时钟让 JWT 恰好在已授权文档查询完成时到期。外置 verifier 收到零次派发，发布门返回全空错误回执，两条测试均确认连接已归还。 |
| M-02 | `src/strata/models.py:648` 要求目录简写的连字符后以 ASCII 字母开头。`tests/test_router_and_verifier.py:448` 使用冻结 `KEP-3329/README.md:371` 的 `40-42` 原文作为逐字摘录，验证合法冲突返回 `CONFLICT_DETECTED`。同文件的未选 KEP 引用反例继续通过。 |
| M-03 | `tests/test_probe_and_acl.py:999` 使用真实 `StrataService`、`AtlasRagAdapter.search_children`、Dense/BM25 分支和 `RerankerService`。在底层注入 Dense/BM25 不可用、缺少 reranker、未初始化的 BGE，以及使 rerank 池降级的 provider 异常。所有故障返回全空 `AUTH_OR_SERVICE_ERROR`、`stamp=None`、`dependencies=()`。两路健康但无候选时返回 `INSUFFICIENT_EVIDENCE` 并执行正常发布复核。 |
| M-04 | `src/strata/config.py:72` 在目标 `(repo, commit)` 变化时要求显式提供 commit、时间戳与版本，缺失项写入 `ValueError`。`tests/test_probe_and_acl.py:422`、`:427` 覆盖仅改 commit、仅改 repo、分别缺少三元组成员、完整切换和非法版本。 |

本地 BGE 的评分调用仍在候选复核事务退出后执行，见 `src/strata/adapters/atlasrag_adapter.py:1270`、`:1290`。测试所用的底座入口已核对 `vendor/AtlasRAG/src/atlasrag/services/local_evidence/retrieval.py:118`、`:176`、同目录 `reranking.py:46`、`:62`，以及 `vendor/AtlasRAG/src/atlasrag/providers/reranker/bge.py:161`、`:170`。

## 提交与离线验证

提交包含 `src/strata/models.py`、`src/strata/adapters/atlasrag_adapter.py`、`src/strata/config.py`、`tests/test_probe_and_acl.py`、`tests/test_router_and_verifier.py`。阶段记录和本报告留在工作区，提交留在本地。

| 命令 | 实际结果 |
| --- | --- |
| `/home/melon/projects/Strata/.venv/bin/python -m pytest` | 收集 126 项。`101 passed, 25 deselected in 4.20s`，0 失败、0 告警。 |
| `/home/melon/projects/Strata/.venv/bin/python -m ruff check src tests` | `All checks passed!`。 |
| `/home/melon/projects/Strata/.venv/bin/python -m mypy src` | `Success: no issues found in 16 source files`。 |
| `git -C vendor/AtlasRAG status --porcelain --untracked-files=all` | 空输出。 |
| `git diff HEAD^ HEAD --check` | 退出 0。 |

应用业务修复前定向运行新增的 21 个回归，得到 13 项失败、8 项通过。失败覆盖已接受的行为缺陷，通过项包括 M-03 的五类故障与健康空召回。应用修复后 21 项全部通过。

## 遗留与需要 Orchestrator 协助

离线用例使用冻结语料与内存或 mock provider。上一轮宿主日志 `g3-integration-r1.log` 记录 14 项通过。本提交的宿主 G3 留待复跑，并按分诊记录归档 T3 的 BGE 轨迹。

```bash
cd /home/melon/projects/Strata
HF_HUB_OFFLINE=1 \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata_local_dev@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_EMBEDDING_DEVICE=cuda \
STRATA_TEST_RERANKER_DEVICE=cuda \
/home/melon/projects/Strata/.venv/bin/python -m pytest -m integration tests/test_retrieval_integration.py -vv -rs \
  --junitxml=.orchestrator/phases/P1.2-retrieval-pipeline/g3-junit-r2.xml -o junit_family=xunit1
```
