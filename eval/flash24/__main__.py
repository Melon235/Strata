"""Prepare, verify or operate the independently admitted P2.4 Flash entry."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from eval.flash.protocol import CREDENTIALS
from eval.flash.provider import OfficialResponses
from eval.flash.round2 import ROUND2_ROOT, open_round2
from eval.flash24.bank import ReceiptPin, calibrate, judge
from eval.flash24.protocol import (
    canonical,
    entry_sources,
    install_formal,
    live_approval,
    live_balance,
    open_run,
    preflight,
    prepare,
    read_protocol,
)
from eval.flash24.runner import audit, close_paused, score, solve
from eval.oracle.__main__ import _single_job
from eval.oracle.bank import private_root
from eval.pilot.protocol import Slot, checksum


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    proposal = sub.add_parser(
        "propose", help="derive a reviewable proposal in a private /tmp directory"
    )
    proposal.add_argument("bank", type=Path)
    proposal.add_argument("blind", type=Path)
    proposal.add_argument("destination", type=Path)
    for name in (
        "bank-sha",
        "blind-sha",
        "evidence-sha",
        "cold-id",
        "cold-sha",
        "warm-id",
        "warm-sha",
    ):
        proposal.add_argument("--" + name, required=True)
    verify = sub.add_parser(
        "verify-proposal", help="read-only exact proposal and preflight checks"
    )
    verify.add_argument("proposal", type=Path)
    verify.add_argument("protocol_sha")
    freeze = sub.add_parser(
        "install", help="install a separately approved proposal on the bound round"
    )
    freeze.add_argument("proposal", type=Path)
    freeze.add_argument("protocol_sha")
    freeze.add_argument("--approval-sha", required=True)
    run = sub.add_parser(
        "solve", help="formal dispatch from the separately approved user service"
    )
    run.add_argument("protocol_sha")
    run.add_argument("--approval-sha", required=True)
    run.add_argument("--balance-sha", required=True)
    run.add_argument("--resume")
    stop = sub.add_parser("close")
    stop.add_argument("protocol_sha")
    stop.add_argument("--approval-sha", required=True)
    stop.add_argument("--pause-sha", required=True)
    sub.add_parser("score").add_argument("protocol_sha")
    sub.add_parser("audit").add_argument("protocol_sha")
    candidate = sub.add_parser("judge", help="internal isolated P2.4 judge process")
    candidate.add_argument("bank", type=Path)
    candidate.add_argument("profile_sha")
    candidate.add_argument("entry_sha")
    candidate.add_argument("case")
    candidate.add_argument("patch", type=Path)
    controls = sub.add_parser("calibrate")
    controls.add_argument("bank", type=Path)
    controls.add_argument("profile_sha")
    controls.add_argument("--cold", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)

    if args.action == "judge":
        if args.entry_sha != checksum(canonical(entry_sources())):
            raise ValueError("judge adapter source differs from the proposed freeze")
        result, status = judge(args.bank, args.profile_sha, args.case, args.patch)
        print(json.dumps(result))
        return status
    if args.action == "calibrate":
        return calibrate(args.bank, args.profile_sha, cold=args.cold)
    if args.action == "propose":
        digest = prepare(
            ROUND2_ROOT,
            open_round2(),
            args.destination,
            args.bank,
            args.blind,
            args.bank_sha,
            args.blind_sha,
            args.evidence_sha,
            ReceiptPin(id=args.cold_id, sha256=args.cold_sha),
            ReceiptPin(id=args.warm_id, sha256=args.warm_sha),
            purpose="formal",
        )
        result = {"proposal_sha256": digest, "cases": 4, "slots": 16}
    elif args.action == "verify-proposal":
        preflight(ROUND2_ROOT, open_round2(), frozen=False)
        protocol, _ = read_protocol(
            ROUND2_ROOT, args.proposal, args.protocol_sha, purpose="formal"
        )
        result = {
            "proposal_sha256": args.protocol_sha,
            "slots": len(protocol.schedule),
            "verified": True,
        }
    elif args.action == "install":
        install_formal(args.proposal, args.protocol_sha, args.approval_sha)
        result = {"installed_protocol_sha256": args.protocol_sha}
    elif args.action == "audit":
        result = audit(
            open_run(ROUND2_ROOT, args.protocol_sha, open_round2(), purpose="formal")
        )
    else:
        with _single_job(private_root(ROUND2_ROOT)):
            # Provider construction is lazy and can only occur after service,
            # review, full recovery, and balance checks against the live ledger.
            if args.action == "solve":
                approval = live_approval(
                    ROUND2_ROOT, args.protocol_sha, args.approval_sha
                )

                # An already closed round, or a paused/insufficient-budget run,
                # can be read and recovered without consulting the provider.
                transport: OfficialResponses | None = None

                def official(_slot: Slot, _prompt: bytes) -> OfficialResponses:
                    nonlocal transport
                    if transport is None:
                        transport = OfficialResponses(CREDENTIALS)
                    return transport

                run_state = open_run(
                    ROUND2_ROOT,
                    args.protocol_sha,
                    open_round2(read_only=False),
                    purpose="formal",
                )
                result = solve(
                    run_state,
                    official,
                    resume=args.resume,
                    authorize=lambda: live_balance(
                        run_state, approval, args.balance_sha
                    ),
                )
            elif args.action == "close":
                live_approval(ROUND2_ROOT, args.protocol_sha, args.approval_sha)
                result = close_paused(
                    open_run(
                        ROUND2_ROOT, args.protocol_sha, open_round2(), purpose="formal"
                    ),
                    args.pause_sha,
                )
            else:
                result = score(
                    open_run(
                        ROUND2_ROOT, args.protocol_sha, open_round2(), purpose="formal"
                    )
                )
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        # CLI failure may originate in a private path or a model artifact.
        print(f"P2.4 command failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(2) from None
