# Codex Cloud 开发交接

从已审核的 Strata 公开提交开始，确认当前目录是新检出的根。下列步骤在 Linux 和 Python 3.11 设计，先做不依赖服务的检查。不要复制旧机器的 HOME、虚拟环境、模型缓存、会话、实验根或任何凭据。

## 1. 新任务的第一次验收

```bash
export HF_HUB_OFFLINE=1
python3.11 -I -B -S delivery/bootstrap.py probe
python3.11 -I -B -S delivery/recount.py --public-code
python3.11 -I -B -S delivery/bank.py selftest
python3.11 -I -B -S tests/test_public_delivery.py
```

在内部历史检出只运行普通 `recount.py`，不加公开副本专用的 `--public-code`。能力探测只查看可执行文件和设备、套接字是否存在，不读取认证，不连接服务。即使全部存在也不能证明隔离、私有持久化或真实实验获准。请记录运行地点、版本、返回值和缺失项。门禁不通过时保留输出摘要，勿复制敏感日志。

## 2. 按需准备开发依赖

最小评测和完整开发是两个入口，选择一个，在没有 `.venv` 的新检出中运行。需要 Linux x86-64、Git、Python 3.11、uv。已测 uv 0.12.8。版本清单按安装过的 Linux wheel 固定，默认使用已有本机 uv 缓存。可以追加 `--wheels /absolute/verified-wheelhouse` 使用经过审核的本地 wheel 目录。若依赖不存在，先停在缺依赖处。在明确允许依赖下载的准备阶段，才用 `--download` 从 PyPI 获取固定版本的二进制包。清单锁版本，wheel 字节真实性由准备方校验。没有自动下载解释器或访问模型的步骤。

### 评测单元

```bash
python3.11 -I -B -S delivery/bootstrap.py eval
HF_HUB_OFFLINE=1 .venv/bin/python -m eval.oracle --help
HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q tests/test_oracle_benchmark.py tests/test_flash25_design.py
```

[最小清单](../delivery/eval.txt)覆盖判题、事件和分层算法的合成单测。包外评测工具从仓库根以模块形式调用。旧 Flash 入口依赖完整开发环境及独立私有材料。

### 完整代码开发

[开发清单](../delivery/dev.txt)加上 Strata 与 AtlasRAG 两个可编辑项目。只接受 [Melon235/AtlasRAG](https://github.com/Melon235/AtlasRAG) 的 `ddaddf0eed61d936b47e82b62f40b1addef3fbb3`。本地 Git 目录须干净且处于该提交，路径为绝对真实路径。工具向新检出的 `vendor/AtlasRAG` 取指定对象并复核版本。也可直接预备该位置，省略 `--atlasrag`。有明确外网下载许可时才可改用 `--fetch-atlasrag`，地址与提交均固定，不会自动回退到其他源。

```bash
python3.11 -I -B -S delivery/bootstrap.py dev --atlasrag "$ATLASRAG_CHECKOUT"
export HF_HUB_OFFLINE=1
.venv/bin/python -m pytest -q tests/test_smoke.py tests/test_public_delivery.py tests/test_oracle_benchmark.py tests/test_flash25_design.py tests/test_flash25_recovery.py
.venv/bin/python -m ruff check src tests delivery eval/flash25
MYPYPATH=src:vendor/AtlasRAG/src .venv/bin/python -m mypy src eval/flash25 delivery
```

### 恢复 M1 公开回归语料

四个真实文件取自 kubernetes/enhancements 的固定提交。两份 [M1 合成草案夹具](../tests/fixtures/m1-draft/README.md)只用于草案过滤与表格保真，已随公开树提供，独立于 P2 题库。脚本先核对[冻结清单](../data/snapshots/manifest.json)及六个 Git blob 摘要，全部一致后再写入新的未跟踪 raw 子目录。拒绝覆盖。

仅在允许访问 GitHub 的依赖准备阶段运行下面三行。离线时跳过，直接将 ENHANCEMENTS_GIT 指向已独立验证、包含同一完整提交和 blob 的本地只读 Git 镜像，裸仓库也可使用。不要使用缺对象时自动从外网补齐的部分克隆。

```bash
ENHANCEMENTS_GIT="$(mktemp -d)/enhancements.git"
git init --bare "$ENHANCEMENTS_GIT"
git -C "$ENHANCEMENTS_GIT" fetch --no-tags --depth=1 https://github.com/kubernetes/enhancements.git 3dec25b3d2f62f0cafb8bfe7d4b5c275367ae994:refs/heads/frozen
```

接下来完全离线。缺少固定对象时只报告已实际运行的测试范围，不替换上游版本。

```bash
python3.11 -I -B -S delivery/bootstrap.py corpus "$ENHANCEMENTS_GIT"
HF_HUB_OFFLINE=1 .venv/bin/python -m pytest -q
```

## 3. 真实运行的独立门槛

- M1 集成另需独立 PostgreSQL、Milvus、Redis、相符的模型快照、PyTorch、Transformers 和 BGE 所需的 CUDA。默认测试排除 integration。预先检查服务隔离、模型许可、缓存权限和显存，不能通过更换模型跳过。
- 历史判题需要冻结 Go 工具链、按摘要锁定的本地 Docker 镜像、每个角色独立的缓存和断网容器。历史求解还需要固定原生客户端、Bubblewrap、用户服务、网络命名空间、撤销与限额证明。未经专项审批，不运行旧执行器的服务、预检、求解、余额或初始化命令。
- 只有在确认任务、环境成员和持久存储的实际可见范围后，才可在**私人任务**中按[私有建库说明](private-intake.md)新建候选库。共享环境制作阶段只准备公开依赖。清理和重开任务后需独立验证非共享持久性。若无合适存储，停在空白合成自检，不尝试上传本机题库。未验证求解隔离时禁止求解。

## 可直接粘贴到新云端任务

> 你是 Strata 云端准备者。在经审核的公开提交上，先读 README 和 docs/cloud-handoff.md。在无任何供应商凭据时执行第 1 步、可用的第 2 步，报告提交、运行位置、成功计数与缺失环境能力。不要调用模型、访问历史认证、推送、改冻结模块或复制工作站题库。协调、实施与独立复核继续分开。先核实私人持久存储确实位于仓库及所有共享快照之外且求解端不会挂载。条件不足时只报阻塞。若条件具备并已获建库授权，按 docs/private-intake.md 创建全新空库，重开后核摘要，分开报告合成演示与空库。真实候选必须在云端从经批准的正式版本来源和新建私有规则独立准备，先登记方法、证据和选择顺序，再独立盲审和离线校准。报告只给脱敏数量、已完成的校验、证据边界及下一项阻塞。未独立复核通过不得声称题库合格，不启动正式求解或付费。
