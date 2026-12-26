
import pytest

from eval.flash.budget import RESERVATION, BudgetExhausted
from eval.flash24.protocol import write_record
from eval.flash25.admission import scope_paths
from eval.flash25.design import SelectedCase, formal_schedule, preflight_schedule
from eval.flash25.execute import solve
from eval.flash25.inputs import ExactScope
from eval.flash25.journal import Batch, close, closure, state, trace
from eval.flash25.proposal import CaseInputs, Protocol
from eval.flash25.round import BoundLedger, initialize, locked_round, verify_binding
from eval.oracle.bank import Artifact, Toolchain

SHA = "a" * 64


def protocol(phase):
    selected = (
        tuple(
            SelectedCase(anonymous=f"Q{i:08x}", layer=layer)
            for i, layer in enumerate(("A", "B1", "B2", "C"), 1)
        )
        if phase == "formal" else ()
    )
    ordered = formal_schedule(selected) if selected else preflight_schedule()
    asset = Artifact(path="ignored", sha256=SHA)
    return Protocol(
        mode="offline", phase=phase, materials_sha256=SHA, design_sha256=SHA,
        selected=selected, schedule=ordered, runtime={}, client={}, execution={},
        cases=tuple(CaseInputs(
            case=key, snapshot=asset, toolchain=Toolchain(
                image=f"sha256:{SHA}",platform="linux/amd64",go_version="go1.26.2",
            ),
            native=asset,oracle=asset,scope=asset,
        ) for key in sorted({slot.case for slot in ordered})),
        control=(),preflight_clearance=SHA if selected else None,
    )


def test_one_ledger_consumes_all_unknown_usage_and_cannot_be_reinitialized(tmp_path):
    root = tmp_path / "round"
    binding = initialize(root)
    with locked_round(root,"offline",binding) as ledger:
        with pytest.raises(BlockingIOError), locked_round(root,"offline",binding):
            pytest.fail("a second writer acquired the global lock")
        for i in range(13):
            ledger.reserve(
                "preflight-01" if i < 4 else "formal-01",
                "preflight" if i < 4 else "formal", SHA,
            )
        assert ledger.totals()["total"]["upper_nano"] == 13 * RESERVATION
        with pytest.raises(BudgetExhausted):
            ledger.reserve("formal-02","formal",SHA)
    original = BoundLedger(root,"offline",binding,read_only=True).records()
    with pytest.raises(FileExistsError):
        initialize(root)
    assert BoundLedger(root,"offline",binding,read_only=True).records() == original
    old = root / "budget.sqlite3"
    old.rename(root / "retained.sqlite3")
    old.write_bytes((root / "retained.sqlite3").read_bytes())
    old.chmod(0o600)
    with pytest.raises(ValueError,match="replaced"):
        verify_binding(root,"offline",binding)


def test_unfinished_reserved_position_keeps_charge_but_no_dispatch(tmp_path):
    root = tmp_path / "round"
    binding = initialize(root)
    phase = root / "preflight"
    phase.mkdir(mode=0o700)
    with locked_round(root,"offline",binding) as ledger:
        batch = Batch(phase,protocol("preflight"),SHA,ledger)
        first = batch.protocol.schedule[0]
        ledger.reserve(first.key,"preflight",SHA)
        with pytest.raises(ValueError,match="prefix directories"):
            state(batch)
        batch.output(first).mkdir(mode=0o700,parents=True)
        write_record(batch.output(first)/"launch.json", {"scope": "fixture"})
        current=state(batch)
        counts, stop, limited = trace(batch,first,current)
        assert (counts["reservations"], counts["dispatches"], stop, limited) == (1,0,None,False)
        assert ledger.totals()["total"]["upper_nano"] == RESERVATION


def test_missing_closure_and_missing_clearance_both_refuse_before_authorize(tmp_path, monkeypatch):
    root = tmp_path / "round"
    binding = initialize(root)
    phase = root / "formal"
    phase.mkdir(mode=0o700)
    with locked_round(root,"offline",binding) as ledger:
        batch=Batch(phase,protocol("formal"),SHA,ledger)
        monkeypatch.setattr("eval.flash25.execute.read",lambda *_:batch.protocol)
        def fail(*_):
            pytest.fail("a blocked phase must not reach authorization or the provider")
        with pytest.raises(ValueError,match="authenticated evidence"):
            solve(batch,fail,authorize=fail)
        close(batch,state(batch),"review_closed")
        (phase/"solve-closed.json").rename(tmp_path/"preserved.json")
        with pytest.raises(ValueError,match="partial closure"):
            closure(batch,state(batch))
        with pytest.raises(ValueError,match="partial closure"):
            solve(batch,fail,authorize=fail)
        assert ledger.records() == []


def test_scope_requires_the_original_full_envelope_and_existing_file_clause():
    scope=ExactScope(b"Fictional",("src/main.go",)).scope
    assert scope_paths(scope)==("src/main.go",)
    with pytest.raises(ValueError,match="exact"):
        scope_paths(scope.replace(b"Do not rename,",b"Please rename,"))
    with pytest.raises(ValueError,match="exact"):
        scope_paths(scope+scope)


@pytest.mark.parametrize("phase", ("preflight", "formal"))
def test_official_protocol_requires_a_frozen_study_bank(phase):
    fields = protocol(phase).model_dump(mode="json") | {"mode": "official"}
    with pytest.raises(ValueError, match="independently verified study bank"):
        Protocol.model_validate(fields)
    valid = Protocol.model_validate(fields | {"study_bank_sha256": SHA})
    assert valid.study_bank_sha256 == SHA
    if phase == "formal":
        with pytest.raises(ValueError, match="formal input inventory"):
            Protocol.model_validate(fields | {"study_bank_sha256": "b" * 64})
