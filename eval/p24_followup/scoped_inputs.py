"""Build and check a separate, offline-only version of the eight solver inputs."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from eval.flash import transport
from eval.flash24.protocol import SLOTS, canonical, write_new
from eval.flash_supplement.protocol import Run
from eval.oracle.bank import regular_file, relative_path
from eval.p24_followup.origin import (
    PROTOCOL_SHA,
    SCORE_SHA,
    create_output,
    open_output,
    sealed_run,
)
from eval.pilot.protocol import checksum

FORMAT = "strata-p24-scoped-inputs-offline-1"
_HEADING = "Editing scope\n"
_RULES = (
    "You may read and run existing tests. "
    "Do not add, modify, delete, or rename any test file. "
    "Do not add files or change build configuration or any other files.\n\n"
)


@dataclass(frozen=True, repr=False)
class ScopedInput:
    original: bytes
    editable: tuple[str, ...]

    @property
    def scope(self) -> bytes:
        if not self.editable or len(set(self.editable)) != len(self.editable):
            raise ValueError("the judge must declare a nonempty, unique editing scope")
        if any(
            relative_path(path).as_posix() != path
            or not path.isprintable()
            or "`" in path
            or not path.endswith(".go")
            or path.endswith("_test.go")
            for path in self.editable
        ):
            raise ValueError("the editing scope must contain only implementation paths")
        bullets = "".join(f"- `{path}`\n" for path in self.editable)
        return (
            _HEADING + "Only edit these implementation files:\n" + bullets + _RULES
        ).encode()

    @property
    def prompt(self) -> bytes:
        if not self.original or self.original.startswith(_HEADING.encode()):
            raise ValueError("the original input already has a scope or is empty")
        return self.scope + self.original


def _from_bank(run: Run) -> dict[str, ScopedInput]:
    editable = {case.id: case.allowed for case in run.original.bank.cases}
    inputs = {}
    for slot in SLOTS:
        if slot.input_path in inputs:
            continue
        raw = regular_file(run.root / "frozen", slot.input_path).read_bytes()
        if checksum(raw) != run.protocol.attachments[slot.input_path]:
            raise ValueError("the original input differs from its approved bytes")
        inputs[slot.input_path] = ScopedInput(raw, editable[slot.case])
    return inputs


def _manifest(run: Run, inputs: dict[str, ScopedInput]) -> bytes:
    checks = {}
    for path, item in sorted(inputs.items()):
        checks[path] = {
            "original_sha256": checksum(item.original),
            "scoped_sha256": checksum(item.prompt),
            "scope_sha256": checksum(item.scope),
        }
    return (
        canonical(
            {
                "format": FORMAT,
                "source_protocol_sha256": PROTOCOL_SHA,
                "source_score_sha256": SCORE_SHA,
                "source_bank_sha256": run.original.protocol.profile.material_sha256,
                "inputs": checks,
            }
        )
        + b"\n"
    )


def generate_inputs(directory: Path) -> str:
    run, _ = sealed_run()
    inputs = _from_bank(run)
    manifest = _manifest(run, inputs)
    root = create_output(directory)
    (root / "inputs").mkdir(mode=0o700)
    for path, item in inputs.items():
        write_new(root / path, item.prompt)
    write_new(root / "manifest.json", manifest)
    return checksum(manifest)


def verify_inputs(
    directory: Path, manifest_sha: str
) -> tuple[Run, dict[str, ScopedInput]]:
    root = open_output(directory)
    run, _ = sealed_run()
    inputs = _from_bank(run)
    paths = {"manifest.json", "inputs", *inputs}
    if {path.relative_to(root).as_posix() for path in root.rglob("*")} != paths:
        raise ValueError("the offline input inventory differs")
    manifest = regular_file(root, "manifest.json").read_bytes()
    if checksum(manifest) != manifest_sha or manifest != _manifest(run, inputs):
        raise ValueError("the input manifest differs from the frozen source and scope")
    for path, item in inputs.items():
        if regular_file(root, path).read_bytes() != item.prompt:
            raise ValueError("solver input is missing the exact judge-sourced scope")
    return run, inputs


def require_scoped_task(body: bytes, item: ScopedInput) -> None:
    """Require the scoped task as one user text item in the actual request."""
    try:
        data = json.loads(body, object_pairs_hook=transport._unique_object)
        if not isinstance(data, dict) or not isinstance(
            items := data.get("input"), list
        ):
            raise TypeError("invalid input container")
        task = item.prompt.decode()
        matches = sum(
            isinstance(message, dict)
            and transport._single_text(message, "user", "input_text") == task
            for message in items
        )
    except (ValueError, TypeError, RecursionError):
        raise transport._RequestRejected(transport._RequestReason.PROMPT) from None
    if matches != 1:
        raise transport._RequestRejected(transport._RequestReason.PROMPT)


Prepare = Callable[
    [
        bytes,
        str,
        bool,
        transport._History,
        transport._Compaction | None,
    ],
    transport._PreparedRequest,
]


def prepare_scoped_request(
    prepare: Prepare,
    item: ScopedInput,
    raw: bytes,
    prompt: str,
    first: bool,
    history: transport._History,
    compaction: transport._Compaction | None,
) -> transport._PreparedRequest:
    if prompt != item.prompt.decode():
        raise transport._RequestRejected(transport._RequestReason.PROMPT)
    require_scoped_task(raw, item)
    prepared = prepare(raw, prompt, first, history, compaction)
    require_scoped_task(prepared.body, item)
    return prepared


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("generate").add_argument("directory", type=Path)
    verify = commands.add_parser("verify")
    verify.add_argument("directory", type=Path)
    verify.add_argument("manifest_sha")
    args = parser.parse_args()
    os.umask(0o077)
    if os.environ.get("HF_HUB_OFFLINE") != "1":
        raise SystemExit("set HF_HUB_OFFLINE=1 for the offline input check")
    try:
        if args.command == "generate":
            digest = generate_inputs(args.directory)
        else:
            verify_inputs(args.directory, args.manifest_sha)
            digest = args.manifest_sha
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        raise SystemExit(f"input check stopped ({type(error).__name__})") from None
    print(
        json.dumps(
            {
                "manifest_sha256": digest,
                "status": "verified" if args.command == "verify" else "generated",
            }
        )
    )


if __name__ == "__main__":
    main()
