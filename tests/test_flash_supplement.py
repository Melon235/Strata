"""Offline continuation, custody and stop checks for the supplemental entry."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_flash24 import _cases, _failed_process, _profile

from eval.flash.budget import (
    OUTPUT_LIMIT,
    POLICY_SHA,
    RESERVATION,
    BudgetExhausted,
    Ledger,
    RequestKind,
    Usage,
)
from eval.flash.provider import EFFORT, MODEL
from eval.flash.transport import TOOLS
from eval.flash24 import protocol as prior
from eval.flash24.bank import CASE_IDS, Materials
from eval.flash_supplement import __main__ as command
from eval.flash_supplement import protocol, runner
from eval.flash_supplement.ledger import BASE_COUNT, NAMESPACE, SLOTS, SupplementLedger
from eval.oracle.__main__ import _single_job
from eval.oracle.workspace import make_solver_commit
from eval.pilot.protocol import checksum

ID = "a" * 64


def original_ledger(path: Path, *, unknown: int = 0) -> Ledger:
    ledger = Ledger.initialize(path, POLICY_SHA)
    for i in range(BASE_COUNT):
        name, phase = (
            ("synthetic-preflight", "preflight")
            if i < 71
            else (prior.SLOTS[0].slug, "formal")
        )
        identifier, _ = ledger.reserve(name, phase, ID)
        usage = Usage(10, 0, 10, True) if i < BASE_COUNT - unknown else None
        ledger.finish(identifier, 200, "response.completed", usage, MODEL)
    return ledger


@pytest.fixture
def fake_run(tmp_path: Path) -> protocol.Run:
    tmp_path.chmod(0o700)
    ledger = original_ledger(tmp_path / "budget.sqlite3")
    pool = SupplementLedger(
        ledger, expected_prefix=checksum(prior.canonical(ledger.records()))
    )
    origin = tmp_path / "frozen"
    side = tmp_path / protocol.FOLDER
    contents = {
        **{
            slot.input_path: f"Synthetic input for {slot.case}-{slot.arm}.".encode()
            for slot in prior.SLOTS
        },
        **{f"control/{name}": b"synthetic control" for name in prior.CONTROL},
        "preflight.json": b"{}\n",
    }
    for path, content in contents.items():
        file = origin / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
    old = prior.Protocol(
        format="strata-p24-run-1",
        purpose="rehearsal",
        bank_path=str(tmp_path),
        blind_path=str(tmp_path),
        profile=_profile(),
        round_sha256=ID,
        admission={},
        runtime={},
        entry_sources={},
        execution=prior.execution(),
        client={},
        schedule=tuple(asdict(slot) for slot in prior.SLOTS),
        start_heads=dict.fromkeys(CASE_IDS, "7" * 40),
        attachments={path: checksum(body) for path, body in contents.items()},
    )
    base = protocol.Original(
        tmp_path,
        old,
        Materials(version=2, cases=tuple(_cases())),
        {},
        {"fixture": True},
    )
    side.mkdir(mode=0o700)
    digest = protocol.propose(base, pool, side / "frozen")
    freeze = protocol.read_protocol(base, side / "frozen", digest)
    return protocol.Run(base, pool, digest, freeze)


def test_slot_namespace_never_touches_original_and_charges_full_ledger(
    tmp_path: Path,
) -> None:
    base = original_ledger(tmp_path / "budget.sqlite3", unknown=12)
    rows = base.records()
    ledger = SupplementLedger(base, expected_prefix=checksum(prior.canonical(rows)))
    with pytest.raises(ValueError, match="originally unused"):
        ledger.reserve(prior.SLOTS[0].slug, "formal", ID)
    with pytest.raises(ValueError, match="cannot be settled"):
        ledger.cancel_unsent(rows[-1]["id"])
    row, index = ledger.reserve(SLOTS[0].slug, "formal", ID, request_kind="compact")
    assert index == 1 and ledger.raw_records()[-1]["slot"] == NAMESPACE + SLOTS[0].slug
    assert ledger.records()[-1]["slot"] == SLOTS[0].slug
    with pytest.raises(BudgetExhausted, match="exceed CNY 30"):
        ledger.reserve(SLOTS[1].slug, "formal", ID)
    ledger.finish(row, 200, "response.completed", Usage(10, 0, 10, True), MODEL)
    row, _ = ledger.reserve(SLOTS[1].slug, "formal", ID)
    ledger.cancel_unsent(row)
    with pytest.raises(ValueError, match="earlier slot"):
        ledger.reserve(SLOTS[0].slug, "formal", ID)
    assert base.records()[:BASE_COUNT] == rows


@pytest.mark.parametrize(
    "tamper", ["original", "old-label", "unplanned", "out-of-order"]
)
def test_invalid_ledger_stops_before_authentication(
    fake_run: protocol.Run, tamper: str
) -> None:
    sqlite = Ledger(fake_run.ledger.path, fake_run.ledger.policy)
    if tamper == "original":
        with sqlite3.connect(sqlite.path) as connection:
            connection.execute("UPDATE requests SET digest=? WHERE id=1", ("f" * 64,))
    elif tamper == "old-label":
        sqlite.reserve(prior.SLOTS[0].slug, "formal", ID)
    elif tamper == "unplanned":
        sqlite.reserve(NAMESPACE + "new-test", "formal", ID)
    else:
        sqlite.reserve(NAMESPACE + SLOTS[1].slug, "formal", ID)
        sqlite.reserve(NAMESPACE + SLOTS[0].slug, "formal", ID)
    gate, provider = Mock(), Mock()
    with pytest.raises(ValueError, match="prefix|schedule"):
        runner.solve(fake_run, provider, gate)
    gate.assert_not_called()
    provider.assert_not_called()


def test_supplement_approval_is_version_and_service_specific(
    fake_run: protocol.Run,
) -> None:
    launch = fake_run.root / "launch"
    launch.mkdir(mode=0o700)
    approved = {
        "protocol_sha256": fake_run.digest,
        "unit": "strata-flash-round2-p24-supplement-test.service",
    }
    for document in ("bank-review", "entry-review"):
        file = launch / (document + ".md")
        file.write_text(document + " fixture only\n")
        file.chmod(0o600)
        approved[document.replace("-", "_")] = {
            "path": file.name,
            "sha256": checksum(file.read_bytes()),
        }
    path = launch / "approval.json"
    path.write_bytes(prior.canonical(approved) + b"\n")
    path.chmod(0o600)
    value = checksum(path.read_bytes())
    assert (
        protocol.approval(fake_run.root, fake_run.digest, value).unit
        == approved["unit"]
    )
    with pytest.raises(ValueError, match="separately supplied"):
        protocol.approval(fake_run.root, fake_run.digest, ID)
    approved["unit"] = "strata-flash-round2-p24-formal.service"
    path.write_bytes(prior.canonical(approved) + b"\n")
    with pytest.raises(ValueError, match="independent supplemental"):
        protocol.approval(fake_run.root, fake_run.digest, checksum(path.read_bytes()))
    alias = fake_run.original.root / "unapproved-alias"
    alias.symlink_to(fake_run.root)
    with pytest.raises(ValueError, match="original path"):
        protocol.approval(alias, fake_run.digest, value)


def test_proposal_rejects_first_slot_attachment_drift_and_source_drift(
    fake_run: protocol.Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = fake_run.root / "frozen"
    original = (directory / "protocol.json").read_bytes()
    record = json.loads(original)
    record["schedule"].insert(0, asdict(prior.SLOTS[0]))
    tampered = prior.canonical(record) + b"\n"
    (directory / "protocol.json").write_bytes(tampered)
    with pytest.raises(ValueError, match="schedule"):
        protocol.read_protocol(fake_run.original, directory, checksum(tampered))
    (directory / "protocol.json").write_bytes(original)
    path = directory / SLOTS[0].input_path
    content = path.read_bytes()
    path.write_bytes(content + b" ")
    with pytest.raises(ValueError, match="input or control bytes"):
        protocol.read_protocol(fake_run.original, directory, fake_run.digest)
    path.write_bytes(content)
    monkeypatch.setattr(protocol, "entry_sources", lambda: {"changed.py": ID})
    with pytest.raises(ValueError, match="sources"):
        protocol.read_protocol(fake_run.original, directory, fake_run.digest)


def test_pause_requires_hash_before_next_only_and_terminal_score(
    fake_run: protocol.Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, subsequent = SLOTS[:2]
    unfinished = fake_run.root / "trials" / first.slug
    unfinished.mkdir(parents=True)
    gate, provider = Mock(), Mock()
    paused = runner.solve(fake_run, provider, gate)
    assert paused["state"] == "paused" and paused["started"] == 1
    assert runner.solve(fake_run, provider, gate) == paused
    saved = {
        name: (unfinished / name).read_bytes()
        for name in ("run.json", "pause.json", "projection-seal.json")
    }
    with pytest.raises(ValueError, match="before judge access"):
        runner.score(fake_run)
    with pytest.raises(ValueError, match="acknowledge"):
        runner.solve(fake_run, provider, gate, resume=ID)
    assert gate.call_count == provider.call_count == 0

    fixture = fake_run.root / "fixture"
    fixture.mkdir()
    (fixture / "decision.go").write_text("package fixture\n")
    make_solver_commit(fixture)
    old = fake_run.original.protocol.model_copy(
        update={"start_heads": dict.fromkeys(CASE_IDS, prior.clean_head(fixture))}
    )
    run = replace(fake_run, original=replace(fake_run.original, protocol=old))
    monkeypatch.setattr(
        runner,
        "_export",
        lambda _root, _case, output: shutil.copytree(fixture, output / "source"),
    )
    monkeypatch.setattr(runner, "frozen_client", lambda _: object())
    monkeypatch.setattr(runner, "rootfs_for", lambda _: Path("/synthetic"))

    def reject(
        _client,
        _rootfs,
        _control,
        _work,
        output,
        _prompt,
        _provider,
        _ledger,
        slug,
        _phase,
    ):
        assert slug == subsequent.slug
        (output / "gateway.jsonl").write_text(
            '{"event":"local_rejection","reason":"prior_context"}\n'
        )
        _failed_process(output, subsequent)
        return False

    monkeypatch.setattr(runner, "run_native", reject)
    final = runner.solve(run, provider, gate, resume=paused["acknowledge"])
    assert final == {"state": "closed", "reason": "request_contract", "started": 2}
    assert runner.solve(run, provider, gate) == final
    assert gate.call_count == provider.call_count == 1
    assert len(run.ledger.raw_records()) == BASE_COUNT
    assert all((unfinished / name).read_bytes() == body for name, body in saved.items())
    score = runner.score(run)
    assert score == runner.audit(run)
    assert [row["order"] for row in score["trials"]] == list(range(2, 17))
    assert score["summary"]["arms"]["native"]["planned"] == 7
    assert score["summary"]["arms"]["oracle"]["planned"] == 8
    assert (
        score["summary"]["pair_denominator"] == 7
        and len(score["summary"]["unpaired"]) == 1
    )
    (unfinished / "native-projection.jsonl").write_text(
        '{"event":"projected","running":1}\n'
    )
    with pytest.raises(ValueError, match="projection evidence"):
        runner.audit(run)


@pytest.mark.parametrize(
    ("damage", "error"),
    [
        ("missing-closure", "must both be present"),
        ("missing-intent", "must both be present"),
        ("wrong-intent", "differs from its intent"),
        ("score-complete.json", "scoring artifacts require"),
        ("judge-bank", "scoring artifacts require"),
        ("score.json", "scoring artifacts require"),
        ("judge-cli.json", "scoring artifacts require"),
    ],
)
def test_terminal_artifact_loss_rejects_resume_before_approval_or_provider(
    fake_run: protocol.Run, monkeypatch: pytest.MonkeyPatch, damage: str, error: str
) -> None:
    output = fake_run.root / "trials" / SLOTS[0].slug
    output.mkdir(parents=True)
    gate, provider = Mock(), Mock()
    pause = runner.solve(fake_run, provider, gate)["acknowledge"]
    assert runner.close_paused(fake_run, pause)["reason"] == "operator_closed"
    assert runner.score(fake_run) == runner.audit(fake_run)
    closed = fake_run.root / protocol.SOLVE_CLOSED
    intent = fake_run.root / protocol.CLOSE_INTENT
    if damage == "missing-closure":
        closed.rename(fake_run.root / "archived-closure")
    elif damage == "missing-intent":
        intent.unlink()
    elif damage == "wrong-intent":
        intent.write_text("{}\n")
    else:
        closed.unlink()
        intent.unlink()
        if damage != "score-complete.json":
            (fake_run.root / "score-complete.json").unlink()
            if damage == "judge-bank":
                (fake_run.root / damage).mkdir()
            else:
                (output / damage).symlink_to(output / "missing-artifact")

    rows = fake_run.ledger.raw_records()
    with pytest.raises(ValueError, match=error):
        runner.solve(fake_run, provider, gate, resume=pause)
    with pytest.raises(ValueError, match=error):
        runner.close_paused(fake_run, pause)
    with pytest.raises(ValueError, match=error):
        runner.audit(fake_run)
    gate.assert_not_called()
    provider.assert_not_called()
    approve, balance, official = Mock(), Mock(), Mock()
    monkeypatch.setattr(command, "ROUND2_ROOT", fake_run.original.root)
    monkeypatch.setattr(command, "open_run", lambda *args, **kwargs: fake_run)
    monkeypatch.setattr(command, "approval", approve)
    monkeypatch.setattr(command, "live_balance", balance)
    monkeypatch.setattr(command, "OfficialResponses", official)
    saved_umask = os.umask(0o077)
    try:
        with pytest.raises(ValueError, match=error):
            command.main(
                [
                    "solve",
                    fake_run.digest,
                    "--approval-sha",
                    ID,
                    "--balance-sha",
                    ID,
                    "--resume",
                    pause,
                ]
            )
    finally:
        os.umask(saved_umask)
    approve.assert_not_called()
    balance.assert_not_called()
    official.assert_not_called()
    assert fake_run.ledger.raw_records() == rows
    assert list(output.parent.iterdir()) == [output]


def test_interrupted_close_leaves_intent_that_blocks_resume(
    fake_run: protocol.Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    (fake_run.root / "trials" / SLOTS[0].slug).mkdir(parents=True)
    gate, provider = Mock(), Mock()
    pause = runner.solve(fake_run, provider, gate)["acknowledge"]

    def drop_write(path: Path, _: bytes) -> None:
        assert path.name == protocol.SOLVE_CLOSED
        raise OSError("synthetic interruption after intent")

    monkeypatch.setattr(runner, "write_new", drop_write)
    with pytest.raises(OSError, match="interruption after intent"):
        runner.close_paused(fake_run, pause)
    assert (fake_run.root / protocol.CLOSE_INTENT).is_file()
    assert not (fake_run.root / protocol.SOLVE_CLOSED).exists()
    with pytest.raises(ValueError, match="must both be present"):
        runner.solve(fake_run, provider, gate, resume=pause)
    gate.assert_not_called()
    provider.assert_not_called()
    assert len(fake_run.ledger.raw_records()) == BASE_COUNT


def _dispatch(
    run: protocol.Run, kind: RequestKind, *, recap: str | None = None
) -> dict[str, object]:
    slot = SLOTS[0]
    identifier, ordinal = run.ledger.reserve(slot.slug, "formal", ID, request_kind=kind)
    return {
        "event": "dispatch",
        "request": ordinal,
        "reservation": identifier,
        "sha256": ID,
        "prompt_sha256": run.protocol.attachments[slot.input_path],
        "model": MODEL,
        "effort": EFFORT,
        "max_output_tokens": OUTPUT_LIMIT,
        "tools": [] if kind == "compact" else list(TOOLS),
        **({"request_kind": kind} if kind == "compact" else {}),
        **({"recap_sha256": recap} if recap is not None else {}),
    }


def _finish(
    run: protocol.Run, event: dict[str, object], *, summary: str | None = None
) -> list[dict[str, object]]:
    reservation, ordinal = event["reservation"], event["request"]
    assert isinstance(reservation, int)
    run.ledger.finish(
        reservation, 200, "response.completed", Usage(100, 0, 10, True), MODEL
    )
    return [
        event,
        {"event": "http", "request": ordinal, "status": 200},
        {
            "event": "terminal",
            "request": ordinal,
            "outcome": "response.completed",
            "model": MODEL,
            "metered": True,
            **({"summary_sha256": summary} if summary is not None else {}),
        },
    ]


def _close_trace(run: protocol.Run, events: list[dict[str, object]]) -> None:
    slot = SLOTS[0]
    output = run.root / "trials" / slot.slug
    output.mkdir(parents=True)
    _failed_process(output, slot)
    (output / "gateway.jsonl").write_bytes(
        b"".join(prior.canonical(event) + b"\n" for event in events)
    )
    gate, provider = Mock(), Mock()
    paused = runner.solve(run, provider, gate)
    assert paused["state"] == "paused"
    assert (
        runner.close_paused(run, paused["acknowledge"])["reason"] == "operator_closed"
    )
    gate.assert_not_called()
    provider.assert_not_called()


@pytest.mark.parametrize("state", ["cancelled", "reserved", "dispatched"])
def test_interrupted_compaction_counts_only_evidenced_dispatches(
    fake_run: protocol.Run, state: str
) -> None:
    events = _finish(fake_run, _dispatch(fake_run, "solve"))
    compact = _dispatch(fake_run, "compact")
    row_id = compact["reservation"]
    assert isinstance(row_id, int)
    if state == "cancelled":
        fake_run.ledger.cancel_unsent(row_id)
        cancellation = {
            key: compact[key]
            for key in (
                "request",
                "reservation",
                "sha256",
                "prompt_sha256",
                "request_kind",
            )
        }
        events.append(
            cancellation
            | {"event": "local_cancellation", "reason": "caller_interrupted"}
        )
    elif state == "dispatched":
        events.append(compact)
    _close_trace(fake_run, events)
    result = runner.score(fake_run)
    assert result == runner.audit(fake_run)
    totals = result["supplemental_billing"]
    for evidence in (result["trials"][0]["trace"], totals):
        assert evidence["compact_reservations"] == 1
        assert evidence["compact_dispatches"] == int(state == "dispatched")
        assert (
            evidence["compact_summaries_delivered"]
            == evidence["compact_continuation_dispatches"]
            == 0
        )
        assert evidence["cancelled_unsent"] == int(state == "cancelled")
        assert evidence["unknown"] == int(state != "cancelled")
        assert evidence["dispatches"] == 1 + int(state == "dispatched")
    first, last = fake_run.ledger.raw_records()[BASE_COUNT:]
    assert last["charge"] == (0 if state == "cancelled" else RESERVATION)
    assert totals["upper_nano_cny"] == first["charge"] + last["charge"]


@pytest.mark.parametrize(
    "fault", [None, "missing-summary", "wrong-recap", "wrong-reservation"]
)
def test_compaction_proof_binds_summary_and_first_solve_to_each_dispatch(
    fake_run: protocol.Run, fault: str | None
) -> None:
    first_recap, second_recap = "b" * 64, "c" * 64
    events = _finish(fake_run, _dispatch(fake_run, "solve"))
    events.extend(
        _finish(fake_run, _dispatch(fake_run, "compact"), summary=first_recap)
    )
    first_summary = events[-1]
    first_solve_after = _dispatch(fake_run, "solve", recap=first_recap)
    events.extend(_finish(fake_run, first_solve_after))
    events.extend(_finish(fake_run, _dispatch(fake_run, "solve", recap=first_recap)))
    second_compact = _dispatch(fake_run, "compact", recap=first_recap)
    events.extend(_finish(fake_run, second_compact, summary=second_recap))
    events.extend(_finish(fake_run, _dispatch(fake_run, "solve", recap=second_recap)))
    _close_trace(fake_run, events)
    if fault == "missing-summary":
        del first_summary["summary_sha256"]
    elif fault == "wrong-reservation":
        second_compact["reservation"] = first_solve_after["reservation"]
    elif fault == "wrong-recap":
        first_solve_after["recap_sha256"] = second_recap
    if fault:
        path = fake_run.root / "trials" / SLOTS[0].slug / "gateway.jsonl"
        path.write_bytes(b"".join(prior.canonical(event) + b"\n" for event in events))
        with pytest.raises(
            ValueError, match="delivered summary|recap differs|gateway evidence differs"
        ):
            runner.score(fake_run)
        assert not (fake_run.root / "score-complete.json").exists()
    else:
        result = runner.score(fake_run)
        assert result == runner.audit(fake_run)
        for evidence in (result["trials"][0]["trace"], result["supplemental_billing"]):
            assert all(evidence[field] == 2 for field in runner._COMPACT_METRICS)
            assert evidence["dispatches"] == evidence["terminals"] == 6


def test_global_job_lock_and_nonprefix_trial_block_start(
    fake_run: protocol.Run,
) -> None:
    root = fake_run.original.root
    with _single_job(root), pytest.raises(BlockingIOError), _single_job(root):
        raise AssertionError("the original lock should be exclusive")
    (fake_run.root / "trials" / SLOTS[1].slug).mkdir(parents=True)
    gate, provider = Mock(), Mock()
    with pytest.raises(ValueError, match="intact prefix"):
        runner.solve(fake_run, provider, gate)
    gate.assert_not_called()
    provider.assert_not_called()
