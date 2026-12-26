"""Serial solver execution, candidate collection, and independent receipt replay."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from eval.oracle.__main__ import _export
from eval.oracle.bank import Bank
from eval.oracle.receipt import Trial, audit_receipt
from eval.oracle.workspace import _git
from eval.pilot.gateway import exact_first_prompt, validate_request
from eval.pilot.preflight import load_events
from eval.pilot.protocol import Slot, checksum, read_protocol, verified_bank
from eval.pilot.runtime import EFFORT, MODEL, Client, run_client, sha_file, write_json

_MIN_FREE = 16 * 1024**3
_RUN_FILES = (
    "input.md",
    "process.json",
    "client.jsonl",
    "client.stderr",
    "gateway.jsonl",
    "first-request.json",
    "candidate.diff",
    "untracked.bin",
    "changed.bin",
)
_ANSI_SGR = re.compile(r"\x1b\[[0-9;]*m")
_EXEC_REJECTED = re.compile(
    r"\bERROR codex_core::tools::router: error=exec_command failed: "
    r'CreateProcess \{ message: "Rejected\b'
)


def _git_output(work: Path, *args: str) -> bytes:
    completed = _git(work, list(args))
    if completed.returncode:
        raise ValueError("could not recover the candidate from its frozen Git tree")
    return completed.stdout


def _candidate(work: Path, output: Path, head: str) -> dict[str, Any]:
    if (
        _git_output(work, "rev-parse", "HEAD").strip().decode() != head
        or _git_output(work, "rev-list", "--count", "HEAD").strip() != b"1"
        or _git_output(work, "remote").strip()
    ):
        raise ValueError("candidate Git history differs from its starting point")
    diff = _git_output(
        work, "diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD"
    )
    changed = _git_output(work, "diff", "--name-only", "-z", "--no-ext-diff", "HEAD")
    untracked = _git_output(work, "ls-files", "-z", "--others")
    (output / "candidate.diff").write_bytes(diff)
    (output / "untracked.bin").write_bytes(untracked)
    (output / "changed.bin").write_bytes(changed)
    return {
        "changed": [os.fsdecode(path) for path in changed.split(b"\0") if path],
        "untracked": [os.fsdecode(path) for path in untracked.split(b"\0") if path],
        "empty": not diff and not untracked,
        "patch_sha256": checksum(diff),
    }


def _completed_shell_commands(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        event["item"]
        for event in events
        if event["type"] == "item.completed"
        and event["item"]["type"] == "command_execution"
    ]


def shell_statistics(output: Path) -> dict[str, int]:
    commands = _completed_shell_commands(load_events(output / "client.jsonl"))
    diagnostics = (output / "client.stderr").read_text(encoding="utf-8").splitlines()
    return {
        "completed_shell_commands": len(commands),
        "completed_nonzero_exits": sum(
            type(command.get("exit_code")) is int and command["exit_code"] != 0
            for command in commands
        ),
        "preexecution_rejections": sum(
            _EXEC_REJECTED.search(_ANSI_SGR.sub("", line)) is not None
            for line in diagnostics
        ),
    }


def inspect_turn(output: Path, prompt: bytes, tools: tuple[str, ...]) -> dict[str, Any]:
    process = json.loads((output / "process.json").read_bytes())
    events = load_events(output / "client.jsonl")
    relay = load_events(output / "gateway.jsonl")
    threads = [
        event["thread_id"] for event in events if event["type"] == "thread.started"
    ]
    turns = [event for event in events if event["type"] == "turn.completed"]
    dispatches = [event for event in relay if event["event"] == "dispatch"]
    completed = [event for event in relay if event["event"] == "response.completed"]
    http = [event for event in relay if event["event"] == "http"]
    expected_requests = list(range(1, len(dispatches) + 1))
    if (
        process["returncode"] != 0
        or process["timed_out"]
        or len(threads) != 1
        or len(turns) != 1
        or not dispatches
        or any(e["type"] in ("error", "turn.failed") for e in events)
        or any(
            e["event"] not in ("dispatch", "http", "response.completed") for e in relay
        )
        or any(
            e["model"] != MODEL or e["effort"] != EFFORT or tuple(e["tools"]) != tools
            for e in dispatches
        )
        or any(e["model"] != MODEL for e in completed)
        or any(e["status"] != 200 for e in http)
        or any(
            [e["request"] for e in items] != expected_requests
            for items in (dispatches, http, completed)
        )
    ):
        return {
            "status": "tool_or_environment_error",
            "thread": threads[0] if len(threads) == 1 else None,
            "requests": len(dispatches),
            **process,
        }
    first = (output / "first-request.json").read_bytes()
    response, first_tools = validate_request(first, MODEL, EFFORT)
    if (
        list(tools) != first_tools
        or checksum(first) != dispatches[0]["sha256"]
        or not exact_first_prompt(response, prompt.decode())
    ):
        raise ValueError("model did not receive exactly its authorized user prompt")
    return {
        "status": "solved",
        "thread": threads[0],
        "requests": len(dispatches),
        **process,
        # Retain the original archive field. Separate diagnostics are reported by shell_statistics.
        "tool_calls": len(_completed_shell_commands(events)),
        "usage": turns[0].get("usage"),
        "cost": None,
    }


def solve(
    root: Path,
    bank_path: Path,
    rootfs: Path,
    client: Client,
    auth: Path,
    expected: str,
) -> None:
    protocol = read_protocol(root, expected)
    if client.identity() != protocol["client"]:
        raise ValueError(
            "the native client identity changed after freezing the protocol"
        )
    bank_path, bank, _ = verified_bank(bank_path)
    cases = {case.id: case for case in bank.cases}
    trials = root / "trials"
    trials.mkdir(mode=0o700, exist_ok=True)
    seen: set[str] = set()
    for row in protocol["schedule"]:
        slot = Slot(**row)
        case = cases[slot.case]
        output = trials / slot.slug
        target_root = rootfs / case.toolchain.go_version
        image = (rootfs / f"{case.toolchain.go_version}.image").read_text().strip()
        if image != case.toolchain.image or not target_root.is_dir():
            raise ValueError("prepared Go root differs from the frozen image")
        if (output / "run.json").is_file():
            result = json.loads((output / "run.json").read_bytes())
            for name, digest in result["artifacts"].items():
                if sha_file(output / name) != digest:
                    raise ValueError("previous trial artifact changed")
            thread = result["turn"].get("thread")
            if thread in seen:
                raise ValueError("a native session ID was reused")
            if thread is not None:
                seen.add(thread)
            continue
        if output.exists():
            raise RuntimeError(
                f"{slot.slug} has unfinished execution evidence; preserve and resolve it before resuming"
            )
        if shutil.disk_usage(root).free < _MIN_FREE:
            raise RuntimeError("private volume fell below the frozen free-space floor")
        output.mkdir(mode=0o700)
        _export(bank_path, case, output / "export")
        work = output / "export/source"
        head = _git_output(work, "rev-parse", "HEAD").strip().decode()
        prompt = (root / "frozen" / slot.input_path).read_bytes()
        write_json(
            output / "start.json",
            {
                "slot": row,
                "protocol_sha256": expected,
                "head": head,
                "prompt_sha256": checksum(prompt),
            },
        )
        run_client(
            client,
            target_root,
            root / "frozen/control",
            work,
            output,
            auth,
            prompt,
            tools=tuple(protocol["tool_names"]),
        )
        turn = inspect_turn(output, prompt, tuple(protocol["tool_names"]))
        candidate = _candidate(work, output, head)
        if turn.get("thread") in seen:
            raise ValueError("a native session ID was reused")
        if turn.get("thread") is not None:
            seen.add(turn["thread"])
        write_json(
            output / "run.json",
            {
                "slot": row,
                "protocol_sha256": expected,
                "turn": turn,
                "candidate": candidate,
                "artifacts": {
                    name: sha_file(output / name)
                    for name in (*_RUN_FILES, "start.json")
                    if (output / name).is_file()
                },
            },
        )
        print(
            json.dumps(
                {
                    "slot": slot.slug,
                    "status": turn["status"],
                    "requests": turn["requests"],
                    "wall_sec": turn["elapsed_sec"],
                    "empty": candidate["empty"],
                }
            ),
            flush=True,
        )
        if turn["status"] != "solved":
            raise RuntimeError(
                f"{slot.slug} stopped on an infrastructure or client failure"
            )


def prepare_judge(root: Path, original: Path, bank: Bank, manifest: bytes) -> Path:
    target = root / "judge-bank"
    if target.exists():
        verified_bank(target)
        return target
    staging = root / "preparing-judge-bank"
    staging.mkdir(mode=0o700)
    for case in bank.cases:
        for asset in case.assets():
            path = staging / asset.path
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not path.exists():
                shutil.copyfile(asset.verified(original), path)
    (staging / "bank.json").write_bytes(manifest)
    source_cache = original / "cache/judge"
    if source_cache.is_dir():
        shutil.copytree(source_cache, staging / "cache/judge", symlinks=True)
    verified_bank(staging)
    staging.rename(target)
    return target


def _read_run(
    output: Path,
    slot: Slot,
    protocol: dict[str, Any],
    expected: str,
) -> dict[str, Any]:
    record = json.loads((output / "run.json").read_bytes())
    for name, digest in record["artifacts"].items():
        if name not in (*_RUN_FILES, "start.json") or sha_file(output / name) != digest:
            raise ValueError("trial artifacts differ from the capture record")
    prompt = (output.parent.parent / "frozen" / slot.input_path).read_bytes()
    start = json.loads((output / "start.json").read_bytes())
    if (
        record["slot"] != asdict(slot)
        or start["slot"] != asdict(slot)
        or record["protocol_sha256"] != expected
        or start["protocol_sha256"] != expected
        or start["prompt_sha256"] != checksum(prompt)
        or (output / "input.md").read_bytes() != prompt
        or record["turn"] != inspect_turn(output, prompt, tuple(protocol["tool_names"]))
    ):
        raise ValueError("trial diverges from its scheduled inputs or native evidence")
    patch = (output / "candidate.diff").read_bytes()
    candidate = record["candidate"]
    lists = {
        group: [
            os.fsdecode(path)
            for path in (output / name).read_bytes().split(b"\0")
            if path
        ]
        for group, name in (("changed", "changed.bin"), ("untracked", "untracked.bin"))
    }
    if (
        candidate["patch_sha256"] != checksum(patch)
        or candidate["changed"] != lists["changed"]
        or candidate["untracked"] != lists["untracked"]
        or candidate["empty"] != (not patch and not lists["untracked"])
    ):
        raise ValueError(
            "candidate inventory or digest differs from its original capture"
        )
    return record


def _bound_trial(
    target: Path,
    slot: Slot,
    returned: dict[str, Any],
    link: dict[str, Any],
    bank_sha256: str,
    patch_sha256: str,
) -> Trial:
    receipt_id, digest = link["receipt"], link["receipt_sha256"]
    binding = {"case": slot.case, "receipt": receipt_id, "receipt_sha256": digest}
    if (
        not isinstance(returned, dict)
        or not isinstance(digest, str)
        or not re.fullmatch(r"[a-f0-9]{64}", digest)
        or any(returned.get(key) != value for key, value in binding.items())
    ):
        raise ValueError("judge CLI output does not match the trial's score link")
    receipt = audit_receipt(target, receipt_id, digest)
    (trial,) = receipt.trials
    if (
        receipt.manifest.sha256 != bank_sha256
        or receipt.plan.case != slot.case
        or receipt.plan.kind != "judge"
        or trial.key.variant != "candidate"
        or (trial.patch is not None and trial.patch.sha256 != patch_sha256)
    ):
        raise ValueError(
            "candidate verdict is for a different candidate or frozen bank"
        )
    if json.dumps(returned, sort_keys=True) != json.dumps(
        {**binding, **asdict(trial.verdict)}, sort_keys=True
    ):
        raise ValueError("judge CLI verdict does not match the recomputed receipt")
    return trial


def score(
    root: Path,
    bank_path: Path,
    expected: str,
    *,
    solver_revision: str | None = None,
) -> None:
    protocol = read_protocol(root, expected, solver_revision=solver_revision)
    bank_path, bank, manifest = verified_bank(bank_path)
    target = prepare_judge(root, bank_path, bank, manifest)
    for row in protocol["schedule"]:
        slot = Slot(**row)
        output = root / "trials" / slot.slug
        if not (output / "run.json").is_file():
            continue
        run = _read_run(output, slot, protocol, expected)
        if run["turn"]["status"] != "solved" or (output / "score.json").exists():
            continue
        if shutil.disk_usage(root).free < _MIN_FREE:
            raise RuntimeError("private volume fell below the frozen free-space floor")
        # The CLI creates separate public and hidden caches for every candidate.
        # A directory argument records the canonical patch rejection for untracked files.
        patch = output if run["candidate"]["untracked"] else output / "candidate.diff"
        command = [
            sys.executable,
            "-m",
            "eval.oracle",
            "--bank",
            str(target),
            "judge",
            slot.case,
            str(patch),
        ]
        execution = subprocess.run(command, capture_output=True, check=False)
        (output / "judge-cli.stderr").write_bytes(execution.stderr)
        (output / "judge-cli.json").write_bytes(execution.stdout)
        if execution.returncode not in (0, 1):
            raise RuntimeError(
                "the pinned judge CLI did not produce a candidate receipt"
            )
        returned = json.loads(execution.stdout)
        link = {
            "receipt": returned["receipt"],
            "receipt_sha256": returned["receipt_sha256"],
            "judge_cli_sha256": sha_file(output / "judge-cli.json"),
            "run_sha256": sha_file(output / "run.json"),
        }
        trial = _bound_trial(
            target,
            slot,
            returned,
            link,
            protocol["bank_sha256"],
            run["candidate"]["patch_sha256"],
        )
        if execution.returncode != int(trial.verdict.status != "passed"):
            raise ValueError(
                "judge CLI returned a receipt for a different case or result"
            )
        write_json(output / "score.json", link)
        print(
            json.dumps(
                {
                    "slot": slot.slug,
                    "verdict": trial.verdict.status,
                    "empty": run["candidate"]["empty"],
                }
            ),
            flush=True,
        )


def _assertion_failure(group: dict[str, Any], *, require_leaf: bool) -> bool:
    return bool(
        group["status"] == "failed"
        and group["reason"] == "test_failure"
        and (not require_leaf or group["failed_leaves"] > 0)
        and group["skipped"] == 0
        and group["executed"] == group["completed"] == group["expected"] > 0
    )


def _evidence_status(verdict: dict[str, Any], empty: bool) -> str:
    status = verdict["status"]
    failed_stage = {"public_failure": "public", "contract_failure": "hidden"}.get(
        status
    )
    if failed_stage is not None and not _assertion_failure(
        verdict[failed_stage], require_leaf=failed_stage == "hidden"
    ):
        return "incomplete_evidence"
    if empty and status in ("passed", "public_failure", "contract_failure"):
        return "empty_submission"
    return status


def qualifies(result: dict[str, Any]) -> bool:
    verdict = result.get("judge")
    if result["status"] != "contract_failure" or verdict is None:
        return False
    return verdict["public"]["status"] == "passed" and _assertion_failure(
        verdict["hidden"], require_leaf=True
    )


def decision(rows: list[dict[str, Any]]) -> dict[str, Any]:
    cases: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        cases.setdefault(row["case"], []).append(row)
    qualifying = []
    for case_id, group in sorted(cases.items()):
        native = [row for row in group if row["arm"] == "native"]
        oracle = [row for row in group if row["arm"] == "oracle"]
        if (
            len(native) == len(oracle) == 2
            and all(map(qualifies, native))
            and all(row["status"] == "passed" for row in oracle)
        ):
            qualifying.append(case_id)
    arms = {}
    for arm in ("native", "oracle"):
        subset = [row for row in rows if row["arm"] == arm]
        arms[arm] = {
            "planned": 8,
            "passed": sum(row["status"] == "passed" for row in subset),
            "valid": sum(
                row["status"]
                in ("passed", "contract_failure", "public_failure", "compile_error")
                for row in subset
            ),
            "empty": sum(row["status"] == "empty_submission" for row in subset),
        }
    unresolved = sum(
        row["status"]
        in (
            "missing",
            "unscored",
            "tool_or_environment_error",
            "infrastructure_error",
            "incomplete_evidence",
        )
        for row in rows
    )
    coverage = {cases[case_id][0]["category"] == "C" for case_id in qualifying}
    return {
        "arms": arms,
        "qualifying_cases": qualifying,
        "unresolved_runs": unresolved,
        "recommend_stage_3": len(rows) == 16
        and len(qualifying) >= 3
        and coverage == {True, False}
        and arms["oracle"]["passed"] >= 7
        and unresolved == 0,
    }


def audit(
    root: Path,
    expected: str,
    *,
    solver_revision: str | None = None,
) -> dict[str, Any]:
    protocol = read_protocol(root, expected, solver_revision=solver_revision)
    target = root / "judge-bank"
    rows = []
    threads = set()
    receipts = set()
    for row in protocol["schedule"]:
        slot = Slot(**row)
        output = root / "trials" / slot.slug
        result = {
            **row,
            "category": protocol["cases"][slot.case]["category"],
            "status": "missing",
        }
        rows.append(result)
        if not (output / "run.json").is_file():
            continue
        run = _read_run(output, slot, protocol, expected)
        turn = run["turn"]
        thread = turn.get("thread")
        if thread is not None:
            if thread in threads:
                raise ValueError("two trials share one native session")
            threads.add(thread)
        result["runtime"] = turn
        if turn["status"] != "solved":
            result["status"] = turn["status"]
            continue
        if not (output / "score.json").is_file():
            result["status"] = "unscored"
            continue
        link = json.loads((output / "score.json").read_bytes())
        if (
            link["run_sha256"] != sha_file(output / "run.json")
            or link["judge_cli_sha256"] != sha_file(output / "judge-cli.json")
            or link["receipt"] in receipts
        ):
            raise ValueError("score link does not bind exactly one original trial")
        receipts.add(link["receipt"])
        trial = _bound_trial(
            target,
            slot,
            json.loads((output / "judge-cli.json").read_bytes()),
            link,
            protocol["bank_sha256"],
            run["candidate"]["patch_sha256"],
        )
        result["judge"] = asdict(trial.verdict)
        result["status"] = _evidence_status(result["judge"], run["candidate"]["empty"])
    return {"protocol_sha256": expected, "trials": rows, "decision": decision(rows)}
