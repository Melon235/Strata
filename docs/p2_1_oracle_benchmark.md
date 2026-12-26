# Strata P2.1 隐藏契约判题

在 Strata 仓库根目录使用 `.venv/bin/python -m eval.oracle`。运行需要本机 Linux Docker daemon、已导入的固定 Go 镜像，以及仓库外权限为 `0700` 的第 2 版受控题库。命令串行使用题库，确保同一时刻只运行一组测试。

## 验题与提交补丁

```bash
export HF_HUB_OFFLINE=1
export STRATA_ORACLE_BANK=/absolute/path/to/private-bank
.venv/bin/python -m eval.oracle --bank "$STRATA_ORACLE_BANK" verify
.venv/bin/python -m eval.oracle --bank "$STRATA_ORACLE_BANK" calibrate
.venv/bin/python -m eval.oracle --bank "$STRATA_ORACLE_BANK" calibrate --case Q01 --variant reference --cold
.venv/bin/python -m eval.oracle --bank "$STRATA_ORACLE_BANK" isolation Q01
.venv/bin/python -m eval.oracle --bank "$STRATA_ORACLE_BANK" audit RECEIPT --sha256 RECEIPT_SHA256
```

`verify` 核验题目清单及其源文、出处、题面、起始快照、参考补丁、典型错误补丁和隐藏测试层的 SHA-256。`calibrate` 依次跑起始版、典型错误补丁、两次参考补丁，并为 C 类额外运行上游对照。`--cold` 为本次运行创建新的测试缓存。首轮填充缓存，同一工具链的下一轮复用该缓存。将运行结束时输出的回执号和 SHA-256 留给复核方。

| 操作 | 输入与产物 |
|---|---|
| 准备端构建 | 在冻结的 detached Git worktree 上打包源码。溯源记录、完整契约父段及隐藏测试层保存在题库。 |
| `export CASE OUTPUT` | 受控操作员导出新目录。解题素材只有 `task.md` 和 `source/`。`source/` 的 Git 历史只有一个独立根提交。 |
| `judge CASE PATCH` | 从密封快照回放提交者的 `git diff`。允许的路径限定到指定现有 Go 实现文件。补丁入口仅接受不超过 1 MiB 的普通文件，空文件用于测原始起始版。 |
| `isolation CASE` | 在解题角色的 Go 容器中确认工具链、回环网络、只读源码与判题缓存隔离。 |
| `audit RECEIPT --sha256 RECEIPT_SHA256` | 校验回执摘要、封存清单、补丁和原始日志。按题号、变体和重复序号核对覆盖，从实际 Go 退出码和原始事件重算判定。 |

在受控操作员的 shell 中导出，并在解题结束后收回补丁文件。`OUTPUT` 是题库与 Strata 仓库外尚不存在的目录。

```bash
.venv/bin/python -m eval.oracle --bank "$STRATA_ORACLE_BANK" export Q01 /tmp/strata-solver-example
# 在隔离的解题环境生成提交文件。
git -C /tmp/strata-solver-example/source diff HEAD > /tmp/strata-submission.patch
.venv/bin/python -m eval.oracle --bank "$STRATA_ORACLE_BANK" judge Q01 /tmp/strata-submission.patch
```

## 判题与隔离边界

- 判题工作目录由快照独立解包。每次回放先运行冻结目标包的全部公开测试，通过后才覆盖隐藏测试层并运行隐藏选择器。提交仅能修改源文件内容，已有 Go 编译和生成指令保持原样。容器挂载只读源码和该角色的 Go 缓存，使用 `--network=none`、固定镜像 ID、`GOMAXPROCS=2`、`-p=2`、`-count=1` 和 `-mod=vendor`。手工校准为判题提供持久缓存，候选补丁的公开与隐藏测试各使用一份临时缓存副本。
- 每组校验冻结测试清单、按顺序出现的单次启动与终态，以及最后的包终态。零执行、缺失、跳过或多出的用例都会阻止判题通过。负对照需要全部预期用例结束，并且至少一个预期叶子用例明确失败。执行计数包含 Go 的父测试和子测试，叶子失败单独统计。回执区分 `patch_rejected`、`compile_error`、`public_failure`、`contract_failure`、`infrastructure_error` 和 `passed`。
- CLI 输出匿名题号、运行回执和计数。判题版本、封存清单、实际补丁、容器命令、原始退出码、输出摘要和测试事件都保存在私有题库的 `results/<receipt>/`。复算读取运行时保存的清单副本，并从私有库核验该清单引用的资产。解题角色仅挂该次导出的材料与独立工具链缓存，后续模型会话应使用空白会话配置、关闭内置搜索并隔离凭据和记忆。
- P2.1 校准用真实 Go 测试验证参考补丁与典型错误补丁。模型会话、模型 API 网关以及正式实验的网络接线属于后续阶段。实现补丁会和测试编译进同一 Go 测试进程，测试结果用于评估功能与契约行为。
