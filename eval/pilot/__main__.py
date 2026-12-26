"""Reproduce the isolated paired pilot and recompute its receipts."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from eval.oracle.__main__ import _single_job
from eval.oracle.bank import private_root
from eval.pilot.experiment import audit, score, solve
from eval.pilot.preflight import attest_preflight, run_preflight
from eval.pilot.protocol import freeze, provisional_inputs, verified_bank
from eval.pilot.runtime import Client, catalog_bytes


def _prepare_image(root: Path, version: str, image: str) -> None:
    output = root / "rootfs"
    output.mkdir(mode=0o700, exist_ok=True)
    target = output / version
    marker = output / (version + ".image")
    if marker.exists():
        if marker.read_text().strip() != image or not target.is_dir():
            raise ValueError("existing rootfs does not match its frozen Docker image")
        return
    actual = subprocess.check_output(
        ["docker", "image", "inspect", "--format={{.Id}}", image],
        text=True,
    ).strip()
    if actual != image:
        raise ValueError("Docker image does not match the frozen image ID")
    staging = output / (version + ".preparing")
    staging.mkdir(mode=0o700)
    container = subprocess.check_output(
        ["docker", "create", "--network=none", "--pull=never", image, "/bin/true"],
        text=True,
    ).strip()
    try:
        with subprocess.Popen(
            ["docker", "export", container], stdout=subprocess.PIPE
        ) as export:
            subprocess.run(
                [
                    "tar",
                    "--extract",
                    "--no-same-owner",
                    "--no-same-permissions",
                    "--directory",
                    str(staging),
                ],
                stdin=export.stdout,
                check=True,
            )
            if export.wait(timeout=120):
                raise ValueError("Docker export did not finish successfully")
    finally:
        subprocess.run(
            ["docker", "container", "rm", container],
            check=True,
            stdout=subprocess.DEVNULL,
        )
    for name in (
        "control",
        "relay",
        "state",
        "workspace",
        "gocache",
        "gomodcache",
        "opt/codex",
    ):
        (staging / name).mkdir(mode=0o755, exist_ok=True, parents=True)
    staging.rename(target)
    marker.write_text(image + "\n", encoding="ascii")


def main(argv: Sequence[str] | None = None) -> int:
    home = Path.home()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--auth", type=Path, default=home / ".codex/auth.json")
    parser.add_argument(
        "--catalog", type=Path, default=home / ".codex/models_cache.json"
    )
    parser.add_argument(
        "--client",
        type=Path,
        default=home
        / (
            ".local/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-x64/"
            "vendor/x86_64-unknown-linux-musl"
        ),
    )
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("prepare-rootfs")
    commands.add_parser("verify-bank")
    preflight = commands.add_parser("preflight")
    preflight.add_argument("version", choices=("go1.19.5", "go1.26.2"))
    preflight.add_argument("name")
    seal = commands.add_parser("freeze")
    seal.add_argument("--go119", required=True)
    seal.add_argument("--go126", required=True)
    for name in ("solve", "score", "audit"):
        command = commands.add_parser(name)
        command.add_argument("protocol_sha256")
        if name != "solve":
            command.add_argument("--solver-revision")
    args = parser.parse_args(argv)
    root = private_root(args.root)
    client = Client(args.client.resolve(strict=True))
    rootfs = root / "rootfs"
    os.umask(0o077)
    with _single_job(root):
        if args.action == "prepare-rootfs":
            _, bank, _ = verified_bank(args.bank)
            for version, image in sorted(
                {
                    (case.toolchain.go_version, case.toolchain.image)
                    for case in bank.cases
                }
            ):
                _prepare_image(root, version, image)
        elif args.action == "verify-bank":
            bank_path, bank, _ = verified_bank(args.bank)
            print(
                json.dumps(
                    {
                        case.id: {
                            "verified_parents": provisional_inputs(bank_path, case)[3]
                        }
                        for case in bank.cases
                    }
                )
            )
        elif args.action == "preflight":
            if Path(args.name).name != args.name or args.name in ("", ".", ".."):
                parser.error("preflight name must be a directory basename")
            (root / "preflight").mkdir(mode=0o700, exist_ok=True)
            witness = run_preflight(
                root / "preflight" / args.name,
                client,
                rootfs / args.version,
                args.auth,
                catalog_bytes(args.catalog),
                args.version,
            )
            print(
                json.dumps(
                    {
                        "model": witness["model"],
                        "effort": witness["effort"],
                        "go": args.version,
                        "tools": witness["tools"],
                        "responses": witness["responses"],
                    }
                )
            )
        elif args.action == "freeze":
            witnesses = {}
            catalog = catalog_bytes(args.catalog)
            for version, name in (("go1.19.5", args.go119), ("go1.26.2", args.go126)):
                if Path(name).name != name or name in ("", ".", ".."):
                    parser.error("preflight name must be a directory basename")
                output = root / "preflight" / name
                recorded = json.loads((output / "verification.json").read_bytes())
                recomputed = attest_preflight(output, client, rootfs / version, version)
                if (
                    recorded != recomputed
                    or (output / "control/catalog.json").read_bytes() != catalog
                ):
                    raise ValueError(
                        "synthetic witness or selected model catalog changed"
                    )
                witnesses[version] = recomputed
            print(freeze(root, args.bank, client, catalog, witnesses))
        elif args.action == "solve":
            solve(root, args.bank, rootfs, client, args.auth, args.protocol_sha256)
        elif args.action == "score":
            score(
                root,
                args.bank,
                args.protocol_sha256,
                solver_revision=args.solver_revision,
            )
        else:
            print(
                json.dumps(
                    audit(
                        root, args.protocol_sha256, solver_revision=args.solver_revision
                    ),
                    indent=2,
                    sort_keys=True,
                )
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
