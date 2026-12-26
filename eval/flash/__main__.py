"""Operate only the authorized Strata Flash replay and its singleton ledger."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Sequence

from eval.flash.budget import POLICY_SHA, Ledger
from eval.flash.protocol import ROOT
from eval.flash.replay import audit, verify_evidence
from eval.flash.round2 import (
    initialize_round2,
    open_round2,
    run_round2_preflight,
    verify_round2_preflight,
)
from eval.oracle.bank import private_root


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("audit").add_argument("protocol_sha256")
    evidence = actions.add_parser("verify-evidence")
    evidence.add_argument("protocol_sha256")
    evidence.add_argument(
        "--archived", action="store_true", help="verify the 49c94a3 freeze"
    )
    actions.add_parser("status")
    actions.add_parser("round2-init")
    actions.add_parser("round2-status")
    actions.add_parser("round2-preflight").add_argument("attempt")
    actions.add_parser("round2-verify-preflight").add_argument("attempt")
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.action == "round2-init":
        initialize_round2()
        print(json.dumps(open_round2().totals(), indent=2, sort_keys=True))
        return
    if args.action == "round2-status":
        print(json.dumps(open_round2().totals(), indent=2, sort_keys=True))
        return
    if args.action == "round2-preflight":
        run_round2_preflight(args.attempt)
        return
    if args.action == "round2-verify-preflight":
        print(
            json.dumps(verify_round2_preflight(args.attempt), indent=2, sort_keys=True)
        )
        return

    root = private_root(ROOT)
    ledger = Ledger(root / "budget.sqlite3", POLICY_SHA, read_only=True)
    if args.action == "status":
        print(json.dumps(ledger.totals(legacy=True), indent=2, sort_keys=True))
    elif args.action == "audit":
        print(
            json.dumps(
                audit(root, args.protocol_sha256, ledger), indent=2, sort_keys=True
            )
        )
    else:
        totals = verify_evidence(
            root, args.protocol_sha256, ledger, archived=args.archived
        )
        print(json.dumps(totals, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
