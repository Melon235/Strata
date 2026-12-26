"""Prepare, audit or operate the independently approved P2.4 supplement."""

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
from eval.flash_supplement.ledger import SLOTS, SupplementLedger
from eval.flash_supplement.protocol import (
    FOLDER,
    approval,
    install,
    live_balance,
    open_run,
    propose,
    read_protocol,
    verify_original,
)
from eval.flash_supplement.runner import audit, close_paused, read_closure, score, solve
from eval.oracle.__main__ import _single_job
from eval.oracle.bank import private_root
from eval.pilot.protocol import Slot


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("propose").add_argument("proposal", type=Path)
    verify, freeze = sub.add_parser("verify-proposal"), sub.add_parser("install")
    for entry in (verify, freeze):
        entry.add_argument("proposal", type=Path)
        entry.add_argument("protocol_sha")
    freeze.add_argument("--approval-sha", required=True)
    start, stop = sub.add_parser("solve"), sub.add_parser("close")
    for entry in (start, stop):
        entry.add_argument("protocol_sha")
        entry.add_argument("--approval-sha", required=True)
    start.add_argument("--balance-sha", required=True)
    start.add_argument("--resume")
    stop.add_argument("--pause-sha", required=True)
    sub.add_parser("score").add_argument("protocol_sha")
    sub.add_parser("audit").add_argument("protocol_sha")
    sub.add_parser("original-audit")
    args = parser.parse_args(argv)
    os.umask(0o077)

    if args.action in {"propose", "verify-proposal", "original-audit"}:
        ledger = SupplementLedger(open_round2())
        original = verify_original(ROUND2_ROOT, ledger)
        if args.action == "propose":
            result = {
                "proposal_sha256": propose(original, ledger, args.proposal),
                "slots": len(SLOTS),
            }
        elif args.action == "verify-proposal":
            protocol = read_protocol(original, args.proposal, args.protocol_sha)
            result = {
                "proposal_sha256": args.protocol_sha,
                "slots": len(protocol.schedule),
                "verified": True,
            }
        else:
            result = original.report
    elif args.action == "install":
        install(args.proposal, args.protocol_sha, args.approval_sha)
        result = {"installed_protocol_sha256": args.protocol_sha}
    elif args.action == "audit":
        result = audit(open_run(args.protocol_sha))
    else:
        root = private_root(ROUND2_ROOT)
        with _single_job(root):
            if args.action == "solve":
                run = open_run(args.protocol_sha, read_only=False)
                read_closure(run)
                accepted = approval(root / FOLDER, args.protocol_sha, args.approval_sha)
                provider: OfficialResponses | None = None

                def official(_slot: Slot, _prompt: bytes) -> OfficialResponses:
                    nonlocal provider
                    if provider is None:
                        provider = OfficialResponses(CREDENTIALS)
                    return provider

                result = solve(
                    run,
                    official,
                    lambda: live_balance(run, accepted, args.balance_sha),
                    resume=args.resume,
                )
            elif args.action == "close":
                approval(root / FOLDER, args.protocol_sha, args.approval_sha)
                result = close_paused(open_run(args.protocol_sha), args.pause_sha)
            else:
                result = score(open_run(args.protocol_sha))
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        print(
            f"P2.4 supplement command failed ({type(error).__name__})", file=sys.stderr
        )
        raise SystemExit(2) from None
