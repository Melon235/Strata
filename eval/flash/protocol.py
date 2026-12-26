"""Reuse the exact Sol inputs and isolate Flash's separate protocol and archives."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from eval.flash.provider import EFFORT, MODEL
from eval.pilot.protocol import provisional_inputs, read_protocol, verified_bank
from eval.pilot.runtime import Client, prepare_control, sha_file

ROOT = Path("/nonexistent/strata-archive/deepseek-flash")
SOL = Path("/nonexistent/strata-archive/pilot")
BANK = Path("/nonexistent/strata-archive/eval/r1")
SOL_PROTOCOL = "6937dd77a4300a1cb2fde146fa191de75acf7e60b0e0701737f86c07e704669e"
SOL_REVISION = "9b8ebfb7e6d382d32f42d82fa7f34e278c9fd7f4"
SOL_AUDIT = "f85662f909870c475f775bb88c3f667105ac97a680913a18b6bd213d02ed2365"
CLIENT = Path.home() / (
    ".local/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-x64/"
    "vendor/x86_64-unknown-linux-musl"
)
CREDENTIALS = Path.home() / ".dsh/.credentials.yaml"


def verified_sol(*, inputs: bool = True) -> dict[str, Any]:
    previous = read_protocol(SOL, SOL_PROTOCOL, solver_revision=SOL_REVISION)
    if sha_file(SOL / "audit-r1.json") != SOL_AUDIT:
        raise ValueError("historical Sol audit no longer matches its original seal")
    if inputs:
        root, bank, _ = verified_bank(BANK)
        for case in bank.cases:
            _, native, oracle, count = provisional_inputs(root, case)
            for arm, expected in (("native", native), ("oracle", oracle)):
                if (SOL / f"frozen/inputs/{case.id}-{arm}.md").read_bytes() != expected:
                    raise ValueError(
                        "frozen Sol input differs from independently verified bank material"
                    )
            if previous["cases"][case.id]["oracle_parents"] != count:
                raise ValueError("the Oracle parents differ from the authorized freeze")
    return previous


def frozen_client(previous: dict[str, Any]) -> Client:
    client = Client(CLIENT)
    if (
        sha_file(client.binary) != previous["client"]["codex_sha256"]
        or sha_file(client.bubblewrap) != previous["client"]["bubblewrap_sha256"]
    ):
        raise ValueError(
            "the native client and Bubblewrap must match the frozen binaries"
        )
    return client


def rootfs_for(toolchain: dict[str, str]) -> Path:
    root = SOL / "rootfs" / toolchain["go_version"]
    if (
        not root.is_dir()
        or root.with_name(root.name + ".image").read_text().strip()
        != toolchain["image"]
    ):
        raise ValueError(
            "the original isolated Go root does not match its frozen image"
        )
    return root


def flash_control(control: Path) -> None:
    old = SOL / "frozen/control"
    config = (old / "config.toml").read_text(encoding="utf-8")
    for original, changed in (
        ('model = "gpt-6.2-sol"', f'model = "{MODEL}"'),
        ('model_reasoning_effort = "medium"', f'model_reasoning_effort = "{EFFORT}"'),
    ):
        if config.count(original + "\n") != 1:
            raise ValueError("unexpected historical native model configuration")
        config = config.replace(original + "\n", changed + "\n", 1)
    catalog = json.loads((old / "catalog.json").read_bytes())
    (model,) = catalog["models"]
    model.update(
        slug=MODEL,
        display_name="DeepSeek Flash",
        default_reasoning_level=EFFORT,
        supported_reasoning_levels=[{"effort": EFFORT, "description": "High"}],
    )
    prepare_control(
        control,
        (json.dumps(catalog, sort_keys=True) + "\n").encode(),
        config=config.encode(),
    )
    (control / "canary").write_text("private synthetic canary", encoding="utf-8")


PREFLIGHT_V2_RUNTIME_FILES = frozenset(
    {
        "flash/budget.py",
        "flash/evidence.py",
        "flash/go_smoke.py",
        "flash/preflight.py",
        "flash/protocol.py",
        "flash/provider.py",
        "flash/round2.py",
        "flash/runner.py",
        "flash/synthetic.py",
        "flash/transport.py",
        "pilot/entry.py",
        "pilot/gateway.py",
        "pilot/preflight.py",
        "pilot/runtime.py",
    }
)


def runtime_identity() -> dict[str, str]:
    sources = Path(__file__).resolve().parent.parent
    return {
        name: sha_file(sources / name) for name in sorted(PREFLIGHT_V2_RUNTIME_FILES)
    }


def verify_balance(root: Path) -> None:
    balance = json.loads((root / "balance-start.json").read_bytes())
    if (
        balance.get("http_status") != 200
        or balance.get("sufficient_for_reservation") is not True
    ):
        raise ValueError("the official CNY account has not passed the balance check")
