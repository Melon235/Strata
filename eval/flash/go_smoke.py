"""Verify the final synthetic Go fixture in a fresh sandbox with its original test."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

from eval.flash.runner import _stop_scope, require_inactive_scope
from eval.pilot.protocol import checksum
from eval.pilot.runtime import (
    CPU_QUOTA,
    MEMORY_MB,
    TASK_LIMIT,
    Client,
    sha_file,
    write_json,
)

_PACKAGE = "pilot.example/synthetic"
_TEST = "TestSum"
_FILES = ("go.mod", "sum_test.go", "sum.go")
_RESULT_FILES = ("launch.json", "process.json", "go-result.json", "launcher.stderr")
_EXECUTABLE = "/opt/go/bin/go"
_VERSION = (_EXECUTABLE, "version")
_TEST_COMMAND = (_EXECUTABLE, "test", "-count=1", "-json", "-buildvcs=false", "./...")
_TIMEOUT = 120

# The sandbox runs only these commands. The trial shell's command line and
# output never participate in this execution.
_DRIVER = f"""import json
import subprocess

def capture(command):
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as proc:
        data = proc.stdout.read(65537)
        if len(data) > 65536:
            proc.kill()
            proc.wait()
            raise ValueError("synthetic Go output exceeded its capture bound")
        return {{"returncode": proc.wait(), "stdout": data.decode("utf-8", errors="replace")}}

version = capture({_VERSION!r})
if version["returncode"] != 0:
    print(json.dumps({{"version": version}}))
    raise SystemExit(1)
tests = capture({_TEST_COMMAND!r})
print(json.dumps({{"version": version, "tests": tests}}))
raise SystemExit(tests["returncode"])
"""


def read_sources(
    directory: Path,
    names: tuple[str, ...],
    *,
    allowed_directories: tuple[str, ...] | None = None,
) -> dict[str, bytes]:
    """Read bounded sources and optionally require the complete directory listing."""
    files = {}
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if allowed_directories is not None:
            entries = set(os.listdir(parent))
            for name in entries.intersection(allowed_directories):
                if not stat.S_ISDIR(
                    os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
                ):
                    raise ValueError(
                        "synthetic Go fixture metadata must be a real directory"
                    )
                entries.remove(name)
            if entries != set(names):
                raise ValueError(
                    "synthetic Go fixture directory differs from its fixed entry list"
                )
        for name in names:
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
            )
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_size > 65536
                    or (allowed_directories is not None and info.st_nlink != 1)
                ):
                    raise ValueError(
                        "synthetic Go fixture is not a bounded regular source file"
                    )
                data = file.read(65537)
                if len(data) > 65536:
                    raise ValueError("synthetic Go fixture exceeds its capture bound")
                files[name] = data
    finally:
        os.close(parent)
    return files


def run_go_check(
    client: Client,
    rootfs: Path,
    output: Path,
    sources: dict[str, bytes],
    toolchain: dict[str, Any],
) -> None:
    output.mkdir(mode=0o700)
    work = output / "source"
    work.mkdir(mode=0o700)
    for name in _FILES:
        (work / name).write_bytes(sources[name])
    if read_sources(work, _FILES, allowed_directories=()) != {
        name: sources[name] for name in _FILES
    }:
        raise ValueError(
            "independent synthetic Go source differs from its fixed fixture"
        )
    scope = "strata-flash-" + uuid4().hex
    write_json(
        output / "launch.json",
        {
            "scope": scope,
            "toolchain": toolchain,
            "wall_seconds": _TIMEOUT,
            "version_command": list(_VERSION),
            "test_command": list(_TEST_COMMAND),
        },
    )
    with subprocess.Popen(
        [
            "systemd-run",
            "--user",
            "--scope",
            "--quiet",
            f"--unit={scope}",
            f"--property=MemoryMax={MEMORY_MB}M",
            "--property=MemorySwapMax=0",
            f"--property=TasksMax={TASK_LIMIT}",
            f"--property=CPUQuota={CPU_QUOTA}",
            str(client.bubblewrap),
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--ro-bind",
            str(rootfs),
            "/",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--ro-bind",
            str(work),
            "/workspace",
            "--chdir",
            "/workspace",
            "--clearenv",
            "--setenv",
            "PATH",
            "/opt/go/bin:/usr/local/bin:/usr/bin:/bin",
            "--setenv",
            "GOENV",
            "off",
            "--setenv",
            "GOWORK",
            "off",
            "--setenv",
            "GOTOOLCHAIN",
            "local",
            "--setenv",
            "GOPROXY",
            "off",
            "--setenv",
            "GOSUMDB",
            "off",
            "--setenv",
            "CGO_ENABLED",
            "0",
            "--setenv",
            "GOMAXPROCS",
            "2",
            "--setenv",
            "GOCACHE",
            "/tmp/go-build",
            "--setenv",
            "GOMODCACHE",
            "/tmp/go-mod",
            "--",
            "/usr/local/bin/python3",
            "-c",
            _DRIVER,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=_TIMEOUT)
        finally:
            stopped = _stop_scope(scope, proc)
    (output / "go-result.json").write_bytes(stdout)
    (output / "launcher.stderr").write_bytes(stderr)
    write_json(
        output / "process.json",
        {"returncode": proc.returncode, "scope_stopped": stopped},
    )
    require_inactive_scope(output, confirm=True)


def go_proof(
    output: Path, sources: dict[str, bytes], toolchain: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, str]]:
    if output.is_symlink() or any(
        (output / name).is_symlink() for name in _RESULT_FILES
    ):
        raise ValueError("independent synthetic Go evidence contains a path alias")
    tested_sources = read_sources(output / "source", _FILES, allowed_directories=())
    launch = json.loads((output / "launch.json").read_bytes())
    process = json.loads((output / "process.json").read_bytes())
    captured = json.loads((output / "go-result.json").read_bytes())
    expected_version = f"go version {toolchain['go_version']} linux/amd64"
    if (
        launch["toolchain"] != toolchain
        or launch["test_command"] != list(_TEST_COMMAND)
        or launch["version_command"] != list(_VERSION)
        or launch["wall_seconds"] != _TIMEOUT
        or tested_sources != {name: sources[name] for name in _FILES}
        or type(process["returncode"]) is not int
        or process["returncode"] != 0
        or type(captured["version"]["returncode"]) is not int
        or captured["version"] != {"returncode": 0, "stdout": expected_version + "\n"}
        or type(captured["tests"]["returncode"]) is not int
        or captured["tests"]["returncode"] != 0
    ):
        raise ValueError(
            "independent synthetic Go test failed or differs from its fixed fixture"
        )
    events = [json.loads(line) for line in captured["tests"]["stdout"].splitlines()]
    test_actions = [
        row["Action"]
        for row in events
        if row.get("Package") == _PACKAGE
        and row.get("Test") == _TEST
        and row["Action"] != "output"
    ]
    package_outcomes = [
        row["Action"]
        for row in events
        if row.get("Package") == _PACKAGE
        and "Test" not in row
        and row["Action"] in ("pass", "fail", "skip")
    ]
    if (
        test_actions != ["run", "pass"]
        or package_outcomes != ["pass"]
        or any(row["Action"] in ("fail", "skip") for row in events)
    ):
        raise ValueError("independent synthetic Go test did not report TestSum passing")
    attachments = {name: sha_file(output / name) for name in _RESULT_FILES} | {
        f"source/{name}": checksum(data) for name, data in tested_sources.items()
    }
    return {"go_version": expected_version, "test": _TEST, "returncode": 0}, attachments
