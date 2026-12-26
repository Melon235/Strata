"""Run Go tests in an offline container and judge the test event stream."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO, Literal
from uuid import uuid4

from eval.oracle.bank import Artifact, TestGroup, Toolchain, _Record

GroupStatus = Literal["passed", "failed", "compile_error", "infrastructure_error"]
_TIMEOUT = 900
_TERMINAL = {"pass", "fail", "skip"}


@dataclass(frozen=True)
class GroupResult:
    status: GroupStatus
    expected: int
    executed: int = 0
    passed: int = 0
    skipped: int = 0
    observed: int = 0
    completed: int = 0
    failed_leaves: int = 0
    reason: str | None = None


def judge_events(
    lines: Iterable[bytes], returncode: int | None, group: TestGroup
) -> GroupResult:
    runs: set[str] = set()
    outcomes: dict[str, str] = {}
    package_terminal = None
    package_started = False
    test_event_seen = False
    build_failed = False
    legacy_terminal = False
    malformed = False
    legacy_build_failure = f"FAIL\t{group.package} [build failed]".encode()
    for line in lines:
        if package_terminal is not None or legacy_terminal:
            malformed = True
            continue
        # Older Go releases emit this terminal line as plain text even with -json.
        if line.rstrip(b"\r\n") == legacy_build_failure:
            legacy_terminal = True
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            malformed = True
            continue
        if not isinstance(event, dict) or not isinstance(event.get("Action"), str):
            malformed = True
            continue
        action = event["Action"]
        if action in {"build-output", "build-fail"}:
            import_path = event.get("ImportPath")
            if not isinstance(import_path, str) or not import_path:
                malformed = True
            build_failed |= action == "build-fail"
            continue
        if event.get("Package") != group.package:
            malformed = True
            continue
        test = event.get("Test")
        if test is None:
            if action == "start":
                malformed |= package_started or test_event_seen
                package_started = True
            elif action in _TERMINAL:
                package_terminal = action
                failed_build = event.get("FailedBuild")
                if action == "fail" and isinstance(failed_build, str) and failed_build:
                    build_failed = True
            elif action == "run":
                malformed = True
            continue

        test_event_seen = True
        if not isinstance(test, str) or not test:
            malformed = True
        elif action == "run":
            malformed |= test in runs
            runs.add(test)
        elif action in _TERMINAL:
            if test not in runs or test in outcomes:
                malformed = True
            else:
                outcomes[test] = action

    expected = set(group.expected)
    parents = set()
    for test in runs:
        while "/" in test:
            test = test.rsplit("/", 1)[0]
            parents.add(test)
    result = GroupResult(
        status="infrastructure_error",
        expected=len(expected),
        executed=len(runs & expected),
        passed=sum(outcomes.get(test) == "pass" for test in expected),
        skipped=sum(action == "skip" for action in outcomes.values()),
        observed=len(runs),
        completed=len(outcomes.keys() & expected),
        failed_leaves=sum(outcomes.get(test) == "fail" for test in expected - parents),
    )
    if malformed or runs != outcomes.keys():
        return replace(result, reason="invalid_events")
    if (
        returncode in (1, 2)
        and not test_event_seen
        and (legacy_terminal or (build_failed and package_terminal in (None, "fail")))
    ):
        return replace(result, status="compile_error")
    if returncode not in (0, 1):
        return replace(result, reason="process_error")
    if build_failed or legacy_terminal or package_terminal is None:
        return replace(result, reason="invalid_events")
    if result.skipped or package_terminal == "skip":
        return replace(result, status="failed", reason="skipped_tests")
    if runs != expected:
        reason = "unexpected_tests" if runs - expected else "missing_tests"
        return replace(result, status="failed", reason=reason)
    if (
        returncode == 0
        and package_terminal == "pass"
        and result.passed == len(expected)
    ):
        return replace(result, status="passed")
    if returncode == 1 and package_terminal == "fail" and "fail" in outcomes.values():
        return replace(result, status="failed", reason="test_failure")
    return replace(result, reason="package_failure")


def container_command(
    toolchain: Toolchain,
    source: Path,
    cache: Path,
    name: str,
    entrypoint: str,
    command: Sequence[str],
) -> list[str]:
    mounts = [
        f"type=bind,source={source},target=/workspace,readonly",
        f"type=bind,source={cache / 'go-build'},target=/gocache",
        f"type=bind,source={cache / 'go-mod'},target=/gomodcache",
    ]
    if any("," in str(path) or "\n" in str(path) for path in (source, cache)):
        raise ValueError("workspace and cache paths cannot contain commas or newlines")
    env = {
        "HOME": "/tmp",
        "GOPATH": "/tmp/go",
        "GOENV": "off",
        "GOMAXPROCS": "2",
        "CGO_ENABLED": "0",
        "GOPROXY": "off",
        "GOSUMDB": "off",
        "GOTOOLCHAIN": "local",
        "GOCACHE": "/gocache",
        "GOMODCACHE": "/gomodcache",
    }
    argv = [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--platform",
        toolchain.platform,
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--memory=4g",
        "--memory-swap=4g",
        "--cpus=2",
        "--pids-limit=256",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,exec,size=2g",
        "--workdir",
        "/workspace",
    ]
    for mount in mounts:
        argv.extend(("--mount", mount))
    for key, value in env.items():
        argv.extend(("--env", f"{key}={value}"))
    return [*argv, "--entrypoint", entrypoint, toolchain.image, *command]


_DOCKER_ENV = {
    "PATH": os.environ.get("PATH", os.defpath),
    "DOCKER_HOST": "unix:///var/run/docker.sock",
    "LC_ALL": "C",
}


class ContainerRun(_Record):
    command: tuple[str, ...]
    returncode: int | None
    execution_error: str | None = None


def run_container(
    toolchain: Toolchain,
    source: Path,
    cache: Path,
    entrypoint: str,
    command: Sequence[str],
    log: Path,
    *,
    timeout: int = _TIMEOUT,
) -> ContainerRun:
    for part in ("go-build", "go-mod"):
        target = cache / part
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        if target.resolve() != target:
            raise ValueError("cache directories must not be links")
    name = f"strata-oracle-{uuid4().hex}"
    argv = container_command(toolchain, source, cache, name, entrypoint, command)
    stderr_path = log.with_suffix(".stderr")
    result = None
    execution_error = None
    with log.open("xb") as output, stderr_path.open("xb") as errors:
        try:
            result = subprocess.run(
                argv,
                env=_DOCKER_ENV,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=errors,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            execution_error = type(exc).__name__
            errors.write(f"container execution: {execution_error}\n".encode())
        finally:
            if result is None or result.returncode >= 125:
                _remove_container(name, errors)
    return ContainerRun(
        command=tuple(argv),
        returncode=None if result is None else result.returncode,
        execution_error=execution_error,
    )


def _remove_container(name: str, log: BinaryIO) -> None:
    try:
        removal = subprocess.run(
            ["docker", "rm", "-f", name],
            env=_DOCKER_ENV,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=False,
            timeout=20,
        )
        if removal.returncode and b"No such container" not in removal.stderr:
            log.write(removal.stderr)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.write(f"container cleanup: {type(exc).__name__}\n".encode())


def go_test_command(group: TestGroup) -> tuple[str, ...]:
    command: tuple[str, ...] = (
        "test",
        "-p=2",
        "-count=1",
        "-json",
        "-mod=vendor",
        "-buildvcs=false",
        "-timeout=3m",
    )
    if group.run is not None:
        command += ("-run", group.run)
    return (*command, group.package)


class TestRunEvidence(_Record):
    group: TestGroup
    toolchain: Toolchain
    process: ContainerRun
    stdout: Artifact
    stderr: Artifact

    def recompute(
        self, root: Path, stage: str, group: TestGroup, toolchain: Toolchain
    ) -> GroupResult:
        suffix = ("--entrypoint", "go", toolchain.image, *go_test_command(group))
        if (
            self.group != group
            or self.toolchain != toolchain
            or self.process.command[:2] != ("docker", "run")
            or "--network=none" not in self.process.command[: -len(suffix)]
            or self.process.command[-len(suffix) :] != suffix
            or (self.process.returncode is None)
            != (self.process.execution_error is not None)
            or self.stdout.path != f"{stage}.jsonl"
            or self.stderr.path != f"{stage}.stderr"
        ):
            raise ValueError("test execution does not match the frozen group")
        self.stderr.verified(root)
        with self.stdout.verified(root).open("rb") as handle:
            return judge_events(handle, self.process.returncode, group)


def run_tests(
    toolchain: Toolchain, source: Path, cache: Path, group: TestGroup, log: Path
) -> GroupResult:
    process = run_container(toolchain, source, cache, "go", go_test_command(group), log)
    evidence = TestRunEvidence(
        group=group,
        toolchain=toolchain,
        process=process,
        stdout=Artifact.capture(log.parent, log.name),
        stderr=Artifact.capture(log.parent, log.with_suffix(".stderr").name),
    )
    log.with_suffix(".run.json").write_text(
        evidence.model_dump_json() + "\n", encoding="utf-8"
    )
    with log.open("rb") as handle:
        return judge_events(handle, process.returncode, group)
