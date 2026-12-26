"""Recompute the public Strata tables. Only the Python 3.11 standard library."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "experiments"
PIN = "cd9e8a51ea3480d3dcedfe0aa941d973680574d9ade9fd6bca9410ebedbbf64b"
FILES = (
    "calibration.csv",
    "trials.csv",
    "sol.csv",
    "charges.csv",
    "sources.json",
    "versions.json",
    "results.json",
)
ARMS = ("native", "oracle")
EVENTS = ("public_pass", "hidden_pass", "parent_fail", "leaf_fail")
FEE_CAP = 30_000_000_000
RESERVE = 1_048_576 * 2000 + 16_384 * 8000
SAMPLES = ("sol", "flash", "closed", "supplement", "diagnosis")
SCORED = {"passed", "contract_failure"}
ERROR = "tool_or_environment_error"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def csv_data(root, name):
    with (root / (name + ".csv")).open(encoding="ascii", newline="") as f:
        return list(csv.DictReader(f, strict=True))


def amounts(rows, fields):
    return {k: sum(int(r[k]) for r in rows) for k in fields}


def calibration(rows):
    roles = ["baseline", "wrong", "reference", "reference"]
    expected = [
        (str(i), k)
        for i in range(1, 5)
        for k in roles + (["upstream"] if i == 4 else [])
    ]
    require([(r["case"], r["role"]) for r in rows] == expected, "calibration matrix")
    for r in rows:
        require(
            int(r["public_pass"]) > 0
            and (int(r["leaf_fail"]) > 0) == (r["role"] != "reference"),
            "calibration controls",
        )
    return {
        "controls": dict(Counter(r["role"] for r in rows)),
        "events": amounts(rows, EVENTS),
    }


def summarize(rows):
    counts = Counter(r["status"] for r in rows)
    return {
        "scheduled": len(rows),
        "completed": len(rows) - counts[ERROR] - counts["missing"],
        "valid_nonempty": sum(counts[s] for s in SCORED),
        "passed": counts["passed"],
        "results": dict(counts),
        "requests": sum(int(r["requests"]) for r in rows),
        "events": amounts(rows, EVENTS),
    }


def series(name, rows):
    paired = defaultdict(dict)
    stable = Counter()
    sizes = Counter()
    layers = "ABBC" if name in ("sol", "flash") else "BCBC"
    start = 2 if name in ("supplement", "diagnosis") else 1
    require(
        [int(r["position"]) for r in rows] == list(range(start, 17)), "slot sequence"
    )
    for r in rows:
        i = int(r["position"]) - 1
        case = i % 8 // 2
        repeat = i // 8
        arm = ARMS[(i + case + repeat) % 2]
        require(
            (r["case"], r["layer"], r["repeat"], r["arm"])
            == (str(case + 1), layers[case], str(repeat + 1), arm),
            "unpaired or shifted assignment",
        )
        status = r["status"]
        require(
            status in SCORED | {ERROR, "empty_submission", "patch_rejected", "missing"},
            "unknown outcome",
        )
        tested = status in SCORED | {"empty_submission"}
        require(
            (int(r["public_pass"]) > 0) == tested
            and (int(r["leaf_fail"]) > 0) == (tested and status != "passed"),
            "test evidence mismatch",
        )
        paired[case, repeat][arm] = status
    for (case, _), pair in paired.items():
        if len(pair) != 2:
            result = "unpaired"
        else:
            n, o = (pair[k] for k in ARMS)
            if n not in SCORED or o not in SCORED:
                result = "incomparable"
            else:
                result = (
                    "both_pass"
                    if n == o == "passed"
                    else "neither_pass"
                    if n == o
                    else "oracle_only"
                    if o == "passed"
                    else "native_only"
                )
                if result == "oracle_only":
                    stable[case] += 1
        sizes[result] += 1
    qualifying = Counter(layers[k] for k, v in stable.items() if v == 2)
    arms = {arm: summarize([r for r in rows if r["arm"] == arm]) for arm in ARMS}
    comparable = sum(
        sizes[k] for k in ("both_pass", "neither_pass", "native_only", "oracle_only")
    )
    gate = (
        name in ("sol", "flash")
        and sum(qualifying.values()) >= 3
        and qualifying["A"] + qualifying["B"] > 0
        and qualifying["C"] > 0
        and arms["oracle"]["passed"] >= 7
        and not any(r["status"] in (ERROR, "missing") for r in rows)
    )
    return {
        "arms": arms,
        "layers": {
            layer: {
                a: summarize([r for r in rows if r["arm"] == a and r["layer"] == layer])
                for a in ARMS
            }
            for layer in sorted(set(layers))
        },
        "pairs": dict(sizes),
        "comparable_pairs": comparable,
        "both_arms_scheduled": len(paired) - sizes["unpaired"],
        "two_repeat_pattern": dict(qualifying),
        "full_design_gate": gate if start == 1 else None,
        "causes": dict(Counter(r["cause"] for r in rows if r["cause"] != "none")),
        "secondary": dict(
            Counter(r["secondary"] for r in rows if r["secondary"] != "none")
        ),
    }


def billing(rows, trials):
    totals = {}
    slot_counts = Counter()
    for account, segments in [
        ("1", ("probe_old", "flash")),
        ("2", ("probe_1", "probe_2", "probe_3", "closed", "supplement")),
    ]:
        running = peak = 0
        sums = defaultdict(Counter)
        for r in (r for r in rows if r["account"] == account):
            key = r["sample"]
            require(key in segments, "account mismatch")
            pos = int(r["position"])
            if not key.startswith("probe_"):
                slot_counts[key, pos] += 1
            else:
                require(pos == 0, "probe in formal schedule")
            peak = max(peak, running + RESERVE)
            require(peak <= FEE_CAP, "uncovered reservation")
            item = Counter(requests=1, compactions=int(r["kind"] == "compact"))
            if r["input"] == "":
                require(r["cached"] == r["output"] == "", "partial usage")
                item.update(unknown=1, held_nano=RESERVE)
                charge = RESERVE
            else:
                i, c, o = (int(r[k]) for k in ("input", "cached", "output"))
                require(0 <= c <= i <= 1_048_576 and 0 <= o <= 16_384, "invalid usage")
                charge = (i - c) * 2000 + c * 40 + o * 8000
                item.update(
                    measured=1, input=i, cached=c, output=o, estimated_nano=charge
                )
            require(charge == int(r["occupied_nano"]), "settlement mismatch")
            running += charge
            item.update(upper_nano=charge)
            for section in (key, "total", "preflight" if pos == 0 else "formal"):
                sums[section].update(item)
        require(all(sums[k]["requests"] for k in segments), "missing cost segment")
        totals[account] = {"peak_including_pending_nano": peak, "segments": dict(sums)}
    require(
        sum(x["segments"]["total"]["requests"] for x in totals.values()) == len(rows),
        "extra account",
    )
    require(
        slot_counts
        == Counter(
            {
                (r["sample"], int(r["position"])): int(r["requests"])
                for r in trials
                if r["sample"] in ("flash", "closed", "supplement")
            }
        ),
        "usage not bound to schedule",
    )
    return totals


def check_probe(sources, charges):
    """Bind the two archived chains to their one-based rows in the second ledger."""
    account = [r for r in charges if r["account"] == "2"]
    probe_rows = [n for n, row in enumerate(account, 1) if row["sample"] == "probe_3"]
    # In the frozen third attempt the two Go checks precede both long sessions.
    require(probe_rows == list(range(29, 72)), "probe batch boundaries")
    chains = sources["probe_3"]
    require(set(chains) == set(ARMS), "probe arms")
    used = set()
    for arm, first in zip(ARMS, (40, 56), strict=True):
        require(len(chains[arm]) == 1, "one compression per arm")
        chain = chains[arm][0]
        compact, resumed = chain["compact_ledger_row"], chain["resume_ledger_row"]
        require(
            chain["first_ledger_row"] == first
            and compact == first + 14
            and resumed == compact + 1
            and chain["compact"] == 15
            and chain["resumed"] == 16
            and compact not in used,
            "probe position mismatch",
        )
        used.add(compact)
        for n in range(first, resumed + 1):
            row = account[n - 1]
            require(
                row["position"] == "0"
                and row["sample"] == "probe_3"
                and row["input"]
                and row["kind"] == ("compact" if n == compact else "solve"),
                "probe request kind or metering",
            )
        require(
            int(account[compact - 1]["input"])
            == chain["compact_metered_input"]
            >= 112000
            and int(account[resumed - 1]["input"])
            == chain["resumed_metered_input"]
            > 0,
            "probe input mismatch",
        )
    require(
        used == {n for n in probe_rows if account[n - 1]["kind"] == "compact"},
        "unexpected compaction in final probe",
    )
    return len(used)


def compute(root):
    sources = json.loads((root / "sources.json").read_bytes())
    charges = csv_data(root, "charges")
    trials = csv_data(root, "trials")
    by_sample = {k: [r for r in trials if r["sample"] == k] for k in SAMPLES}
    require(sum(map(len, by_sample.values())) == len(trials), "extra sample")
    experiments = {k: series(k, v) for k, v in by_sample.items()}
    for old, new, replay in zip(
        by_sample["closed"][1:],
        by_sample["supplement"],
        by_sample["diagnosis"],
        strict=True,
    ):
        require(
            old["status"] == "missing" and int(replay["requests"]) == 0,
            "invalid supplement",
        )
        if new["status"] == "passed":
            require(
                replay["secondary"] == "control"
                and replay["status"] == "passed"
                and all(new[k] == replay[k] for k in EVENTS),
                "changed control",
            )
        else:
            require(
                new["status"] == "patch_rejected"
                and replay["secondary"] == "source_only",
                "diagnostic scope",
            )
    usage = csv_data(root, "sol")
    require([int(x["position"]) for x in usage] == list(range(1, 17)), "Sol schedule")
    for arm in ARMS:
        sample = [
            u for r, u in zip(by_sample["sol"], usage, strict=True) if r["arm"] == arm
        ]
        experiments["sol"]["arms"][arm]["tokens"] = amounts(
            sample, ("input", "cached", "output")
        )
    sel, sim = sources["selection"], sources["simulation"]
    retained = sum(b["retained"] for b in sel["blind"])
    require(
        retained == sum(x[0] for x in sel["layers"].values())
        and not sel["issued"]
        and sel["real_requests"] == 0
        and sim["mode"] == "offline_fixture",
        "selection boundary",
    )
    window = sel["supplement_window"]
    checked = (
        window["records"] - window["non_single_parent"] - window["parent_unavailable"]
    )
    require(
        checked == sum(window[k] for k in ("size", "shape", "other_scope", "ranked"))
        and window["ranked"] >= window["deep_review"] >= sel["blind"][1]["reviewed"],
        "selection window counts",
    )
    isolation = [case for group in sim["isolation"] for case in group]
    for group in sim["isolation"]:
        require(
            [check[4] for check in group if check[0] == "control"]
            == [False, False, True, True],
            "historical object-check coverage differs",
        )

    return {
        "calibration": calibration(csv_data(root, "calibration")),
        "experiments": experiments,
        "accounts": billing(charges, trials),
        "final_probe_resumed": check_probe(sources, charges),
        "selection": {
            "supplement_checked": checked,
            "supplement_ranked": window["ranked"],
            "reviewed": sum(b["reviewed"] for b in sel["blind"]),
            "retained": retained,
            "technical_go_runs": sum(sel["technical_go_runs"]),
            "formal_n": None,
            "real_requests": sel["real_requests"],
        },
        "offline_fixture": {
            "ledger_rows": sum(x[1] for x in sim["ledger"]),
            "positions": {p: n for p, _, n in sim["ledger"]},
            "adjudications": sim["adjudications"],
            "isolation_mock_calls": sum(x[1] for x in isolation),
            "positive": sum(row[:4] == ["control", 3, 1, True] for row in isolation),
            "cross_version_object_checks": sum(
                row[4] is True for row in isolation if row[0] == "control"
            ),
            "negative": sum(x[0] != "control" and x[1] < 3 for x in isolation),
        },
    }


def manifest(root):
    return "".join(
        f"{hashlib.sha256((root / p).read_bytes()).hexdigest()}  {p}\n" for p in FILES
    ).encode()


def verify(root=ROOT):
    require(
        all(
            (root / p).is_file() and not (root / p).is_symlink()
            for p in (*FILES, "SHA256SUMS")
        ),
        "missing or linked evidence",
    )
    index = (root / "SHA256SUMS").read_bytes()
    require(
        hashlib.sha256(index).hexdigest() == PIN and index == manifest(root),
        "data seal mismatch",
    )
    result = compute(root)
    require(
        result == json.loads((root / "results.json").read_bytes()),
        "published result mismatch",
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--public-code",
        action="store_true",
        help="also verify the public edition source files",
    )
    args = parser.parse_args()
    report = verify()
    if args.public_code:
        for path, digest in json.loads((ROOT / "versions.json").read_bytes())[
            "public_files"
        ].items():
            p = ROOT.parent / path
            require(
                p.resolve() == p
                and hashlib.sha256(p.read_bytes()).hexdigest() == digest,
                "public source mismatch",
            )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return
    print("P2.1 controls:", report["calibration"]["controls"])
    for name, stats in report["experiments"].items():
        rates = [
            f"{arm} {d['passed']}/{d['scheduled']}" for arm, d in stats["arms"].items()
        ]
        print(
            name,
            *rates,
            "comparable",
            stats["comparable_pairs"],
            "gate",
            stats["full_design_gate"],
        )
    for account, stats in report["accounts"].items():
        total = stats["segments"]["total"]
        print(
            "Flash",
            account,
            "requests",
            total["requests"],
            "unknown",
            total["unknown"],
            "upper CNY",
            f"{total['upper_nano'] / 1e9:.9f}",
        )
    print("P2.5 stopped before freeze", report["selection"])
    print("Simulation only", report["offline_fixture"])


if __name__ == "__main__":
    main()
