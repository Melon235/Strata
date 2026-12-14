# Strata P1.3 G3 断言修复

`main` 提交 `530e8ecce07471381e967396a2069522e98e114f`。提交只包含 `tests/test_e2e_revocation.py`。AtlasRAG 工作区干净，分支为 `strata/m1`，HEAD 为 `ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。未执行 push。

宿主机首轮为 10 通过、1 失败，失败发生在断言 `first.reused`。Adapter 的 `reused=True` 对应已发布的 `(snapshot_id, doc_id)` 幂等重放。新观察可沿用现有物理修订，发布后仍返回 `reused=False`。见 `src/strata/adapters/atlasrag_adapter.py:207`、`:1717`、`:1737`、`:1759`。

修正后先从 PG 读取原快照中 KEP-9901 唯一已发布观察的物理文档及修订 ID，再断言新观察返回 `reused=False`、物理二元组相等、语料代次加 1、失效标记保持清除。后续新建物理文档与 fence 的断言保持原样。见 `tests/test_e2e_revocation.py:506`、`:534`。

P1-01 核对结果见 `src/strata/cache.py:475`。Redis 初次读回独立可信值后，`recover_if_due()` 根据 PG 标记轮换 fence 并清除标记。再次读取时，barrier active fence 和 Redis 都是此次轮换值，与独立可信值的三方相等条件失败。用例已等待恢复间隔，因此 owner 标记旁路后再执行 `enforce()`，成功建立新 fence 后才更新独立可信值。当前请求仍拿到 `None`，对应内部 `BYPASSED` 与空 `expected_fence`。见 `vendor/AtlasRAG/src/atlasrag/runtime/cache_freshness.py:69`、`:97`、`:119`，`src/strata/cache.py:438`、`:464`、`:477`、`:487`，以及 `src/strata/pipeline/service.py:393`、`:414`。现有 `tests/test_e2e_revocation.py:541` 起的断言与该流程一致。

## 验证

以下命令均在 `/home/melon/projects/Strata` 执行。

| 命令 | 结果 |
|---|---|
| `.venv/bin/python -m pytest` | 141 passed, 36 deselected in 5.05s |
| `.venv/bin/python -m ruff check src tests` | All checks passed! |
| `.venv/bin/python -m mypy src` | Success: no issues found in 18 source files |
| `HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -m integration tests/test_e2e_revocation.py::test_t6_same_physical_generation_then_new_physical_pg_marker -q -rs` | 1 skipped in 2.31s。沙箱连接回环 PG 和 Milvus 均返回 `PermissionError`。 |

## 宿主机定向复跑

沿用首轮真实容器栈和 CUDA 模型缓存，Redis DB 15 专供该次运行。

```bash
cd /home/melon/projects/Strata
HF_HUB_OFFLINE=1 \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata_local_dev@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_REDIS_URL='redis://127.0.0.1:16379/15' \
/home/melon/projects/Strata/.venv/bin/python -m pytest -m integration \
  tests/test_e2e_revocation.py::test_t6_same_physical_generation_then_new_physical_pg_marker -vv -rs
```
