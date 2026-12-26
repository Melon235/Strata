"""Exercise the second-round boundary without an authenticated transport."""

from pathlib import Path

import pytest

from eval.flash import __main__ as cli
from eval.flash import round2
from eval.flash.budget import CAP, POLICY_SHA, RESERVATION, BudgetExhausted, Ledger


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Ledger]:
    original = tmp_path / "original"
    original.mkdir(mode=0o700)
    legacy = Ledger.initialize(original / "budget.sqlite3", POLICY_SHA)
    legacy.reserve("legacy", "formal", "original-digest")
    independent = tmp_path / "round2"
    monkeypatch.setattr(round2, "ARCHIVE_ROOT", original)
    monkeypatch.setattr(round2, "ROUND2_ROOT", independent)
    return independent, legacy


def test_round2_uses_one_ledger_for_preflight_and_subsequent_reservations(
    roots: tuple[Path, Ledger], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, legacy = roots
    original = legacy.path.read_bytes()
    round2.initialize_round2()
    assert not (root / "balance-start.json").exists()
    balance = root / "balance-start.json"
    balance.touch(mode=0o600)

    def synthetic_preflight(location: Path, attempt: str, ledger: Ledger) -> None:
        assert location == root and attempt == "synthetic" and not ledger.read_only
        ledger.reserve(attempt, "preflight", "offline-digest")

    monkeypatch.setattr(round2, "run_preflight", synthetic_preflight)
    round2.run_round2_preflight("synthetic")
    later = round2.open_round2(read_only=False)
    for index in range(CAP // RESERVATION - 1):
        later.reserve(f"subsequent-{index}", "formal", "offline-later-digest")
    with pytest.raises(BudgetExhausted):
        later.reserve("over-cap", "formal", "offline-over-cap")
    reopened = round2.open_round2()
    assert reopened.read_only
    assert reopened.totals()["preflight"]["unknown"] == 1
    assert (
        reopened.totals()["total"]["upper_nano"] == (CAP // RESERVATION) * RESERVATION
    )
    assert legacy.path.read_bytes() == original


def test_round2_refuses_reset_replacement_and_alias_to_legacy(
    roots: tuple[Path, Ledger], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, legacy = roots
    round2.initialize_round2()
    with pytest.raises(FileExistsError):
        round2.initialize_round2()
    ledger = round2.open_round2(read_only=False)
    ledger.reserve("synthetic", "preflight", "offline-digest")
    ledger.path.rename(root / "original-ledger.sqlite3")
    with pytest.raises(FileNotFoundError):
        round2.open_round2()
    with pytest.raises(FileExistsError):
        round2.initialize_round2()
    Ledger.initialize(ledger.path, round2.ROUND2_POLICY)
    with pytest.raises(ValueError, match="original binding"):
        round2.open_round2()

    alias = root.parent / "alias"
    alias.symlink_to(legacy.path.parent)
    monkeypatch.setattr(round2, "ROUND2_ROOT", alias)
    with pytest.raises(ValueError, match="fixed private directory"):
        round2.open_round2()
    with pytest.raises(ValueError, match="fixed private directory"):
        round2.initialize_round2()


def test_current_cli_cannot_start_legacy_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*args: object) -> None:
        pytest.fail("legacy preflight reached the round two runner")

    monkeypatch.setattr(cli, "run_round2_preflight", forbidden)
    with pytest.raises(SystemExit) as error:
        cli.main(["preflight", "legacy"])
    assert error.value.code == 2
