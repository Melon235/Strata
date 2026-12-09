# Strata 多线程 Codex 编排工作流规范

## 1. 角色与分工

| 角色 | 载体 / Thread ID | 职责边界 |
| :--- | :--- | :--- |
| **Orchestrator (策划/验收)** | Antigravity (当前对话) | 拆分子阶段、编写设计文档与任务 Prompt、评估 Advisor 建议、甄别 Reviewer 风险（过滤过度设计）、触发下一步任务、向用户汇报阶段成果。**绝不直接编写业务代码。** |
| **Advisor (项目建议)** | `01a25502-eeb9-7bd2-ba20-2cd616404c62` | 评审每个子阶段的设计文档，指出架构盲区、边界条件、更优方案与潜在风险；产出结构化建议报告。 |
| **Worker (项目实现)** | `01a254fe-895d-7163-811e-61c0c6e83536` | 严格按定稿设计文档实现代码、编写与执行测试、修复经 Orchestrator 确认的高/中风险问题；产出实现与验证报告。 |
| **Reviewer (项目审查)** | `01a25500-c92d-7261-a495-8b14bacefcf5` | 对照设计文档与代码改动进行独立审查，按 **高风险必须修正 / 中风险建议修正 / 低风险后续注意** 分类汇报（含位置、触发条件、影响、建议）。 |

---

## 2. 目录与产物约定

每个子阶段 `P<N>-<slug>` 在 `.orchestrator/phases/P<N>-<slug>/` 下维护完整可追溯记录：

- `design-v1.md` ... `design-v3.md`：设计草案与迭代稿
- `advisor-r1.md` ... `advisor-r3.md`：Advisor 建议报告
- `design-final.md`：定稿设计文档（Worker 实现的唯一权威依据）
- `worker-impl-r1.md` / `worker-fix-r<k>.md`：Worker 实现与修复报告
- `review-r<k>.md`：Reviewer 审查报告
- `triage-r<k>.md`：Orchestrator 对审查意见的采纳/忽略判定（含反过度设计理由）
- `phase-summary.md`：阶段验收总结与下一阶段草案（提交给用户审批）

所有捕获的日志与报告快照统一归档在 `.orchestrator/inbox/` 与 `.orchestrator/events.jsonl`。

---

## 3. 单阶段自动闭环状态机

```mermaid
flowchart TD
    A["1. Orchestrator 起草 design-v1.md"] --> B["2. dispatch -> Advisor (Round r)"]
    B --> C["后台 wait 监听 task_complete 并抓取 advisor-r{r}.md"]
    C --> D{"是否仍有实质性设计改进 且 r < 3?"}
    D -- "是 (r = r + 1)" --> E["Orchestrator 吸收合理建议, 更新 design-v{r}.md"] --> B
    D -- "否 (收敛或达到 3 轮)" --> F["3. 冻结 design-final.md"]
    F --> G["4. dispatch -> Worker 实现"]
    G --> H["后台 wait 监听 task_complete 并抓取 worker-impl.md"]
    H --> I["5. dispatch -> Reviewer 审查"]
    I --> J["后台 wait 监听 task_complete 并抓取 review-r{k}.md"]
    J --> K["6. Orchestrator 风险甄别 (triage-r{k}.md)<br/>过滤过度设计，仅保留合理的高/中风险"]
    K --> L{"是否存在需修复的高/中风险?"}
    L -- "是" --> M["dispatch -> Worker 定向修复"] --> N["后台 wait 抓取 worker-fix-r{k}.md"] --> I
    L -- "否 (高/中风险清零)" --> O["7. Gate 验收通过 -> Orchestrator push 到 GitHub (origin/main)"]
    O --> P["8. 生成 phase-summary.md 并暂停等待用户审核"]
```

---

## 3.1 阶段结束 GitHub 推送约定

- 远端仓库：`https://github.com/Melon235/Strata.git`（`origin`）。
- 由于 Codex 线程离线运行，Worker 仅负责在本地 `main`（及 `vendor/AtlasRAG` 的 `strata/m1`）完成提交；**每次子阶段结束且通过 Gate 后，由 Orchestrator 负责将 `Strata` 的 `main` 分支 `git push origin main` 推送到 GitHub**，并在 `phase-summary.md` 中附上对应 commit SHA 与推送结果。
- 注意：`.gitignore` 已排除 `.venv/`、`vendor/AtlasRAG/`、`data/snapshots/raw/`、`.env` 及 `.orchestrator/` 运行态文件，推送前核对 `git status` 确保无敏感信息或大体积临时文件被误提交。

---

## 4. 风险甄别（反过度设计）准则

Orchestrator 审查 `review-r<k>.md` 时，对每一条高/中风险做二元判定并写入 `triage-r<k>.md`：

- **必须修复（采纳）**：
  - 违反 `design-final.md` 契约或验收标准
  - 真实正确性 Bug、崩溃、数据损坏、并发竞态、资源泄漏、安全漏洞
  - 阶段内核心路径缺少必要边界校验或自动化测试验证
- **直接忽略（判定为过度设计 / 越界）**：
  - 面向未承诺的未来需求做提前抽象、插件化、泛化配置
  - 超出本阶段范围的重构或性能微优化
  - 纯代码风格偏好被标为中风险
- **低风险项**：记录备忘，不阻塞当前阶段验收。

---

## 5. 后台日志监听与唤醒机制

脚本：`.orchestrator/codex_orchestrator.py`

1. **派发任务**：
   ```bash
   python3 .orchestrator/codex_orchestrator.py dispatch \
     --role <advisor|worker|review> \
     --task-id P1-advisor-r1 \
     --prompt-file .orchestrator/phases/P1-xxx/prompt.md \
     --report-path .orchestrator/phases/P1-xxx/advisor-r1.md
   ```
   内部执行 `codex queue --thread <UUID> --resume -C /home/melon/projects/Strata --message <prompt>`，并在派发前记录当前 JSONL 行号与 `turn_id` 游标。

2. **挂载后台等待任务（推荐，支持 Antigravity 自动唤醒）**：
   ```bash
   python3 .orchestrator/codex_orchestrator.py wait \
     --role <advisor|worker|review> \
     --task-id P1-advisor-r1
   ```
   该命令作为 Antigravity 后台任务运行，监听 `/home/melon/.codex/sessions/**/*<thread_id>*.jsonl`。一旦检测到新的 `event_msg.task_complete`（或 `turn_aborted`），自动提取 `last_agent_message` 与目标 `.md` 报告，写入 `.orchestrator/inbox/` 并退出，从而**自动唤醒 Antigravity** 进行下一步分析与编排。

3. **全局常驻监听模式（可选）**：
   ```bash
   python3 .orchestrator/codex_orchestrator.py watch
   ```
   可作为常驻守护进程持续监听全部 3 个线程，将所有完成事件实时归档到 `.orchestrator/inbox/` 与 `.orchestrator/events.jsonl`。
