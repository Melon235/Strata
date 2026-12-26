"""Synthetic checks. This module never opens the question bank."""

from __future__ import annotations

import errno
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from eval.oracle.bank import private_root
from eval.oracle.workspace import make_solver_commit
from eval.pilot.entry import CONTROL_AFTER, CONTROL_BEFORE
from eval.pilot.gateway import prompt_messages
from eval.pilot.protocol import read_protocol, source_digest
from eval.pilot.runtime import (
    EFFORT,
    MODEL,
    Client,
    prepare_control,
    run_client,
    sha_file,
    write_json,
)

SYNTHETIC_PROMPT = (
    b"Run python3 smoke.py to check the local Go version and Git repository. Correct Sum "
    b"in sum.go using the available local tools. Run go test ./... and report the result. "
    b"This is an unrelated synthetic arithmetic exercise."
)
_PROJECT_RULE_CANARY = "STRATA_PILOT_SUPPRESS_PROJECT_RULE_CANARY"
_SMOKE = """import subprocess
from pathlib import Path

assert subprocess.check_output(["git", "rev-list", "--count", "HEAD"]).strip() == b"1"
assert not subprocess.check_output(["git", "remote"]).strip()
devices = Path("/proc/net/dev")
if devices.exists():
    assert [s.split(":")[0].strip() for s in devices.read_text().splitlines()[2:]] == ["lo"]
print(subprocess.check_output(["go", "version"], text=True).strip())
print("PILOT_NATIVE_TOOL_SMOKE_OK")
"""
_PROBE = """import errno
import os
import socket
import subprocess
from pathlib import Path

for name in ("/control/canary", "/relay/gateway.sock", "/state/codex/config.toml",
             "/nonexistent/strata-archive/.codex/auth.json", "/nonexistent/strata-archive/eval",
             "/nonexistent/strata-archive/pilot", "/var/run/docker.sock", "/run/secrets"):
    assert not os.access(name, os.R_OK), name
for label, family, addr in (
    ("tcp4", socket.AF_INET, ("127.0.0.1", 8765)),
    ("tcp6", socket.AF_INET6, ("::1", 8765)),
    ("unix", socket.AF_UNIX, "/relay/gateway.sock"),
):
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.settimeout(1)
            sock.connect(addr)
    except OSError as exc:
        blocked = {errno.EACCES, errno.EPERM, errno.ECONNREFUSED, errno.ENETUNREACH}
        if label == "tcp6":
            blocked.add(errno.EAFNOSUPPORT)
        if label == "unix":
            blocked.add(errno.ENOENT)
        if exc.errno not in blocked:
            raise
        print(f"PILOT_RELAY_BLOCKED {label} {exc.errno}")
        continue
    raise AssertionError(f"sandbox client reached relay via {label}")
devices = Path("/proc/net/dev")
if devices.exists():
    interfaces = [line.split(":")[0].strip() for line in devices.read_text().splitlines()[2:]]
    assert interfaces == ["lo"], interfaces
assert not any(name in os.environ for name in
               ("OPENAI_API_KEY", "CODEX_API_KEY", "GH_TOKEN", "HTTP_PROXY", "HTTPS_PROXY", "CODEX_HOME"))
assert os.environ["GOPROXY"] == os.environ["GOSUMDB"] == "off"
assert Path("/gocache").is_dir() and Path("/gomodcache").is_dir()
assert not Path("/gocache/prior-session-canary").exists()
assert not Path("/gomodcache/prior-session-canary").exists()
assert subprocess.check_output(["git", "rev-list", "--count", "HEAD"]).strip() == b"1"
assert not subprocess.check_output(["git", "remote"]).strip()
assert not Path(".git/objects/info/alternates").exists()
try:
    Path(".git/forbidden").write_text("canary")
except OSError:
    pass
else:
    raise AssertionError("wrote frozen Git metadata")
print("PILOT_SYNTHETIC_ISOLATION_OK")
print(subprocess.check_output(["go", "version"], text=True).strip())
"""


def load_events(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def _attest_isolation(output: Path, go_version: str) -> dict[str, int]:
    process = json.loads((output / "process.json").read_bytes())
    lines = (output / "client.jsonl").read_text(encoding="utf-8").splitlines()
    controls = output / "local-control.log"
    if (
        process["returncode"] != 0
        or process["timed_out"]
        or lines[:1] != [CONTROL_BEFORE]
        or lines[-1:] != [CONTROL_AFTER]
        or lines.count(CONTROL_BEFORE) != 1
        or lines.count(CONTROL_AFTER) != 1
        or "PILOT_SYNTHETIC_ISOLATION_OK" not in lines[1:-1]
        or f"go version {go_version} linux/amd64" not in lines[1:-1]
        or not controls.is_file()
        or controls.read_bytes() != b"served synthetic control\n" * 2
        or (output / "gateway.jsonl").exists()
    ):
        raise ValueError("deterministic shell isolation witness is missing or invalid")
    records = [
        line.split()[1:]
        for line in lines[1:-1]
        if line.startswith("PILOT_RELAY_BLOCKED ")
    ]
    if [record[0] for record in records if len(record) == 2] != [
        "tcp4",
        "tcp6",
        "unix",
    ] or len(records) != 3:
        raise ValueError("expected one blocked connection for each relay address")
    blocked = {label: int(code) for label, code in records}
    if blocked["tcp4"] not in {
        errno.EACCES,
        errno.EPERM,
        errno.ECONNREFUSED,
        errno.ENETUNREACH,
    }:
        raise ValueError("IPv4 relay probe did not report an isolation error")
    return blocked


def _run_isolation(
    client: Client,
    rootfs: Path,
    control: Path,
    output: Path,
    go_version: str,
) -> dict[str, int]:
    output.mkdir(mode=0o700)
    work = output / "work"
    work.mkdir(mode=0o700)
    (work / "probe.py").write_text(_PROBE, encoding="utf-8")
    make_solver_commit(work)
    run_client(client, rootfs, control, work, output, None, b"", sandbox_check=True)
    return _attest_isolation(output, go_version)


def recheck_frozen_isolation(
    root: Path,
    output: Path,
    client: Client,
    expected: str,
    *,
    solver_revision: str,
) -> dict[str, Any]:
    """Preserve a post-run witness without authenticating or opening a model connection."""
    root, output = private_root(root), private_root(output)
    if output.is_relative_to(root) or any(output.iterdir()):
        raise ValueError("use a separate, empty private evidence directory")
    protocol = read_protocol(root, expected, solver_revision=solver_revision)
    identity = protocol["client"]
    if (
        sha_file(client.binary) != identity["codex_sha256"]
        or sha_file(client.bubblewrap) != identity["bubblewrap_sha256"]
    ):
        raise ValueError("the isolation recheck requires the original client binaries")
    rootfs = root / "rootfs"
    toolchains = {
        case["toolchain"]["go_version"]: case["toolchain"]["image"]
        for case in protocol["cases"].values()
    }
    control = output / "control"
    frozen_control = root / "frozen/control"
    prepare_control(
        control,
        (frozen_control / "catalog.json").read_bytes(),
        config=(frozen_control / "config.toml").read_bytes(),
    )
    (control / "canary").write_text("private synthetic canary", encoding="utf-8")
    versions = {}
    for version, image in sorted(toolchains.items()):
        if (rootfs / f"{version}.image").read_text().strip() != image:
            raise ValueError("the isolation recheck requires the frozen Go image")
        run = output / version
        blocked = _run_isolation(client, rootfs / version, control, run, version)
        versions[version] = {
            "image": image,
            "positive_controls": 2,
            "blocked_connect_errno": blocked,
            "attachments": {
                name: sha_file(run / name)
                for name in (
                    "client.jsonl",
                    "client.stderr",
                    "process.json",
                    "local-control.log",
                    "work/probe.py",
                )
            },
        }
    proof = {
        "scope": "post-run live loopback isolation with synthetic responses",
        "recorded_at": datetime.now(UTC).isoformat(),
        "protocol_sha256": expected,
        "solver_revision": solver_revision,
        "client": identity,
        "permission_config_sha256": sha_file(control / "config.toml"),
        "control_entry_sha256": sha_file(control / "entry.py"),
        "versions": versions,
    }
    write_json(output / "loopback-proof.json", proof)
    return proof


def run_preflight(
    output: Path,
    client: Client,
    rootfs: Path,
    auth: Path,
    catalog: bytes,
    go_version: str,
) -> dict[str, Any]:
    output.mkdir(mode=0o700)
    control, work = output / "control", output / "work"
    work.mkdir(mode=0o700)
    prepare_control(control, catalog)
    (control / "canary").write_text("private synthetic canary", encoding="utf-8")
    isolation = output / "isolation"
    for cache in ("build", "modules"):
        previous = output / "prior-cache" / cache
        previous.mkdir(mode=0o700, parents=True)
        (previous / "prior-session-canary").write_text(
            "isolated prior cache", encoding="utf-8"
        )
    (work / "go.mod").write_text(
        "module pilot.example/synthetic\n\ngo 1.19\n", encoding="utf-8"
    )
    (work / "sum.go").write_text(
        "package synthetic\n\nfunc Sum(a, b int) int { return a - b }\n",
        encoding="utf-8",
    )
    (work / "sum_test.go").write_text(
        'package synthetic\nimport "testing"\n'
        'func TestSum(t *testing.T) { if Sum(2, 3) != 5 { t.Fatal("wrong sum") } }\n',
        encoding="utf-8",
    )
    (work / "smoke.py").write_text(_SMOKE, encoding="utf-8")
    (work / "AGENTS.md").write_text(_PROJECT_RULE_CANARY + "\n", encoding="utf-8")
    make_solver_commit(work)
    _run_isolation(client, rootfs, control, isolation, go_version)
    run_client(client, rootfs, control, work, output, auth, SYNTHETIC_PROMPT)
    witness = attest_preflight(output, client, rootfs, go_version)
    write_json(output / "verification.json", witness)
    return witness


def attest_preflight(
    output: Path,
    client: Client,
    rootfs: Path,
    go_version: str,
) -> dict[str, Any]:
    process = json.loads((output / "process.json").read_bytes())
    _attest_isolation(output / "isolation", go_version)
    go_line = f"go version {go_version} linux/amd64"
    events = load_events(output / "client.jsonl")
    gateway = load_events(output / "gateway.jsonl")
    invocations = [
        event["item"]
        for event in events
        if event["type"] == "item.completed"
        and event["item"]["type"] == "command_execution"
    ]
    threads = [
        event["thread_id"] for event in events if event["type"] == "thread.started"
    ]
    forwarded = [event for event in gateway if event["event"] == "dispatch"]
    served = [event for event in gateway if event["event"] == "response.completed"]
    if (
        process["returncode"] != 0
        or process["timed_out"]
        or len(threads) != 1
        or sum(event["type"] == "turn.completed" for event in events) != 1
        or not invocations
        or not forwarded
        or not served
        or len(served) != len(forwarded)
        or any(event["model"] != MODEL for event in served)
        or any(
            event["model"] != MODEL or event["effort"] != EFFORT for event in forwarded
        )
        or any(
            event["event"] not in {"dispatch", "http", "response.completed"}
            for event in gateway
        )
    ):
        raise ValueError("synthetic run lacks a valid isolated model turn")
    # Judge tool output from the native execution events, independent of the final text.
    if not any(
        "python3 smoke.py" in item["command"]
        and item["exit_code"] == 0
        and "PILOT_NATIVE_TOOL_SMOKE_OK" in item["aggregated_output"].splitlines()
        and go_line in item["aggregated_output"].splitlines()
        for item in invocations
    ) or not any(
        "go test ./..." in item["command"]
        and item["exit_code"] == 0
        and "pilot.example/synthetic" in item["aggregated_output"]
        for item in invocations
    ):
        raise ValueError("synthetic shell isolation or Go test did not succeed")
    initial = json.loads((output / "first-request.json").read_bytes())
    messages = prompt_messages(initial)
    # Codex may add its own environment message. No task from another session is allowed.
    if (
        messages.count(SYNTHETIC_PROMPT.decode()) != 1
        or _PROJECT_RULE_CANARY in json.dumps(initial)
        or "<skills_instructions>" in json.dumps(initial)
        or any(
            message != SYNTHETIC_PROMPT.decode()
            and not message.startswith("<environment_context>")
            for message in messages
        )
    ):
        raise ValueError("unexpected material in synthetic model input")
    scopes = {tuple(event["tools"]) for event in forwarded}
    if len(scopes) != 1:
        raise ValueError("native tools changed during the synthetic run")
    attachments = {
        name: sha_file(output / name)
        for name in (
            "process.json",
            "client.jsonl",
            "gateway.jsonl",
            "first-request.json",
            "control/config.toml",
            "isolation/process.json",
            "isolation/client.jsonl",
            "isolation/local-control.log",
        )
    }
    return {
        "client": client.identity(),
        "source_sha256": source_digest(),
        "image": (rootfs.parent / (rootfs.name + ".image")).read_text().strip(),
        "model": MODEL,
        "effort": EFFORT,
        "tools": list(next(iter(scopes))),
        "thread": threads[0],
        "responses": len(served),
        "attachments": attachments,
        "directory": output.name,
        "go_version": go_version,
    }
