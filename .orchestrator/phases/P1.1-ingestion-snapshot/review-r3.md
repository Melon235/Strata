# 总结论：通过

**H-01 已闭合。** A 的 vendor current 已提交、Strata 观察尚未发布时，同一 KEP 下区间相交且物理文档不同的 B 会在构建前被拒，错误信息指出应先恢复的 A 快照。A 重放后可检索，generation 只递增一次，最终全库核验为 `SAFE_TO_SERVE`。本次两文件差异未发现新增高、中风险。

## 代码与真机断言

| 复核点 | 依据 |
|---|---|
| B 在构建前被拒 | `src/strata/adapters/atlasrag_adapter.py:435–465` 在逻辑 KEP 锁内检查未发布观察，要求对方物理文档已有 current、尚无已发布观察，并用严格不等式判断半开区间相交。检查先于版本登记与 vendor 构建（同文件第 467、1004、1025–1035 行）。`tests/test_ingest_integration.py:903–933` 确认中断时 A 的 current 和向量确已写入；随后禁止调用构建，断言 B 被拒、错误指向 A，且 B 无观察、vendor 文档或向量，generation 保持原值。 |
| A 可重放，恢复后仍拒绝 B | 检查排除了本次观察和同一物理文档（适配器第 441–444 行）。重放 A 时复用已提交的 R，刷新投影并发布（第 1025–1035 行）。`tests/test_ingest_integration.py:935–949` 断言恢复的是原观察、generation 只加一、dense 和 BM25 均命中 A 的物理对；再次导入 B 触发现有已发布区间冲突，最终 `verify()` 返回安全。 |
| 锁与时间边界 | 新增查询沿用已有锁及短事务。抛错时由既有上下文关闭持锁会话（适配器第 375–389、423–425 行）。独立提取本次实际 SQL，在 SQLite 内存表检查相交、A 自身重放、左右端点恰好相接、不同 KEP、空 current 六种情况，6/6 符合预期。 |

## 验证与交付

- Orchestrator 真机日志 `g3-integration-r5-h01.log:8–14` 记录跨 D 并发、新增中断组合、G3.5 恢复三项全部通过，耗时 122.54 秒，另有 8 项未选中。
- 本轮独立运行 `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider`，结果为 **21 passed，11 deselected**。`.venv/bin/python -m ruff check --no-cache src/strata tests` 与 `git diff --check 61d9489..86a4678 -- src/strata tests` 均通过。
- 已核对 `86a467844a6425a2f447efdcacebfc3c26f4ec9c` 的直接父提交为 `61d9489f25d8e2a7a95ad0010a0eab5fc020f9bc`。源码与测试差异仅涉及上表两文件；vendor 工作区干净，仍锁定 `strata/m1@ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。

本轮按既定的本机批量入库与恢复边界复审。唯一写入文件为本报告 `review-r3.md`。本轮遗留问题及需要 Orchestrator 协助的事项均为无。
