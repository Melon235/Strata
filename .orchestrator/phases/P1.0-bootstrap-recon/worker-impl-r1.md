# Strata P1.0 · Worker 实现与验证报告

Strata 本地主仓 `main` 首个提交为 `305836da5c876fa9d05305bb6d9dc90dcf9b2af5`，提交说明为 `P1.0: bootstrap skeleton and AtlasRAG recon`。底座为 `strata/m1@911380c5d349db2e4c52c8393f0a0e6a05fadb8e`。

## 完成项与文件清单

| 交付 | 结果及改动文件（相对 Strata 根） |
|---|---|
| D1 工程骨架 | 新建 pyproject.toml、README.md、src/strata/__init__.py、src/strata/adapters/__init__.py、src/strata/ingestion/__init__.py、src/strata/pipeline/__init__.py、tests/test_smoke.py、data/.gitkeep、deploy/.gitkeep。四个包均为空包。 |
| D2 vendor 基线 | 在 vendor 目录使用项目绝对解释器运行默认测试。G2 记录默认收集策略、完整运行计数、此前的中断与复跑环境。 |
| D3 只读勘察 | 新建 docs/atlasrag-recon.md。正文 1–10 对照了四个检索入口、索引与物理版本、行号、ACL、混合召回、撤权、认证、依赖、差距和五类操作。原声明及源码位置见该文附录。 |
| 纳入首次版本控制的既有文件 | .gitignore、docs/strata_design_v0_3.md、.orchestrator/{PROTOCOL.md,WORKFLOW.md,config.json,codex_orchestrator.py}、.orchestrator/phases/P1.0-bootstrap-recon/{design-v1.md,design-v2.md,design-final.md,advisor-r1.md,prompt-advisor-r1.md,prompt-worker-impl-r1.md}。沿用原内容和文件模式。 |
| Worker 交接 | .orchestrator/phases/P1.0-bootstrap-recon/worker-impl-r1.md（本文件）。在首个提交之后生成以记录其完整 SHA，单独交接。 |

## G1 · 离线构建、元数据与导入通过

从 `/home/melon/projects/Strata` 开始。预装解释器 Python 3.11.16、setuptools 84.0.0。新进程未单独发现 wheel distribution，导入 setuptools 后实际使用其 _vendor/wheel 0.46.3。构建临时树只复制 wheel 所需输入。

```bash
mkdir -p /tmp/strata-wheel-check
cp -r pyproject.toml README.md src /tmp/strata-wheel-check/
cd /tmp/strata-wheel-check
/home/melon/projects/Strata/.venv/bin/python -c 'from setuptools.build_meta import build_wheel; print(build_wheel("."))'
```

exit 0。bdist_wheel/build_py/egg_info 完成，生成 `/tmp/strata-wheel-check/strata-0.1.0-py3-none-any.whl`。ZIP 中有四个包的 __init__.py 和 dist-info 的 METADATA、WHEEL、top_level.txt、RECORD。构建中间件和 wheel 全在 /tmp。

```bash
cd /tmp
/home/melon/projects/Strata/.venv/bin/python -I - <<'PY'
from email.parser import BytesParser
from importlib import import_module
from pathlib import Path
from sys import path
from zipfile import ZipFile
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

wheel, = Path("/tmp/strata-wheel-check").glob("*.whl")
modules = ("strata", "strata.adapters", "strata.ingestion", "strata.pipeline")
with ZipFile(wheel) as z:
    metadata = BytesParser().parsebytes(z.read("strata-0.1.0.dist-info/METADATA"))
    assert metadata["Name"] == "strata"
    assert SpecifierSet(metadata["Requires-Python"]) == SpecifierSet(">=3.11,<3.12")
    deps = metadata.get_all("Requires-Dist")
    assert set(map(Requirement, deps)) == set(map(Requirement, (
        "atlasrag>=1.0.0", "mcp>=1.20", "pyjwt>=2.10", "pyyaml>=6", "pydantic>=2.12.0,<3.0.0")))
    print(metadata["Name"], metadata["Version"], metadata["Requires-Python"], deps)
    assert all(m.replace(".", "/") + "/__init__.py" in z.namelist() for m in modules)
assert "/home/melon/projects/Strata/src" not in path
path.insert(0, str(wheel))
for m in modules:
    origin = Path(import_module(m).__file__)
    assert origin.is_relative_to(wheel)
    print(m, origin)
origin = Path(import_module("atlasrag").__file__).resolve()
assert origin.is_relative_to("/home/melon/projects/Strata/vendor/AtlasRAG/src")
print("atlasrag", origin)
PY
```

exit 0。METADATA 为 `strata 0.1.0`、Python `<3.12,>=3.11`、Requires-Dist 共五项：`atlasrag>=1.0.0`、`mcp>=1.20`、`pyjwt>=2.10`、`pyyaml>=6`、`pydantic<3.0.0,>=2.12.0`。四个 Strata 模块的 __file__ 分别为同一 wheel 内的 strata/__init__.py、strata/adapters/__init__.py、strata/ingestion/__init__.py、strata/pipeline/__init__.py。atlasrag.__file__ 为 `/home/melon/projects/Strata/vendor/AtlasRAG/src/atlasrag/__init__.py`。

```bash
cd /home/melon/projects/Strata
/home/melon/projects/Strata/.venv/bin/python -m pytest
```

exit 0。pytest 9.0.3，rootdir 为 Strata，使用 pyproject.toml，testpaths 为 tests。collected 1 item，tests/test_smoke.py [100%]，1 passed in 0.01s，failed/skipped/deselected/error 均为 0。最终冒烟代码复跑同样通过。

## G2 · AtlasRAG 默认测试

工作目录均为 `/home/melon/projects/Strata/vendor/AtlasRAG`，HEAD 为 `911380c5d349db2e4c52c8393f0a0e6a05fadb8e`。vendor 的 `pyproject.toml:67` 使用 `--strict-config --strict-markers -ra -m "not integration"`。保留原选择规则，未安装依赖。PYTEST_ADDOPTS 仅把 pytest 缓存移到 /tmp，PYTHONDONTWRITEBYTECODE 避免回写字节码，HF_HUB_OFFLINE 保持离线。

**正式基线命令。** 独立命名空间只启用回环设备，便于测试自己的 CLI/HTTP server。原网络与外部服务不在该空间内；对 vendor 的 bind mount 只读，pytest 以原 UID/GID 1000 运行。两条 ip 检查分别只输出 lo 和空路由表。

```bash
cd /home/melon/projects/Strata/vendor/AtlasRAG
unshare --user --map-root-user --net --mount sh -ec 'mount --bind . . && mount -o remount,bind,ro . && ip link set lo up && ip -brief link && ip route && exec unshare --user --map-user=1000 --map-group=1000 env HF_HUB_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 PYTEST_ADDOPTS="-o cache_dir=/tmp/strata-p10-loopback-cache" /home/melon/projects/Strata/.venv/bin/python -m pytest' > /tmp/strata-p10-loopback.log 2>&1
```

**正式基线完整跑完，退出码 0。** 收集 4184 项，默认 marker 排除 129 项，选中 4055 项。pytest 终行输出 `4052 passed, 4 skipped, 129 deselected in 417.14s (0:06:57)`。failed 0，error 0，无首个失败或收集错误。4 次 skip 中 1 次是模块收集跳过，3 次发生在选中用例执行阶段，故 4052+3=4055。完整日志为 `/tmp/strata-p10-loopback.log`。

| skip 位置（相对 vendor 根） | 归因 |
|---|---|
| tests/stage12/test_web_browser_e2e.py:45 | 收集模块时 importorskip，缺 playwright.sync_api。 |
| tests/stage12/test_wpb1_runner.py:1421 | 用例 importorskip，缺 playwright.sync_api。 |
| tests/stage12/test_wpb1_runner.py:1510 | 用例 importorskip，缺 playwright.sync_api。 |
| tests/stage9/test_deepeval_real_metric.py:5 | 用例跳过可选真实指标，缺 deepeval。 |

129 项 deselected 来自 vendor 默认 `not integration`。本次无默认测试代码失败。

**诊断记录。** 正式基线之前两次执行均在运行阶段中断，不能与正式运行加总。

| 运行条件 | 退出码与已观察的 pytest 计数 | 中断位置及归因 |
|---|---|---|
| 原始受限沙箱 | 143；通过进度符号数得 passed 1493，failed 0，skipped 1（收集跳过），deselected 129，error 0；没有完成全部 4055 个选中项 | `tests/providers/test_milvus_provider.py:290` 的假客户端异步测试停住。单例在 5 秒后打印主线程 selectors.select、executor worker 等候。独立 socketpair 创建成功，但 send 报 `PermissionError: [Errno 1] Operation not permitted`，与 asyncio 线程完成后无法唤醒事件循环相符。两次 SIGINT 后仍在 epoll 等待，对该进程发 SIGTERM。 |
| 断网命名空间，未启用 lo | 2（KeyboardInterrupt）；passed 1987，failed 12，skipped 1，deselected 129，error 0，343.17s；基线未完成 | 已越过假 Milvus 测试。CLI 和 launcher 共 12 个失败，首例 `tests/stage11/test_cli.py::test_wpd_f02_control_commands_refuse_unrelated_loopback_destination_without_credentials` 向测试自己的 127.0.0.1 服务连接时报 `httpx.ConnectError: [Errno 101] Network is unreachable`。为恢复回环测试条件中断此轮。完整 12 项 nodeid 和堆栈见 `/tmp/strata-p10-offline-r2.log`。 |

初次命令与复核命令如下。单例超时终止后的 shell 退出码为 137，未更改测试 marker。隔离准备中还尝试过普通用户命名空间 bind mount；mount 因权限不足返回 32，pytest 尚未启动。正式命令只在临时 user/mount namespace 中准备挂载。

```bash
cd /home/melon/projects/Strata/vendor/AtlasRAG
PYTHONDONTWRITEBYTECODE=1 PYTEST_ADDOPTS='-o cache_dir=/tmp/strata-p10-pytest-cache' HF_HUB_OFFLINE=1 /home/melon/projects/Strata/.venv/bin/python -m pytest > /tmp/strata-p10-vendor-pytest.log 2>&1
timeout -s INT -k 8 18 env PYTHONDONTWRITEBYTECODE=1 PYTEST_ADDOPTS='-o cache_dir=/tmp/strata-p10-pytest-diag -o faulthandler_timeout=5' HF_HUB_OFFLINE=1 /home/melon/projects/Strata/.venv/bin/python -m pytest -vv tests/providers/test_milvus_provider.py::test_missing_collection_is_created_with_exact_schema_and_indexes > /tmp/strata-p10-diag.log 2>&1
unshare --user --map-root-user --net --mount sh -ec 'mount --bind . . && mount -o remount,bind,ro . && exec unshare --user --map-user=1000 --map-group=1000 env HF_HUB_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 PYTEST_ADDOPTS="-o cache_dir=/tmp/strata-p10-offline-cache" /home/melon/projects/Strata/.venv/bin/python -m pytest' > /tmp/strata-p10-offline-r2.log 2>&1
```

## G3 · 勘察覆盖与声明核对通过

逐节对照定稿 D3。报告选定企业本地组件的 rerank 返回位置（vendor `mcp/service.py:391`，父段选择和 0.5 判空前），明确只接收有真实分数的子段。同 blob 状态变化按物理文档分开，确保旧切面仍能通过 current 复核。PG 既裁决当前 ACL，也须在 Strata 扩展后裁决快照；甲乙隔离、4A、撤权分别有可检查的预期结果。这些是源码推演，未执行 P1.1/P1.2 业务或 T1–T6。以下是实际执行的结构/证据自检命令：

```bash
/home/melon/projects/Strata/.venv/bin/python - <<'PY'
import ast
import re
from pathlib import Path
doc = Path("docs/atlasrag-recon.md").read_text()
vendor = Path("vendor/AtlasRAG")
src = vendor / "src/atlasrag"
sections = re.findall(r"^## (\d+)\.", doc, re.M)
assert list(map(int, sections)) == list(range(1, 11))
drafts = re.findall(r"\| `async def (\w+)\(", doc)
assert drafts == ["ingest_snapshot", "probe_metadata", "search_children", "fetch_parents", "fetch_related"]
assert all("**" + key + " · T" in doc for key in "ABC")
refs = set(re.findall(r"([\w./-]+\.(?:py|yaml|ini)|deploy/local/\.env\.example):(\d+)", doc))
for rel, line in refs:
    file = src / rel
    if not file.is_file():
        file = vendor / rel
    assert 1 <= int(line) <= len(file.read_text().splitlines()), (rel, line)
entries = re.findall(r"^# ([\w/]+\.py):(\d+)  ([\w.]+)\n", doc, re.M)
for rel, lineno, qualified in entries:
    code = (src / rel).read_text()
    node = ast.parse(code)
    for part in qualified.split("."):
        node = next(n for n in node.body if getattr(n, "name", None) == part)
    assert node.lineno == int(lineno)
    header = doc.split(f"# {rel}:{lineno}  {qualified}\n", 1)[1].split("\n\n", 1)[0]
    if not isinstance(node, ast.ClassDef):
        assert "\n".join(code.splitlines()[node.lineno-1:]).startswith(header)
print(len(sections), "sections;", len(drafts), "drafts; A/B/C;", len(refs), "source locations;", len(entries), "declarations")
PY
```

exit 0。输出 `10 sections; 5 drafts; A/B/C; 167 source locations; 82 declarations`。函数与模型声明摘自固定 SHA 工作树。检查路径和行号可定位、声明属于对应类、函数签名与源文本相符；行为判断依据正文标出的具体调用点。§8 的资源用量明确标为“未测”。

## G4 · 本地首个提交与 vendor 检查通过

```bash
cd /home/melon/projects/Strata
git add -- .gitignore pyproject.toml README.md src/ tests/ data/.gitkeep deploy/.gitkeep docs/strata_design_v0_3.md docs/atlasrag-recon.md .orchestrator/PROTOCOL.md .orchestrator/WORKFLOW.md .orchestrator/config.json .orchestrator/codex_orchestrator.py .orchestrator/phases/P1.0-bootstrap-recon/advisor-r1.md .orchestrator/phases/P1.0-bootstrap-recon/design-v1.md .orchestrator/phases/P1.0-bootstrap-recon/design-v2.md .orchestrator/phases/P1.0-bootstrap-recon/design-final.md .orchestrator/phases/P1.0-bootstrap-recon/prompt-advisor-r1.md .orchestrator/phases/P1.0-bootstrap-recon/prompt-worker-impl-r1.md
git diff --cached --name-only
git branch --show-current
git commit -m "P1.0: bootstrap skeleton and AtlasRAG recon"
git rev-parse HEAD
git rev-list --count HEAD
git log -1 --format='%P|%s'
git ls-tree -r --name-only HEAD
git check-ignore docs/engineering-context-mcp-design.md vendor/AtlasRAG/ .orchestrator/state.json .orchestrator/inbox/ .orchestrator/events.jsonl
git -C vendor/AtlasRAG branch --show-current
git -C vendor/AtlasRAG rev-parse HEAD
git -C vendor/AtlasRAG status --short
git status --short
```

暂存与提交 exit 0。main，root-commit 305836d，22 files changed，2308 insertions。HEAD 完整值见首段，rev-list 为 1，父提交为空。树内文件恰为上表 D1、D3 与既有规范/脚本。check-ignore 列出的五个路径均被忽略。vendor 为 strata/m1，HEAD 为 911380c5d349db2e4c52c8393f0a0e6a05fadb8e，status --short 为空。主仓提交后 status --short 为空，交付报告写入后仅本报告未跟踪。全程未执行 push。

附加检查 `git diff --cached --check` 报上位定稿第 3 行原有两个行末空格（Markdown 硬换行），保留了原件。对本阶段新文件执行 `git diff-tree --root --check HEAD -- README.md pyproject.toml tests src data deploy docs/atlasrag-recon.md`，exit 0。

## 假设

- D1 未指定发行版本，采用 0.1.0。dev 用 dependency-groups，构建仅依赖定稿规定的 setuptools 后端。
- §2 的时间边界与较早草案是说明性推演。冻结 manifest 的完整 schema、观察与三元组的持久化方案、精确符号策略、专用索引 schema 和接口签名均为下阶段草案，未作为本期已实现接口。
- 对报告提交边界，按显式暂存规范生成首个提交，再交付能够准确填写该提交 SHA 的报告；未追加第二个提交。既有废弃稿仅用于检查 ignore 规则，未读取其内容。

## 遗留问题

本阶段四项 Gate 已按定稿自检完成。默认基线保留上述四项可选依赖跳过，未运行 integration 集或做真实部署、GPU 性能和冻结语料验收。后续业务实现以勘察 §9–10 的差距与验收推演为输入。

## 需要 Orchestrator 协助的事项

本轮无阻塞，无需补装依赖或代跑。供独立复核时，从 vendor 根使用 `/home/melon/projects/Strata/.venv/bin/python -m pytest`，需允许测试自身的 Unix socketpair 与隔离回环通信；无需公网或 Docker。
