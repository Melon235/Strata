# Strata P1.1 · Worker 实现与验证报告

两仓已完成本地提交。G1、G2、G4 通过，G3 的七项用例已编写并完成收集，当前待真实容器栈验收。

| 仓库 | 分支与 HEAD | 提交说明 |
|---|---|---|
| Strata | `main@1e3d086323eedb869069fcc5407eb388c9258bc6` | `P1.1: implement KEP parser, side-tables, and path-A ingestion` |
| AtlasRAG | `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3` | `P1.1: minimal AtlasRAG extensions for Strata path-A ingestion` |

Strata 父提交为 `5db46c9f11a7ef3ab87862dcb56d9f47c5315bcd`，vendor 父提交为 P1.0 锁定的 `911380c5d349db2e4c52c8393f0a0e6a05fadb8e`。

## 完成项

- **冻结语料与切分。** 校验 README 和 kep.yaml 的 Git blob、文档路径边界、编号和唯一观察身份。以 H2 白名单与任意层级黑名单限定入库正文，保留 1-based 闭行号、管道表格与表后 Note。父段和子段满足 AtlasRAG 的规范对象、连续字符偏移及存储往返约束。
- **写入、恢复与读取边界。** 初始化五张侧表及目标域。按内容状态键确定物化路径，专用 PG session advisory lock 贯穿单个 D 的登记、构建或 JSON 更新、发布。发布前锁逻辑 ACL 行，核对 READY/current、精确区间与最新授权；在同一事务开放观察、关闭明确前任并推进 generation。已发布观察重放直接复用，包括已关闭观察。其他未完成意图保持隔离。原地改写 Milvus JSON 后以 Strong 核对行、向量与非目标字段；前任收紧可用 `reconcile_envelope(document_id)` 续做。PG 精确可见性与 Milvus 外包过滤共同限制两路召回。
- **权限。** 新物理行预置 Strata 域与密级，主体为空。逻辑 ACL 更新按固定域和密级执行，同事务更新发布物理行。以 vendor 迁移的触发器推进 epoch 与撤权水位，旧 JWT 须续签。没有发布物理行可触发时，显式推进域 epoch。PG 读取返回授权的物理对与该时刻命中的观察。
- **AtlasRAG 路径 A。** 可选构建/恢复回调与投影提供器挂接候选写入、发布前复查、全库核验和 current 修复。没有 Strata 元数据的记录保持既有序列化，公共 `QueryFilters` 与企业 MCP schema 保持原契约。内部 `StrataScopeFilter` 只召回 TEXT_CHILD，强制传入显式发布对，空集合短路。
- **正常入口。** `PYTHONPATH=src .venv/bin/python -m strata.ingestion.ingest_snapshot --manifest data/snapshots/manifest.json`。从运行环境取得 `STRATA_POSTGRES_DSN`，支持 `STRATA_MILVUS_URI`、`STRATA_EMBEDDING_DEVICE` 和 `STRATA_KEP_SUBSET`。README 给出配置与执行方式。

### 底座源码位置与接口

以下位置相对 AtlasRAG 已提交的 `src/atlasrag/`。迁移路径相对 vendor 根。

| 位置 | 使用的接口与行为 |
|---|---|
| `application/document_build.py:170`、`services/indexing/build.py:90` | `DocumentBuildRunner.build(self, request: BuildRequest) -> BuildResult`，BuildResources 提供可选 chunk_builder 和 strata_metadata_provider，构造时另配置 initial_security。 |
| `application/index_sync.py:180`、`services/sync/recovery.py:186` | `DocumentRecoveryRunner.resume(self, target: RecoveryTarget, source: SourceFile) -> None`，经原 vendor 文档锁装配 `DocumentRecoveryService`。 |
| `services/indexing/ports.py:31`、`services/indexing/verification.py:208`、`services/sync/verification.py:170`、`services/sync/current_repair.py:297` | `StrataMetadataProvider.load(self, document_id: str, revision_id: str, chunk_ids: tuple[str, ...], *, published: bool) -> dict[str, StrataMetadataProjection]`。候选核验、全库核验与修复各自从 PG 重算。 |
| `providers/index/milvus.py:637`、`services/local_evidence/scope.py:172` | `upsert_structured_metadata_in_place(self, expected: Sequence[MilvusRevisionProjection]) -> None`。`build_strata_scope(self, strata_filter: StrataScopeFilter, *, authorized_domains: tuple[str, ...], classification_ceiling: ClassificationLevel) -> ResolvedRetrievalScope`。两项均由 Strata 路径显式调用。 |
| `repositories/postgres/documents.py:169`、`repositories/postgres/domain_security.py:59`、`:97`、`:135` | `update_security_metadata(self, document_id: str, *, domain_id: str, classification_rank: int, acl_principals: Sequence[str], updated_at: datetime) -> StoredDocument`。域初始化用 `ensure_domain(self, domain_id: str, *, initial_epoch: int = 1) -> DomainSecurityState`，撤权及复核保留原 epoch 仓库行为。 |
| `migrations/versions/20261207_0003_stage13_document_epoch.py:36`、`:58`、`:71` | 触发器比较新旧主体数组，在实际授权缩减时对原域推进 min_token_iat。 |

## G1 · Strata 离线单测

从 `/home/melon/projects/Strata` 执行：

```bash
/home/melon/projects/Strata/.venv/bin/python -m pytest
PYTHONPATH=src /home/melon/projects/Strata/.venv/bin/python -m strata.ingestion.ingest_snapshot --help
```

pytest 退出 0，Python 3.11.16 / pytest 9.0.3，`collected 21 items / 7 deselected / 14 selected`，`14 passed, 7 deselected in 2.44s`。其中 13 项为解析/契约测试，1 项为原冒烟。failed/skipped/error 均为 0。CLI 帮助退出 0，显示必填选项 `--manifest`。

| 检查 | 冻结样本验证 |
|---|---|
| G1.1–G1.3 | 3329 JobSpec API 为 1354–1535，退出码条款 1388–1393 落入独立且回指该父段的 child。3939 Defaulting and validation 为 400–408。9901 Preemption Retry Matrix 为 15–25，表格 child 与表后 Note 共用同一父段。 |
| G1.4–G1.5 | 三篇均剔除四种黑名单并校验行区间无交集。检查白名单范围、Alternatives 角色、合法 Downgrade、真实 H5 和夹具中的 H6。三篇通过 `validate_parsed_document`、`validate_chunk_set` 与 chunks 存储往返。 |
| G1.6 | 验证 README 篡改、单独 YAML 篡改、换用另一篇已重新核验 blob 的 YAML、冻结重复观察字段冲突均被拒绝。此外覆盖符号链接越界、关系 ID 归一化与子集选择。 |

首轮 G1 的两个夹具断言对表格分隔行的空格和 3329 准入 H6 的位置假设有误。最终按原文核对分隔行，并在专用夹具中验证 H6，三份冻结原文保持原样。

## G2 · AtlasRAG 完整默认基线

工作目录为 `/home/melon/projects/Strata/vendor/AtlasRAG`。沿用 P1.0 的隔离方式，独立网络命名空间仅启用 lo，vendor bind mount 为只读，pytest 回到普通用户 UID/GID 1000。默认测试内的 CLI/HTTP 服务器使用这一隔离回环口。

```bash
cd /home/melon/projects/Strata/vendor/AtlasRAG
unshare --user --map-root-user --net --mount sh -ec 'mount --bind . . && mount -o remount,bind,ro . && ip link set lo up && ip -brief link && ip route && exec unshare --user --map-user=1000 --map-group=1000 env HF_HUB_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 PYTEST_ADDOPTS="-o cache_dir=/tmp/strata-p11-vendor-cache" /home/melon/projects/Strata/.venv/bin/python -m pytest "$@"' sh > /tmp/strata-p11-vendor-final.log 2>&1
```

退出 0。收集 4194 项，选中 4065 项，129 deselected。输出 `4062 passed, 4 skipped, 129 deselected in 341.56s (0:05:41)`，failed 0，error 0。较 P1.0 增加 10 项全通过用例，来源为 `tests/stage13/test_strata_path_a.py`。四项跳过与 P1.0 相同，三项缺 Playwright（其中一项发生在收集时），一项缺 deepeval。完整日志 `/tmp/strata-p11-vendor-final.log`。

首轮全量为 4058 passed、4 failed、4 skipped、129 deselected。失败来自两个内部字段清单断言、空可选字段改变旧 scope 的字典序列化，以及新增用例误用 PUBLIC 密级名。精确更新允许字段清单，省略空的新增可选字段，将测试改用实际枚举 PUBLIC_INTERNAL。随后在同一隔离入口定向运行 `-q tests/stage13/test_strata_path_a.py tests/contract/test_config_and_fingerprints.py tests/contract/test_requests_and_retrieval.py`，341 passed，退出 0，再执行上述完整默认集。

## G3 · 真实服务集成测试

```bash
cd /home/melon/projects/Strata
/home/melon/projects/Strata/.venv/bin/python -m pytest -m integration tests/test_ingest_integration.py -rs
```

本地尝试退出 0，收集 7 项，0 passed、7 skipped、0 deselected、0 failed、0 error，耗时 0.99 秒。测试预检对 `127.0.0.1:15432`、`127.0.0.1:29530`、`127.0.0.1:16379` 均收到 `PermissionError: [Errno 1] Operation not permitted`。业务体尚未执行，本地退出码只代表 pytest 正常处理跳过。集成尝试始终在原沙箱中。

| 用例 | 预期覆盖 |
|---|---|
| G3.1 · `tests/test_ingest_integration.py:464` | 空库启动、域初始化、普通 text/TABLE 与三份 KEP 共存、独立核验发现 JSON 缺键、current 修复。 |
| G3.2 · 同文件第 531 行 | 三观察重放、generation 与行数稳定、零嵌入、零索引写调用。 |
| G3.3 · 第 556 行 | 同 blob 的状态演进、前任关闭与收紧、已关闭重放、歧义拒绝、直接验证两个复合外键与快照唯一约束。 |
| G3.4 · 第 678 行 | 两侧并发扩区、精确端点/空档、观察级出处、所有非目标字段与向量不变、零重嵌入。 |
| G3.5 · 第 774 行 | PARSED、vendor current 已提交、JSON 部分更新与非 READY 四种中断分支。 |
| G3.6 · 第 866 行 | 默认拒绝、甲乙授权、固定域/密级、真实触发器水位与撤权前后两种发布次序。 |
| G3.7 · 第 977 行 | 真实 dense/BM25 共用前置谓词、独立外包边界/PG 空档、role、逻辑 ID、状态、普通行及无权对排除。 |

## G4 · 规范检查与提交

```bash
cd /home/melon/projects/Strata
/home/melon/projects/Strata/.venv/bin/python -m ruff check src/strata tests
/home/melon/projects/Strata/.venv/bin/python -m mypy src/strata
git diff HEAD --check
git log -1 --format='%H %P %s'
git status --short --branch --untracked-files=all

cd /home/melon/projects/Strata/vendor/AtlasRAG
git diff --name-only HEAD^ HEAD | xargs /home/melon/projects/Strata/.venv/bin/python -m ruff check
git diff --name-only HEAD^ HEAD -- src | xargs /home/melon/projects/Strata/.venv/bin/python -m mypy
git diff HEAD --check
git log -1 --format='%H %P %s'
git status --short --branch --untracked-files=all
```

两仓 Ruff 均输出 `All checks passed!`。Strata mypy 输出 `Success: no issues found in 9 source files`，vendor mypy 输出 `Success: no issues found in 18 source files`。vendor 实际在提交前用本轮 diff 与新增文件清单运行同一组检查，提交后上述命令可从 HEAD 复跑。两个暂存清单与提交树核对一致，`git diff --check` 均通过。Strata 提交后为 `main...origin/main [ahead 1]`，交接报告写入后单独留在工作区。vendor 工作区干净。未执行 git push。

### 改动文件

**Strata 20 个。** `.gitignore`、`README.md`、`pyproject.toml`、`data/snapshots/manifest.json`、`src/strata/models.py`、`src/strata/ingestion/{kep_parser,schema,ingest_snapshot}.py`、`src/strata/adapters/atlasrag_adapter.py`、`tests/{test_kep_parser,test_ingest_integration}.py`。另纳入 `.orchestrator/phases/P1.1-ingestion-snapshot/` 下已有的 `design-v1.md`、`design-v2.md`、`design-v3.md`、`design-final.md`、`advisor-r1.md`、`advisor-r2.md`、`prompt-advisor-r1.md`、`prompt-advisor-r2.md`、`prompt-worker-impl-r1.md`。确认 raw、materialized、基础设施运行目录与编排状态均被忽略。

**AtlasRAG 21 个。** 在 `src/atlasrag/` 内修改 `application/document_build.py`、`config/{models,fingerprint}.py`、`domain/{requests,indexing/models}.py`、`providers/index/milvus.py`、`services/indexing/{build,candidate,canonical,ports,records,verification}.py`、`services/ingestion/persistence.py`、`services/local_evidence/{scope,retrieval}.py`、`services/sync/{recovery,current_repair,verification}.py`。测试改动为 `tests/contract/{test_config_and_fingerprints,test_requests_and_retrieval}.py` 和 `tests/stage13/test_strata_path_a.py`。

## 假设与遗留

- 侧表另保存冻结的 `doc_commit_ts`，用于比较可信快照先后。已关闭观察保留原始 declared_valid_to_ts。若同一内容键已有旧构建规则关联，要求显式重建，避免重用不兼容的段 ID。
- 固定域与密级从权威 ACL 建行开始生效。已完成快照重放保持零写入。若进程在 PG 关闭前任后、Milvus 收紧前中断，PG 精确区间仍裁决可见性，可用 `AtlasRagAdapter.reconcile_envelope` 在原 child 行上续做收紧。
- CLI 从仓库 src 布局运行，默认 CPU。三类生产服务、SQL 约束、真实 JSON 表达式、真实触发器及固定模型的跨库实测均等待 G3。未变更依赖版本或 Alembic 链。

## 需要 Orchestrator 协助

在已准备的本地容器栈上复跑 G3。三个变量省略时，测试采用任务书中的回环地址；也可显式供应已有服务坐标。执行账号需要创建测试 schema 和 collection。测试会用唯一名称隔离并清理自己的数据，Redis 只做 ping。已有 Qwen 模型缓存供离线初始化。

```bash
cd /home/melon/projects/Strata
HF_HUB_OFFLINE=1 \
STRATA_TEST_POSTGRES_DSN='postgresql://strata:strata_local_dev@127.0.0.1:15432/strata' \
STRATA_TEST_MILVUS_URI='http://127.0.0.1:29530' \
STRATA_TEST_REDIS_URL='redis://127.0.0.1:16379/0' \
/home/melon/projects/Strata/.venv/bin/python -m pytest -m integration tests/test_ingest_integration.py -rs
```

G3 通过应观察到 7 passed、0 skipped、0 failed、0 error。当前状态保留为待代跑。
