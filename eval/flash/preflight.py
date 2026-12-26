"""Run and recheck the second Flash round's unrelated synthetic admission cases."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

from eval.flash.budget import CAP, POLICY_SHA, RESERVATION, BudgetExhausted, Ledger
from eval.flash.evidence import (
    ATTEMPT,
    preflight_paths,
    usage_matches,
    verify_preflight,
)
from eval.flash.go_smoke import go_proof, read_sources, run_go_check
from eval.flash.protocol import (
    CREDENTIALS,
    PREFLIGHT_V2_RUNTIME_FILES,
    flash_control,
    frozen_client,
    rootfs_for,
    runtime_identity,
    verified_sol,
    verify_balance,
)
from eval.flash.provider import EFFORT, MODEL, OfficialResponses
from eval.flash.runner import inspect_turn, require_inactive_scope, run_native
from eval.flash.synthetic import (
    COMPACT_THRESHOLD,
    CONTEXT_WINDOW,
    HISTORY_PROGRAM,
    HISTORY_PROMPTS,
    HISTORY_REQUESTS,
    HISTORY_SECONDS,
    HISTORY_STEPS,
    HISTORY_TOOLCHAINS,
    SMOKE_REQUESTS,
    SMOKE_SECONDS,
)
from eval.oracle.workspace import make_solver_commit
from eval.pilot.preflight import (
    _SMOKE,
    SYNTHETIC_PROMPT,
    _attest_isolation,
    _run_isolation,
    load_events,
)
from eval.pilot.protocol import checksum
from eval.pilot.runtime import sha_file, write_json

_TURN_FILES = (
    "launch.json",
    "client.jsonl",
    "client-diagnostics.json",
    "process.json",
    "gateway.jsonl",
    "input.md",
)
_ISOLATION_FILES = (
    "isolation/client.jsonl",
    "isolation/local-control.log",
    "isolation/process.json",
)
_GO_FILES = {
    "smoke.py": _SMOKE,
    "go.mod": "module pilot.example/synthetic\n\ngo 1.19\n",
    "sum_test.go": (
        'package synthetic\nimport "testing"\n'
        'func TestSum(t *testing.T) { if Sum(2, 3) != 5 { t.Fatal("wrong sum") } }\n'
    ),
}
_BROKEN_SUM = "package synthetic\n\nfunc Sum(a, b int) int { return a - b }\n"
_SHA256 = re.compile(r"[0-9a-f]{64}")
PREFLIGHT_FORMAT = 2
# The unversioned P2.3 R1 witness recorded these frozen runtime digests.
_R1_RUNTIME = "07d2abc894906ea207b11af65dbe56bf770d4b290e2ca1a6c713be4fa31534d2"


def _toolchains(sol: dict[str, Any]) -> dict[str, dict[str, Any]]:
    toolchains = {
        case["toolchain"]["go_version"]: case["toolchain"]
        for case in sol["cases"].values()
    }
    if toolchains.keys() != set(HISTORY_TOOLCHAINS.values()):
        raise ValueError("synthetic admission requires both frozen Go environments")
    return toolchains


def _check_control(control: Path) -> None:
    config = tomllib.loads((control / "config.toml").read_text(encoding="utf-8"))
    if (
        config.get("model") != MODEL
        or config.get("model_reasoning_effort") != EFFORT
        or config.get("model_context_window") != CONTEXT_WINDOW
        or config.get("model_auto_compact_token_limit") != COMPACT_THRESHOLD
    ):
        raise ValueError(
            "synthetic probe must retain the frozen native model and threshold"
        )


def _check_prior_preflight(root: Path, sol: dict[str, Any], ledger: Ledger) -> None:
    versions = {case["toolchain"]["go_version"] for case in sol["cases"].values()}
    records = ledger.records()
    verify_preflight(root, versions, records, guard_dispatch=True)
    # Preflight becomes read-only as soon as the later phase starts.
    if (
        (root / "frozen").exists()
        or (root / "trials").exists()
        or any(row["phase"] == "formal" for row in records)
    ):
        raise ValueError("a round with formal work cannot start another preflight")
    verify_completed_attempts(root, sol, records)
    for trace, _ in preflight_paths(root, versions).values():
        output = trace.parent
        require_inactive_scope(output, confirm=True)
        require_inactive_scope(output / "go-check", confirm=True)
        isolation = output / "isolation"
        if isolation.exists() and not (isolation / "process.json").is_file():
            raise RuntimeError("prior isolation scope has no completed process record")
    if sum(row["charge"] for row in records) + RESERVATION > CAP:
        raise BudgetExhausted("a worst-case request would exceed CNY 30")


def _turn_proof(
    output: Path,
    slot: str,
    all_records: list[dict[str, Any]],
    prompt: bytes,
    max_requests: int,
    wall_seconds: int,
    *,
    legacy: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if (output / "input.md").read_bytes() != prompt:
        raise ValueError("saved synthetic input differs from its fixed case")
    launch = json.loads((output / "launch.json").read_bytes())
    prompt_sha = checksum(prompt)
    records = [row for row in all_records if row["slot"] == slot]
    turn = inspect_turn(output, records, prompt_sha, legacy=legacy)
    if (
        turn["status"] != "solved"
        or turn.get("caller_signal") is not None
        or turn.get("launcher_signal") is not None
        or turn.get("scope_stopped") is False
        or launch["wall_seconds"] != wall_seconds
        or not 1 <= len(records) <= max_requests
        or any(row["phase"] != "preflight" for row in records)
    ):
        raise ValueError("isolated synthetic tool/model preflight failed")
    return {
        "slot": slot,
        "prompt_sha256": prompt_sha,
        "turn": turn,
        "attachments": {name: sha_file(output / name) for name in _TURN_FILES},
    }, records


def _smoke_sources(work: Path) -> dict[str, bytes]:
    sources = read_sources(work, (*_GO_FILES, "sum.go"), allowed_directories=(".git",))
    if sources["sum.go"] == _BROKEN_SUM.encode() or any(
        sources[name] != value.encode() for name, value in _GO_FILES.items()
    ):
        raise ValueError(
            "synthetic Go smoke did not preserve the original test fixture"
        )
    return sources


def _smoke_proof(
    output: Path,
    slot: str,
    toolchain: dict[str, Any],
    records: list[dict[str, Any]],
    *,
    legacy: bool = False,
) -> dict[str, Any]:
    version = toolchain["go_version"]
    proof, _ = _turn_proof(
        output,
        slot,
        records,
        SYNTHETIC_PROMPT,
        SMOKE_REQUESTS,
        SMOKE_SECONDS,
        legacy=legacy,
    )
    commands = [event.get("item", {}) for event in load_events(output / "client.jsonl")]
    smoke = any(
        cmd.get("smoke")
        and cmd.get("go_version") == f"go version {version} linux/amd64"
        and cmd.get("exit_code") == 0
        for cmd in commands
    )
    go_test = any(cmd.get("go_test") and cmd.get("exit_code") == 0 for cmd in commands)
    if not smoke or not go_test:
        raise ValueError("synthetic Go smoke did not validate the local edit and tests")
    sources = _smoke_sources(output / "work")
    proof.update(
        smoke=smoke,
        go_test=go_test,
        blocked_connect_errno=_attest_isolation(output / "isolation", version),
        positive_controls=2,
    )
    proof["attachments"].update(
        {name: sha_file(output / name) for name in _ISOLATION_FILES}
        | {f"work/{name}": checksum(data) for name, data in sources.items()}
    )
    if not legacy:
        proof["independent_go"], files = go_proof(
            output / "go-check", sources, toolchain
        )
        proof["attachments"].update(
            {f"go-check/{name}": sha for name, sha in files.items()}
        )
    return proof


def _history_proof(
    output: Path,
    slot: str,
    arm: str,
    records: list[dict[str, Any]],
    *,
    legacy: bool = False,
) -> dict[str, Any]:
    proof, batch = _turn_proof(
        output,
        slot,
        records,
        HISTORY_PROMPTS[arm],
        HISTORY_REQUESTS,
        HISTORY_SECONDS,
        legacy=legacy,
    )
    program = read_sources(output / "work", ("history.py",))["history.py"]
    if program != HISTORY_PROGRAM.encode():
        raise ValueError("synthetic history generator differs from its fixed input")
    proof["attachments"]["work/history.py"] = checksum(program)
    events = load_events(output / "gateway.jsonl")
    dispatches = [event for event in events if event["event"] == "dispatch"]
    terminals = [event for event in events if event["event"] == "terminal"]
    active_summary = None
    for record, dispatch, terminal in zip(batch, dispatches, terminals, strict=True):
        stages = dispatch.get("history_stages")
        if (
            not isinstance(stages, list)
            or any(
                type(stage) is not int or not 1 <= stage <= HISTORY_STEPS
                for stage in stages
            )
            or stages != sorted(set(stages))
            or not usage_matches(terminal.get("usage"), record)
            or dispatch.get("recap_sha256") != active_summary
        ):
            raise ValueError("synthetic history or metering does not match its request")
        summary = terminal.get("summary_sha256")
        if record["request_kind"] == "compact":
            if not isinstance(summary, str) or _SHA256.fullmatch(summary) is None:
                raise ValueError("a completed compaction has no delivered summary hash")
            active_summary = summary
        elif summary is not None:
            raise ValueError("a tool-enabled request cannot attest compaction")

    chains = []
    for i in range(1, len(batch) - 1):
        before, compact, resumed = batch[i - 1 : i + 2]
        if [row["request_kind"] for row in (before, compact, resumed)] != [
            "solve",
            "compact",
            "solve",
        ]:
            continue
        previous_total = before["input_tokens"] + before["output_tokens"]
        prior_stages = dispatches[i]["history_stages"]
        if (
            len(prior_stages) < 2
            or max(previous_total, compact["input_tokens"]) < COMPACT_THRESHOLD
        ):
            continue
        chains.append(
            {
                "solve": before["ordinal"],
                "compact": compact["ordinal"],
                "resumed": resumed["ordinal"],
                "previous_metered_total": previous_total,
                "compact_metered_input": compact["input_tokens"],
                "synthetic_history_stages": prior_stages,
                "summary_sha256": terminals[i]["summary_sha256"],
            }
        )
    if not chains:
        raise ValueError(
            "synthetic preflight has no metered compaction and continuation"
        )
    proof.update(arm=arm, go_version=HISTORY_TOOLCHAINS[arm], chains=chains)
    return proof


def _verification(
    directory: Path,
    attempt: str,
    sol: dict[str, Any],
    records: list[dict[str, Any]],
    *,
    legacy: bool = False,
    runtime: dict[str, str] | None = None,
) -> dict[str, Any]:
    control = directory / "control"
    _check_control(control)
    return {
        **({} if legacy else {"format": PREFLIGHT_FORMAT}),
        "model": MODEL,
        "effort": EFFORT,
        "policy_sha256": POLICY_SHA,
        "runtime": runtime_identity() if runtime is None else runtime,
        "client": sol["client"],
        "proof": {
            version: _smoke_proof(
                directory / version,
                f"preflight-{attempt}-{version}",
                toolchain,
                records,
                legacy=legacy,
            )
            for version, toolchain in sorted(_toolchains(sol).items())
        },
        "reliability": {
            arm: _history_proof(
                directory / f"{arm}-history",
                f"preflight-{attempt}-{arm}-history",
                arm,
                records,
                legacy=legacy,
            )
            for arm in HISTORY_PROMPTS
        },
        "control": {path.name: sha_file(path) for path in sorted(control.iterdir())},
    }


def _verify_saved_witness(
    directory: Path, sol: dict[str, Any], records: list[dict[str, Any]]
) -> dict[str, Any]:
    attempt = directory.name
    if ATTEMPT.fullmatch(attempt) is None:
        raise ValueError("invalid synthetic preflight label")
    saved = directory / "verification.json"
    if directory.is_symlink() or saved.is_symlink():
        raise ValueError("completed preflight uses an unexpected evidence alias")
    witness = json.loads(saved.read_bytes())
    runtime = witness["runtime"]
    legacy = "format" not in witness
    if (
        not isinstance(runtime, dict)
        or not runtime
        or any(
            not isinstance(digest, str) or not _SHA256.fullmatch(digest)
            for digest in runtime.values()
        )
        or (
            legacy
            and checksum(json.dumps(runtime, sort_keys=True).encode()) != _R1_RUNTIME
        )
        or (
            not legacy
            and (
                type(witness["format"]) is not int
                or witness["format"] != PREFLIGHT_FORMAT
                or runtime.keys() != PREFLIGHT_V2_RUNTIME_FILES
            )
        )
    ):
        raise ValueError("unsupported completed preflight evidence version")
    expected = _verification(
        directory, attempt, sol, records, legacy=legacy, runtime=runtime
    )
    if json.dumps(witness, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError(
            "the synthetic reliability witness differs from its raw evidence"
        )
    return witness


def verify_completed_attempts(
    root: Path, sol: dict[str, Any], records: list[dict[str, Any]]
) -> None:
    for directory in sorted((root / "preflight").glob("*")):
        saved = directory / "verification.json"
        if saved.exists() or saved.is_symlink():
            _verify_saved_witness(directory, sol, records)


def verify_preflight_attempt(
    root: Path, attempt: str, ledger: Ledger
) -> dict[str, Any]:
    if ATTEMPT.fullmatch(attempt) is None:
        raise ValueError("invalid synthetic preflight label")
    sol = verified_sol(inputs=False)
    records = ledger.records()
    verify_preflight(root, set(_toolchains(sol)), records)
    return _verify_saved_witness(root / "preflight" / attempt, sol, records)


def run_preflight(root: Path, name: str, ledger: Ledger) -> dict[str, Any]:
    if ATTEMPT.fullmatch(name) is None:
        raise ValueError("use an unused lowercase synthetic attempt label")
    verify_balance(root)
    sol = verified_sol(inputs=False)
    versions = {case["toolchain"]["go_version"] for case in sol["cases"].values()}
    _check_prior_preflight(root, sol, ledger)
    toolchains = _toolchains(sol)
    client = frozen_client(sol)
    directory = root / "preflight" / name
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    control = directory / "control"
    flash_control(control)
    _check_control(control)
    for version, toolchain in sorted(toolchains.items()):
        output = directory / version
        output.mkdir(mode=0o700)
        _run_isolation(
            client, rootfs_for(toolchain), control, output / "isolation", version
        )
    transport = OfficialResponses(CREDENTIALS)
    cases = [
        (version, version, SYNTHETIC_PROMPT, SMOKE_REQUESTS, SMOKE_SECONDS)
        for version in sorted(toolchains)
    ] + [
        (
            f"{arm}-history",
            HISTORY_TOOLCHAINS[arm],
            prompt,
            HISTORY_REQUESTS,
            HISTORY_SECONDS,
        )
        for arm, prompt in HISTORY_PROMPTS.items()
    ]
    for case, version, prompt, max_requests, wall_seconds in cases:
        _check_prior_preflight(root, sol, ledger)
        output = directory / case
        output.mkdir(mode=0o700, exist_ok=case == version)
        work = output / "work"
        work.mkdir(mode=0o700)
        if case == version:
            for filename, source in (_GO_FILES | {"sum.go": _BROKEN_SUM}).items():
                (work / filename).write_text(source, encoding="utf-8")
        else:
            (work / "history.py").write_text(HISTORY_PROGRAM, encoding="utf-8")
        make_solver_commit(work)
        (output / "input.md").write_bytes(prompt)
        slot = f"preflight-{name}-{case}"
        rootfs = rootfs_for(toolchains[version])
        pause = run_native(
            client,
            rootfs,
            control,
            work,
            output,
            prompt,
            transport,
            ledger,
            slot,
            "preflight",
            wall_seconds=wall_seconds,
            request_limit=max_requests,
            attest_history=case != version,
        )
        records = ledger.records()
        verify_preflight(root, versions, records, guard_dispatch=True)
        require_inactive_scope(output, confirm=True)
        if pause:
            raise ValueError("an interrupted synthetic scope cannot qualify the round")
        if case == version:
            run_go_check(
                client,
                rootfs,
                output / "go-check",
                _smoke_sources(work),
                toolchains[version],
            )
            proof = _smoke_proof(output, slot, toolchains[version], records)
        else:
            proof = _history_proof(output, slot, case.removesuffix("-history"), records)
        write_json(output / "witness.json", proof)
        print(
            json.dumps(
                {
                    "synthetic": case,
                    "status": proof["turn"]["status"],
                    "requests": proof["turn"]["requests"],
                    "chains": len(proof.get("chains", [])),
                    "all_upper_nano_cny": sum(row["charge"] for row in records),
                }
            ),
            flush=True,
        )
    witness = _verification(directory, name, sol, ledger.records())
    pending = directory / "verification.pending.json"
    write_json(pending, witness)
    pending.replace(directory / "verification.json")
    return witness
