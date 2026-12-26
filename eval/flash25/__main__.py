"""P2.5 preparation and review commands. Only run-official opens a provider."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from eval.flash.evidence import request_counts
from eval.flash25.admission import seal_preflight
from eval.flash25.bank import VerifiedBank, open_verified
from eval.flash25.entry import install_official, install_offline, opened, run_official
from eval.flash25.journal import closure, state
from eval.flash25.proposal import formal_inputs, preflight_inputs, prepare, read
from eval.flash25.round import initialize, locked_round
from eval.flash25.scoring import finalize, prepare_review

DESIGN_SHA = "90fb45b2bbe24da82b689287d2112b00420e18d48883e1034aed25391812a37b"


def _account(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--mode", choices=("offline", "official"), default="offline")
    parser.add_argument("--protocol-sha", required=True)


def _bank(parser: argparse.ArgumentParser, *, required: bool = True) -> None:
    parser.add_argument("--bank", required=required, type=Path)
    parser.add_argument("--blind", required=required, type=Path)
    parser.add_argument("--bank-sha", required=required)
    parser.add_argument("--supplement-blind", type=Path)


def _bank_for(args: argparse.Namespace) -> VerifiedBank:
    if args.bank is None or args.blind is None or args.bank_sha is None:
        raise ValueError("bank verification needs the private bank, original blind package, and profile digest")
    return open_verified(
        args.bank, args.blind, args.bank_sha, DESIGN_SHA,
        supplement_blind=args.supplement_blind, require_supplement=getattr(args, "mode", "offline") == "official",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    initial = sub.add_parser("initialize-offline")
    initial.add_argument("root", type=Path)
    for command in ("prepare-preflight", "prepare-formal"):
        prop = sub.add_parser(command)
        prop.add_argument("output", type=Path)
        prop.add_argument("--mode", choices=("offline", "official"), default="offline")
        _bank(prop, required=command == "prepare-formal")
        if command == "prepare-formal":
            prop.add_argument("--preflight-clearance", required=True)
    checked = sub.add_parser("verify-proposal")
    checked.add_argument("proposal", type=Path)
    checked.add_argument("protocol_sha")
    bank = sub.add_parser("verify-bank")
    _bank(bank)
    for command in ("install-offline", "install-official"):
        args = sub.add_parser(command)
        args.add_argument("proposal", type=Path)
        args.add_argument("protocol_sha")
        args.add_argument("--identity", required=command == "install-offline")
        if command == "install-offline":
            args.add_argument("--root", type=Path, required=True)
        else:
            args.add_argument("--approval", required=True, type=Path)
            args.add_argument("--approval-sha", required=True)
    live = sub.add_parser("run-official")
    live.add_argument("phase", choices=("preflight", "formal"))
    live.add_argument("--identity", required=True)
    live.add_argument("--protocol-sha", required=True)
    live.add_argument("--approval-sha", required=True)
    live.add_argument("--balance-sha", required=True)
    live.add_argument("--resume")
    status = sub.add_parser("status")
    _account(status)
    status.add_argument("phase", choices=("preflight", "formal"))
    _account(sub.add_parser("admit-preflight"))
    review = sub.add_parser("prepare-causal-review")
    _account(review)
    _bank(review)
    review.add_argument("output", type=Path)
    for command in ("finalize", "audit"):
        result = sub.add_parser(command)
        _account(result)
        _bank(result)
        result.add_argument("review_package", type=Path)
        result.add_argument("--decision", type=Path)
        result.add_argument("--decision-sha")
    config = parser.parse_args()
    report = _command(config)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))


def _command(args: argparse.Namespace) -> dict[str, Any]:
    command = args.command
    if command == "initialize-offline":
        return {"identity": initialize(args.root)}
    if command == "verify-proposal":
        protocol = read(args.proposal, args.protocol_sha)
        return {"phase": protocol.phase, "planned": len(protocol.schedule)}
    if command == "prepare-preflight":
        has_bank = args.mode == "official" or any((args.bank, args.blind, args.bank_sha, args.supplement_blind))
        study = _bank_for(args).digest if has_bank else None
        pin, sources = preflight_inputs()
        return {"protocol_sha256": prepare(
            args.output, phase="preflight", mode=args.mode, materials_sha=pin,
            design_sha=DESIGN_SHA, sources=sources, study_bank_sha=study,
        )}
    if command == "install-official":
        return {"identity": install_official(
            args.proposal, args.protocol_sha, args.approval, args.approval_sha,
            identity=args.identity,
        )}
    if command == "install-offline":
        install_offline(args.root, args.identity, args.proposal, args.protocol_sha)
        return {"installed": True}
    if command == "run-official":
        return run_official(
            args.phase, args.identity, args.protocol_sha, args.approval_sha,
            args.balance_sha, resume=args.resume,
        )
    if command == "status":
        batch = opened(args.root, args.mode, args.identity, args.phase, args.protocol_sha)
        snapshot = state(batch)
        end = closure(batch, snapshot)
        return {
            "phase": args.phase, "started": len(snapshot.started), "planned": len(batch.protocol.schedule),
            "closed": end["reason"] if end else None, "totals": batch.ledger.totals(),
            "reservations": request_counts(batch.ledger.records()),
        }
    if command == "admit-preflight":
        with locked_round(args.root, args.mode, args.identity):
            batch = opened(args.root, args.mode, args.identity, "preflight", args.protocol_sha, read_only=False)
            return {"preflight_clearance": seal_preflight(batch)}
    approved = _bank_for(args)
    if command == "verify-bank":
        return {"verified_cases": len(approved.cases), "verified_shards": len(approved.profile.shards)}
    if command == "prepare-formal":
        return {"protocol_sha256": prepare(
            args.output, phase="formal", mode=args.mode, materials_sha=approved.digest,
            design_sha=DESIGN_SHA, sources=formal_inputs(approved),
            selected=tuple(binding.selected for binding in approved.profile.cases),
            preflight=args.preflight_clearance, study_bank_sha=approved.digest,
        )}
    if command == "audit":
        batch = opened(args.root,args.mode,args.identity,"formal",args.protocol_sha)
        audit = finalize(batch, approved, args.review_package, answer=args.decision, answer_sha=args.decision_sha)
        return {"audit": "recomputed", "totals": audit["totals"]}
    with locked_round(args.root,args.mode,args.identity):
        batch = opened(args.root,args.mode,args.identity,"formal",args.protocol_sha,read_only=False)
        if command == "prepare-causal-review":
            return {"review_manifest_sha256": prepare_review(batch, approved, args.output)}
        score = finalize(
            batch, approved, args.review_package, answer=args.decision,
            answer_sha=args.decision_sha, write=True,
        )
        return {"sealed": True, "totals": score["totals"]}


if __name__ == "__main__":
    main()
