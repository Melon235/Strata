"""Explicit setup and local-only prerequisites inventory for a clean checkout."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
ATLAS = "ddaddf0eed61d936b47e82b62f40b1addef3fbb3"
URL = "https://github.com/Melon235/AtlasRAG.git"
VENDOR = PROJECT / "vendor/AtlasRAG"


def probe():
    # Presence only. Do not open sockets, read authorizations or run privileged tools.
    return {
        "python": sys.version.split()[0],
        "linux": sys.platform == "linux",
        "tools_on_path": {
            p: bool(shutil.which(p))
            for p in ("git", "uv", "docker", "go", "systemctl", "bwrap", "codex")
        },
        "docker_socket_present": Path("/var/run/docker.sock").is_socket(),
        "user_bus_present": Path(f"/run/user/{os.geteuid()}/bus").is_socket(),
        "gpu_device_present": Path("/dev/nvidia0").exists(),
        "isolation_verified": False,
        "private_persistence_verified": False,
        "official_run_authorized": False,
    }


def git(root, *args):
    env = {
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_ALLOW_PROTOCOL": "file:https",
    }
    return subprocess.check_output(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "http.followRedirects=false",
            "-C",
            root,
            *args,
        ],
        env=env,
    )


def verify_vendor(root):
    if root.resolve() != root or git(
        root, "rev-parse", "--show-toplevel"
    ).strip() != os.fsencode(root):
        raise ValueError("use an unaliased repository root")
    if git(root, "rev-parse", "HEAD").decode().strip() != ATLAS:
        raise ValueError("AtlasRAG revision mismatch")
    if git(root, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("AtlasRAG workspace has modifications")


def prepare_vendor(source, fetch):
    if VENDOR.resolve() != VENDOR:
        raise ValueError("aliased vendor directory")
    if source:
        verify_vendor(source)
    if VENDOR.exists():
        verify_vendor(VENDOR)
        if source and VENDOR != source:
            raise ValueError("existing vendor must be used explicitly")
        return
    if not source and not fetch:
        raise ValueError("supply --atlasrag or explicitly opt in to --fetch-atlasrag")
    VENDOR.mkdir(parents=True)
    git(VENDOR, "init", "-q")
    git(VENDOR, "fetch", "--no-tags", "--depth=1", URL if fetch else source, ATLAS)
    git(VENDOR, "checkout", "--detach", "-q", ATLAS)
    verify_vendor(VENDOR)


def restore_corpus(source):
    """Materialize only the six pinned M1 blobs, after checking the frozen manifest."""
    manifest = (PROJECT / "data/snapshots/manifest.json").read_bytes()
    if (
        hashlib.sha256(manifest).hexdigest()
        != "24850f2734ed8de85d0f0d9853df9b81d65968ccc387018f9e4fb4607a8e362c"
    ):
        raise ValueError("unrecognized M1 manifest")
    spec = json.loads(manifest)
    fixture = PROJECT / "tests/fixtures/m1-draft"
    sha = spec["doc_commit_sha"]
    dest = PROJECT / "data/snapshots/raw" / sha
    if (
        dest.resolve() != dest
        or spec["raw_root"] != str(dest.relative_to(PROJECT))
        or dest.exists()
    ):
        raise ValueError("invalid or existing raw output")
    files = {}
    for doc in spec["documents"]:
        for key, digest in [
            ("file_path", "blob_sha"),
            ("kep_yaml_path", "kep_yaml_blob_sha"),
        ]:
            path = Path(doc[key])
            if not path.is_relative_to("keps") or ".." in path.parts:
                raise ValueError("invalid manifest path")
            if doc["synthetic"]:
                f = fixture / path.name
                if f.is_symlink() or not f.is_file():
                    raise ValueError("missing M1 synthetic test fixture")
                raw = f.read_bytes()
            else:
                raw = git(source, "cat-file", "blob", f"{sha}:{path}")
            if (
                hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
                != doc[digest]
            ):
                raise ValueError("corpus blob mismatch")
            files[path] = raw
    if len(files) != 6:
        raise ValueError("incomplete corpus")
    dest.mkdir(parents=True)
    for path, data in files.items():
        (dest / path).parent.mkdir(parents=True, exist_ok=True)
        (dest / path).write_bytes(data)


def setup(args):
    if sys.version_info[:2] != (3, 11) or sys.platform != "linux":
        raise ValueError("setup requires Linux and Python 3.11")
    venv = PROJECT / ".venv"
    if os.path.lexists(venv):
        raise ValueError("use a clean checkout without .venv")
    if args.mode == "dev":
        prepare_vendor(args.atlasrag, args.fetch_atlasrag)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(Path.home()),
        "HF_HUB_OFFLINE": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_NO_PROGRESS": "1",
        "UV_NO_CONFIG": "1",
        "UV_DEFAULT_INDEX": "https://pypi.org/simple",
    }
    if "UV_CACHE_DIR" in os.environ:
        env["UV_CACHE_DIR"] = os.environ["UV_CACHE_DIR"]

    def uv(*argv):
        subprocess.run(["uv", *argv], check=True, cwd=PROJECT, env=env)

    uv("venv", "--offline", "--python", sys.executable, venv)
    target = ["--python", venv / "bin/python"]
    offline = [] if args.download else ["--offline"]
    if args.wheels:
        offline.extend(["--no-index", "--find-links", args.wheels.resolve(strict=True)])
    uv(
        "pip",
        "install",
        *target,
        *offline,
        "--no-deps",
        "--only-binary",
        ":all:",
        "-r",
        PROJECT / "delivery" / (args.mode + ".txt"),
    )
    if args.mode == "dev":
        uv(
            "pip",
            "install",
            *target,
            "--offline",
            "--no-deps",
            "--no-build-isolation",
            "-e",
            VENDOR,
            "-e",
            PROJECT,
        )
    uv("pip", "check", *target, "--offline")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    commands.add_parser("probe")
    corpus = commands.add_parser("corpus")
    corpus.add_argument("local_enhancements_git", type=Path)
    for name in ("eval", "dev"):
        cmd = commands.add_parser(name)
        wheels = cmd.add_mutually_exclusive_group()
        wheels.add_argument("--download", action="store_true")
        wheels.add_argument("--wheels", type=Path)
        if name == "dev":
            vendor = cmd.add_mutually_exclusive_group()
            vendor.add_argument("--atlasrag", type=Path)
            vendor.add_argument("--fetch-atlasrag", action="store_true")
    args = parser.parse_args()
    if args.mode == "probe":
        print(json.dumps(probe(), sort_keys=True))
    elif args.mode == "corpus":
        restore_corpus(args.local_enhancements_git)
    else:
        setup(args)


if __name__ == "__main__":
    main()
