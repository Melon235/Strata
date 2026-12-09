# 总结论：需修复高或中风险后复审

六个采纳项中，M-02 至 M-06 已达到各自的修复要求。H-01 已解决两个写者正常完成时的竞争，但首个写者在 vendor 发布后中断时，等锁的写者仍可使前一份观察无法恢复。另发现一项中风险：M-05 改变了解析结果，同一输入在新旧实现中仍取得相同修订 ID。三份既有冻结样本的解析结果逐份相同。

## 高风险必须修正

### H-01　未闭合：发布中断后，相交快照仍可留下无法重放的物理版本

- **位置**　`src/strata/adapters/atlasrag_adapter.py:427–436`、`:209–229`、`:995–1005`。
- **触发条件**　同一 KEP 的 A、B 对应不同物理文档，有效区间分别为 `[10,25)`、`[20,30)`。A 已写入 vendor current 和向量，在 Strata 发布事务前中断并正常释放逻辑锁。B 随后取得锁。`_existing` 按 B 的快照号查找，`_predecessor` 只查已发布观察，两者都不会拦截 A 留下的未发布意图。B 可以完成发布。
- **影响**　随后重放 A 时，B 已发布且为相交的有限区间，A 在登记阶段即被拒。A 的 current 和向量仍在，其已发布观察集合为空。全库核验枚举到 A 后无法构造投影，持续返回 `UNSAFE_TO_SERVE`。这是单机先后执行两次导入即可形成的状态。投影和核验依据见 `src/strata/adapters/atlasrag_adapter.py:291–313`、`vendor/AtlasRAG/src/atlasrag/services/sync/verification.py:101–112`、`:179–187`。
- **已验证的修复与覆盖缺口**　导入、收紧和修复现在共用逻辑 KEP 锁；关闭前任直接在原锁内收紧，正常退出与异常退出都关闭持锁连接（适配器 `:375–401`、`:974`、`:1014–1017`、`:1061–1072`）。真机屏障用例确认第二写者确实等待，首个写者成功后，败方无观察、物理文档和向量，generation 只加一次（`tests/test_ingest_integration.py:685–770`）。中断用例则先重放原快照（同文件 `:957–973`）。本轮在内存中调用实际 `_predecessor` 核对了两次判定：A 待发布时 B 无前任，B 发布后 A 重放报冲突。这一组合时序尚无真机记录。
- **修正建议**　在现有逻辑锁内、构建 B 之前，检查同一 KEP 中与 B 相交、已形成 vendor current 且尚无已发布观察的其他物理版本。发现时指明须先恢复的快照，保留 A 自身的重放通道。把现有发布中断点与跨 D 竞争用例组合，断言 B 在构建前被拒、A 可恢复、generation 只递增一次且全库核验恢复安全。

## 中风险建议修正

### M-07　新增：解析规则变化后仍复用旧的 Part I 指纹

- **位置**　`src/strata/ingestion/kep_parser.py:42`、`:125–126`；`src/strata/ingestion/ingest_snapshot.py:149`；`src/strata/adapters/atlasrag_adapter.py:403–412`、`:977–984`。定稿的行为版本绑定要求见本阶段 `design-final.md:51`。
- **触发条件**　同一份含 U+2028 的 README 分别由 `2c21705` 和 `61d9489` 处理。用相同的原始字节和运行配置实测，父段结束行从 4 变为 3，正文也发生变化，但两版的 `PARSER_VERSION` 均为 `strata-kep-parser-v1`，Part I 指纹和物理修订 R 均相等。
- **影响**　两个数据库可以对相同的 `(D,R)` 提供不同正文和行锚。若数据已由旧版发布，精确重放会直接返回旧观察；核验从持久化元素重算投影，也无法据该指纹识别旧解析规则。此次三份冻结 README 均未触发差异。
- **修正建议**　提升 Strata 的 parser 行为版本，并加跨版本断言，验证相同字节在规则变化后派生不同的 R。对确实含受影响字符、且已用旧规则导入的语料，沿用定稿的显式重建流程。

## 低风险后续注意

无新增。L-01、L-02 沿用首轮备忘，M-01 沿用忽略决定。

## 其余五个采纳项的复核

| 编号 | 结论 | 源码与测试证据 |
|---|---|---|
| M-02 | 已闭合 | `src/strata/adapters/atlasrag_adapter.py:1026–1059` 先保留 vendor 全库核验结果，再用 `LEFT JOIN` 和 `IS DISTINCT FROM` 比对所有已发布物理对。缺文档、current 为空或修订不同均增补不安全原因，未发布意图不参与这项比对。`tests/test_ingest_integration.py:536–557` 保留发布侧表、删除物理文档和向量，核验由安全转为指定原因的不安全；r3 第 11 行通过。另以实际查询核对了 current 为空和修订不同两种情况。 |
| M-03 | 已闭合 | `src/strata/models.py:171–177`、`:304–335` 和 `src/strata/ingestion/kep_parser.py:195–206` 保留双文件原始字节。`src/strata/ingestion/ingest_snapshot.py:76–94` 先校验整批条目和两个 Git blob，再比较重算的 YAML 元数据、父子段及排除区间。`tests/test_kep_parser.py:278–314` 四个负例均在合法首项之后放入异常项，断言适配器零调用；本轮离线复跑通过。 |
| M-04 | 已闭合 | `src/strata/adapters/atlasrag_adapter.py:175–182`、`:481–493` 对已有物理文档独立检查已发布观察，无已发布观察且物理主体非空即拒绝。`tests/test_ingest_integration.py:894–926` 从真实 PARSED 状态准备非空 JSONB 主体，确认 current 为空、构建未被调用、观察仍未发布且 generation 与物理行保持原值。r4 第 10 行通过。 |
| M-05 | 已闭合 | `src/strata/ingestion/kep_parser.py:122–126` 仅将 CRLF、CR、LF 作为行界，保留行内 U+2028。`tests/test_kep_parser.py:213–247` 使用原始 LF 字节独立核对父段 3–7 行、两段 child 的闭行号、字符偏移和正文。本轮另核对三种换行与零、一、两个末尾换行的九种组合，全部符合预期。跨版本修订身份见 M-07。 |
| M-06 | 已闭合 | `tests/test_ingest_integration.py:1152–1190` 按 PG 的物理对、路径及行号定位表格和 Alternatives 目标 child，两路正例各自断言 `OK`、目标 ID 命中、每条命中的角色正确。`:1207–1252` 对负例分别断言 `EMPTY` 和空候选，空范围若调用嵌入或任一检索后端会使测试失败。r3 第 19 行通过。 |

## 验证记录与交付

| 验证 | 结果 |
|---|---|
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider` | 本轮独立复跑，21 passed，10 deselected，2.57 秒。另以 `--collect-only -m integration tests/test_ingest_integration.py` 确认收集 10 项。 |
| `.venv/bin/python -m ruff check --no-cache src/strata tests`、`.venv/bin/python -m mypy --cache-dir=/dev/null src/strata` | Ruff 通过；mypy 检查 9 个源文件通过。 |
| `git diff 2c21705..61d9489 -- src/strata tests` 及同一范围的 `--check` | 已审阅全部 4 个源码文件、2 个测试文件的差异；格式检查退出 0。主仓为 `main@61d9489f25d8e2a7a95ad0010a0eab5fc020f9bc`。 |
| `git rev-parse ffa0147:src 61d9489:src`、`git diff ffa0147..61d9489 -- tests` | 两提交的源码树同为 `e738d48cca4017614d534eb1084800f6316a9823`。测试差异仅为导入 `Jsonb` 并用于 M-04 的准备参数。 |
| 真机日志 | `g3-integration-r3.log:10–19`、`:90–96` 记录 9 passed、1 failed，失败发生在 M-04 准备 JSONB 数据时。`g3-integration-r4-m04.log:8–12` 记录修正后 1 passed、9 deselected。两次日志合计为 10 个不同用例各有通过记录。 |
| `git -C vendor/AtlasRAG status --porcelain=v1 --untracked-files=all`、分支及 HEAD 检查 | 工作区干净，锁定在 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。 |
| `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src .venv/bin/python -` 离线对照 | 在内存中加载两个提交的解析函数，比较三份冻结文档及 U+2028 样例的解析结果、指纹和 R。另以 SQLite 内存表调用实际重叠判定函数及已发布物理对查询，核对上述数据状态；锁行为的实测证据来自真机 r3。 |

**范围与遗留**　本轮按 `triage-r1.md:9–16` 的本机批量入库边界审查。唯一写入文件为 `.orchestrator/phases/P1.1-ingestion-snapshot/review-r2.md`。请 Orchestrator 在修订后安排 H-01 组合时序的真机回归；M-07 可用离线指纹与重放测试复核。
