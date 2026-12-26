"""Run the native Codex tool client without provider credentials in its namespace."""

from __future__ import annotations

import json
import re
import signal
import subprocess
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Event, Thread, current_thread, main_thread
from typing import Any, BinaryIO, cast
from uuid import uuid4

from eval.flash.budget import REQUEST_LIMIT, Ledger, request_counts
from eval.flash.evidence import verify_gateway
from eval.flash.provider import MODEL, OfficialResponses
from eval.flash.transport import flash_gateway
from eval.pilot.experiment import _ANSI_SGR, _EXEC_REJECTED
from eval.pilot.preflight import load_events
from eval.pilot.protocol import checksum
from eval.pilot.runtime import WALL_SECONDS, Client, sandbox_command, write_json

_CLARIFICATION = re.compile(
    r"\b(?:could you|can you|please)\s+(?:provide|share|clarify|specify|confirm)"
    r"|\b(?:need|would need)\s+(?:the|to know|more|clarification)\b"
    r"|\bwhat (?:is|are|should|does|do)\b[^\n.!?]{1,180}\?"
    r"|请(?:提供|补充|明确|确认)|需要(?:明确|补充|提供)",
    re.IGNORECASE,
)


def sanitize_event(event: dict[str, Any], synthetic: bool) -> dict[str, Any] | None:
    name = event.get("type")
    if name == "thread.started":
        return {"type": name, "thread_id": event["thread_id"]}
    if name in ("turn.started", "turn.completed", "turn.failed", "error"):
        return {"type": name}
    if name != "item.completed":
        return None
    item = event.get("item", {})
    kind = item.get("type")
    if kind == "reasoning":
        return None
    if kind == "command_execution":
        command = item.get("command", "")
        text = item.get("aggregated_output", "")
        record = {
            "type": kind,
            "exit_code": item.get("exit_code"),
            "command_sha256": checksum(command.encode()),
        }
        if synthetic:
            record["smoke"] = (
                "python3 smoke.py" in command and "PILOT_NATIVE_TOOL_SMOKE_OK" in text
            )
            record["go_test"] = (
                "go test ./..." in command and "pilot.example/synthetic" in text
            )
            record["go_version"] = next(
                (
                    line
                    for line in text.splitlines()
                    if re.fullmatch(r"go version go[0-9.]+ linux/amd64", line)
                ),
                None,
            )
    elif kind == "agent_message":
        text = item.get("text", "")
        record = {
            "type": kind,
            "phase": item.get("phase"),
            "text_sha256": checksum(text.encode()),
            "clarification_signal": bool(_CLARIFICATION.search(text)),
        }
    elif kind in ("file_change", "error"):
        record = {"type": kind}
    else:
        return None
    return {"type": name, "item": record}


def capture_events(source: Iterable[bytes], output: Path, synthetic: bool) -> None:
    with output.open("x", encoding="utf-8") as handle:
        for line in source:
            try:
                event = sanitize_event(json.loads(line), synthetic)
            except (AttributeError, KeyError, TypeError, ValueError):
                event = {"type": "unparseable_client_event"}
            if event is not None:
                handle.write(json.dumps(event, sort_keys=True) + "\n")
                handle.flush()


def capture_stderr(source: Iterable[bytes], output: Path) -> None:
    count = rejected = 0
    for line in source:
        count += 1
        if _EXEC_REJECTED.search(_ANSI_SGR.sub("", line.decode(errors="replace"))):
            rejected += 1
    write_json(output, {"stderr_lines": count, "preexecution_rejections": rejected})


def _stop_scope(scope: str, process: subprocess.Popen[bytes]) -> bool:
    try:
        return (
            subprocess.run(
                ["systemctl", "--user", "stop", scope + ".scope"],
                timeout=15,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            ).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=15)


def require_inactive_scope(output: Path, *, confirm: bool = False) -> None:
    launch = output / "launch.json"
    if not launch.is_file():
        if confirm and (output / "gateway.jsonl").exists():
            raise ValueError("prior native scope has no launcher evidence")
        return
    scope = json.loads(launch.read_bytes())["scope"]
    if not isinstance(scope, str) or not re.fullmatch(
        r"strata-flash-[0-9a-f]{32}", scope
    ):
        raise ValueError("invalid native launcher scope in recovery record")
    process = output / "process.json"
    if process.is_file():
        end = json.loads(process.read_bytes())
        stopped = end.get("scope_stopped")
        if stopped is True or (
            not confirm and stopped is None and end.get("launcher_signal") is None
        ):
            return
    status = subprocess.run(
        [
            "systemctl",
            "--user",
            "show",
            "--value",
            "--property=ActiveState",
            scope + ".scope",
        ],
        timeout=5,
        capture_output=True,
        check=False,
    )
    if status.returncode or status.stdout.strip() not in (b"inactive", b"failed"):
        raise RuntimeError(
            "prior native scope may still be running; preserve its evidence"
        )


@contextmanager
def _notice_caller_signals() -> Iterator[list[int]]:
    received: list[int] = []

    def mark(signum: int, _frame: object) -> None:
        if not received:
            received.append(signum)

    previous = {}
    if current_thread() is main_thread():
        for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.signal(signum, mark)
    try:
        yield received
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def run_native(
    client: Client,
    rootfs: Path,
    control: Path,
    work: Path,
    output: Path,
    prompt: bytes,
    transport: OfficialResponses,
    ledger: Ledger,
    slot: str,
    phase: str,
    *,
    wall_seconds: float | None = None,
    request_limit: int = REQUEST_LIMIT,
    attest_history: bool = False,
) -> bool:
    cache = output / "solver-cache"
    for name in ("build", "modules"):
        (cache / name).mkdir(mode=0o700, parents=True)
    scope = "strata-flash-" + uuid4().hex
    start = time.monotonic()
    limit = WALL_SECONDS if wall_seconds is None else wall_seconds
    if not 0 < limit <= WALL_SECONDS or not 0 < request_limit <= REQUEST_LIMIT:
        raise ValueError("a native probe cannot extend the frozen limits")
    deadline = start + limit
    write_json(
        output / "launch.json",
        {
            "scope": scope,
            "started_unix_ns": time.time_ns(),
            "wall_seconds": limit,
        },
    )
    timed_out = False
    stopped_scope = None
    stopping = Event()
    launcher: subprocess.Popen[bytes] | None = None

    def cancelled() -> bool:
        if launcher is not None and launcher.poll() is not None:
            stopping.set()
        return bool(received) or stopping.is_set()

    with TemporaryDirectory(prefix="strata-flash-relay-", dir="/tmp") as socket_dir:
        relay = Path(socket_dir)
        command = sandbox_command(client, rootfs, control, work, cache, relay, scope)
        with (
            _notice_caller_signals() as received,
            flash_gateway(
                relay / "gateway.sock",
                output,
                ledger,
                transport,
                slot,
                phase,
                prompt.decode(),
                deadline,
                cancelled=cancelled,
                request_limit=request_limit,
                attest_history=attest_history,
            ),
            TemporaryFile(dir=relay) as stdin,
        ):
            stdin.write(prompt)
            stdin.seek(0)
            with subprocess.Popen(
                command,
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            ) as process:
                launcher = process
                stderr = cast(BinaryIO, process.stderr)
                stdout = cast(BinaryIO, process.stdout)
                readers = (
                    Thread(
                        target=capture_events,
                        args=(stdout, output / "client.jsonl", phase == "preflight"),
                    ),
                    Thread(
                        target=capture_stderr,
                        args=(stderr, output / "client-diagnostics.json"),
                    ),
                )
                for reader in readers:
                    reader.start()
                try:
                    while not received:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            timed_out = process.poll() is None
                            break
                        try:
                            process.wait(timeout=min(remaining, 0.25))
                            break
                        except subprocess.TimeoutExpired:
                            continue
                finally:
                    stopping.set()
                    if process.poll() is None:
                        stopped_scope = _stop_scope(scope, process)
                    observed_exit = time.time_ns()
                    for reader in readers:
                        reader.join(timeout=15)
                        if reader.is_alive():
                            raise RuntimeError("native client trace did not close")
    signal_received = received[0] if received else None
    launcher_signal = -process.returncode if process.returncode < 0 else None
    pause = (
        signal_received is not None
        or (launcher_signal is not None and not timed_out)
        or stopped_scope is False
    )
    write_json(
        output / "process.json",
        {
            "returncode": process.returncode,
            "timed_out": timed_out,
            "launcher_pid": process.pid,
            "observed_exit_unix_ns": observed_exit,
            "caller_signal": signal_received,
            "launcher_signal": launcher_signal,
            "scope_stopped": stopped_scope,
            "elapsed_sec": round(time.monotonic() - start, 3),
        },
    )
    return pause


def inspect_turn(
    output: Path,
    records: list[dict[str, Any]],
    prompt_sha: str,
    *,
    legacy: bool = False,
) -> dict[str, Any]:
    relay = load_events(output / "gateway.jsonl")
    gateway = verify_gateway(relay, records, prompt_sha)
    counts = (
        {"requests": len(records)}
        if legacy
        else {**request_counts(records), "dispatches": gateway.dispatches}
    )
    process = json.loads((output / "process.json").read_bytes())
    events = load_events(output / "client.jsonl")
    diagnostics = json.loads((output / "client-diagnostics.json").read_bytes())
    threads = [
        event["thread_id"] for event in events if event["type"] == "thread.started"
    ]
    commands = [
        event["item"]
        for event in events
        if event["type"] == "item.completed"
        and event["item"]["type"] == "command_execution"
    ]
    visible = [
        event["item"]
        for event in events
        if event["type"] == "item.completed"
        and event["item"]["type"] == "agent_message"
    ]
    complete = (
        process["returncode"] == 0
        and not process["timed_out"]
        and len(threads) == 1
        and sum(e["type"] == "turn.completed" for e in events) == 1
        and bool(records)
        and not any(
            e["type"] in ("error", "turn.failed", "unparseable_client_event")
            for e in events
        )
        and gateway.terminals == len(records)
        and all(
            r["http"] == 200
            and r["outcome"] == "response.completed"
            and r["model"] == MODEL
            and r["input_tokens"] is not None
            for r in records
        )
        and not any(e["event"] == "local_rejection" for e in relay)
    )
    return {
        **process,
        "status": "solved" if complete else "tool_or_environment_error",
        "thread": threads[0] if len(threads) == 1 else None,
        **counts,
        "shell_completed": len(commands),
        "shell_nonzero": sum(
            type(e["exit_code"]) is int and e["exit_code"] != 0 for e in commands
        ),
        "shell_rejected": diagnostics["preexecution_rejections"],
        "clarification_signal": bool(visible and visible[-1]["clarification_signal"]),
        "accounted_nano_cny": sum(r["charge"] for r in records),
    }
