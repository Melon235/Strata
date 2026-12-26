"""Build a local review snapshot or reproduce its release from Git blobs only."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import tarfile
from pathlib import Path

BASE = "871e45b2fe0bf71a6e69163cb7d5487072d5b03a"
TAG = "p2.5-experiment"
PREFIX = "Strata-" + TAG
PROJECT = Path(__file__).resolve().parents[1]
INDEX = "delivery/public.sha256"
IDENTITY = ("Melon235", "240672272+Melon235@users.noreply.github.com")
ENV = {
    "PATH": os.environ["PATH"],
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_ALLOW_PROTOCOL": "file",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def git(repo, *args, data=None, env=ENV):
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", repo, *args],
        env=env,
        input=data,
    )


def tree(repo, rev):
    require(re.fullmatch("[0-9a-f]{40}", rev), "full Git commit required")
    require(git(repo, "cat-file", "-t", rev) == b"commit\n", "not a commit")
    result = {}
    for line in git(repo, "ls-tree", "-rz", rev).split(b"\0")[:-1]:
        meta, path = line.decode().split("\t", 1)
        mode, kind, oid = meta.split()
        result[path] = (mode, kind, oid)
    return result


def blob(repo, obj):
    mode, kind, oid = obj
    require(mode in ("100644", "100755") and kind == "blob", "no links or submodules")
    return git(repo, "cat-file", "blob", oid)


def redact(name, raw):
    """Transform selected files only in the independent public edition."""
    if name == "eval/flash/README.md":
        return (
            b"# Flash historical runner\n\n"
            b"The public snapshot has inert archive paths. Historical operations require "
            b"the original private checkout, frozen objects and separate authorization. "
            b"Use the [offline replay](../../docs/experiments.md) for public results.\n"
        )
    if name == "eval/pilot/README.md":
        return (
            b"> Internal historical procedure only. For public verification see "
            b"[offline replay](../../docs/experiments.md).\n\n" + raw
        )
    if name == "docs/atlasrag-recon.md":
        return re.sub(
            rb"/home/[^/\s]+/projects/Strata/\.venv/bin/python",
            b".venv/bin/python",
            raw,
        )
    if name in {
        "eval/flash/protocol.py",
        "eval/flash/round2.py",
        "eval/flash25/round.py",
        "eval/pilot/preflight.py",
    }:
        raw = re.sub(
            rb"/home/[^/\s]+/projects/strata-([a-z0-9-]+)-private",
            rb"/nonexistent/strata-archive/\1",
            raw,
        )
        raw = re.sub(
            rb"/home/[^/\s]+/\.codex/auth.json",
            b"/nonexistent/strata-archive/.codex/auth.json",
            raw,
        )
    return raw


def check_path(path):
    require(
        re.fullmatch(r"[A-Za-z0-9._/-]+", path)
        and all(
            s and (not s.startswith(".") or s in (".gitignore", ".gitkeep"))
            for s in path.split("/")
        ),
        "unapproved path components",
    )
    require(
        path not in (INDEX,)
        and (
            path
            in (
                ".gitignore",
                "AGENTS.md",
                "README.md",
                "pyproject.toml",
                "data/.gitkeep",
                "data/probe_map.yaml",
                "data/snapshots/manifest.json",
            )
            or path.startswith(
                (
                    "src/strata/",
                    "deploy/",
                    "eval/",
                    "tests/",
                    "docs/",
                    "delivery/",
                    "experiments/",
                )
            )
        ),
        "unapproved publication area",
    )


def approved(raw):
    out = {}
    for line in raw.decode("ascii").splitlines():
        digest, path = line.split("  ")
        check_path(path)
        require(
            re.fullmatch(r"[0-9a-f]{64}", digest) and path not in out,
            "invalid review index",
        )
        out[path] = digest
    require(list(out) == sorted(out), "noncanonical review index")
    return out


def view(repo, rev, review_sha, internal):
    base, items = tree(repo, BASE), tree(repo, rev)
    index = blob(repo, items[INDEX])
    require(sha(index) == review_sha, "unreviewed inventory")
    hashes = approved(index)
    hashes[INDEX] = review_sha
    baseline = {p for p in base if not p.startswith(".orchestrator/")}
    require(baseline <= hashes.keys(), "removed base files")
    if not internal:
        require(
            git(repo, "show", "-s", "--format=%P", rev).decode().strip() == BASE,
            "not a single-parent snapshot",
        )
        expected = {p: v for p, v in base.items() if p not in baseline}
        require(
            {p: v for p, v in items.items() if p not in hashes} == expected,
            "unexpected extra or changed internal file",
        )
        header = (
            git(repo, "show", "-s", "--format=%an%n%ae%n%cn%n%ce%n%B", rev)
            .decode()
            .splitlines()
        )
        require(
            header[:4] == list(IDENTITY) * 2
            and "\n".join(header[4:]).strip() == MESSAGE,
            "identity or message mismatch",
        )
    files = {}
    for name, digest in sorted(hashes.items()):
        mode = base[name][0] if name in base else "100644"
        require(items[name][0] == mode, "file mode mismatch")
        raw = blob(repo, items[name])
        data = redact(name, raw) if internal else raw
        require(sha(data) == digest, "unreviewed bytes for " + name)
        require(
            b"\0" not in data and not re.search(rb"/home/[a-zA-Z0-9_.-]+/", data),
            "binary or local path in " + name,
        )
        files[name] = (int(mode, 8) & 0o777, data)
    return files


MESSAGE = "Publish Strata evaluation tools and de-identified experiments"


def separate(dest):
    require(
        dest.is_absolute()
        and dest.resolve() == dest
        and not dest.is_relative_to(PROJECT),
        "external path required",
    )
    st = dest.parent.stat()
    require(
        stat.S_IMODE(st.st_mode) == 0o700 and st.st_uid == os.geteuid(),
        "use an owned private parent",
    )
    require(not os.path.lexists(dest), "destination exists")


def snapshot(source, review_sha, dest, epoch):
    separate(dest)
    files = view(PROJECT, source, review_sha, True)
    dest.mkdir(mode=0o700)
    git(dest, "init", "-q", "-b", "main", "--template=")
    git(dest, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", PROJECT, BASE)
    git(dest, "read-tree", BASE)
    updates = bytearray()
    for name, (mode, data) in files.items():
        oid = git(dest, "hash-object", "-w", "--stdin", data=data).decode().strip()
        updates.extend(f"100{mode:o} {oid}\t{name}\0".encode())
    git(dest, "update-index", "-z", "--index-info", data=bytes(updates))
    public_tree = git(dest, "write-tree").decode().strip()
    env = ENV.copy()
    for role in ("AUTHOR", "COMMITTER"):
        env.update(
            {
                f"GIT_{role}_NAME": IDENTITY[0],
                f"GIT_{role}_EMAIL": IDENTITY[1],
                f"GIT_{role}_DATE": f"@{epoch} +0000",
            }
        )
    commit = (
        git(dest, "commit-tree", public_tree, "-p", BASE, "-m", MESSAGE, env=env)
        .decode()
        .strip()
    )
    git(dest, "update-ref", "refs/heads/main", commit, "0" * 40)
    git(dest, "checkout-index", "-a")
    git(dest, "diff", "--check", BASE, commit)
    require(not git(dest, "status", "--porcelain"), "dirty snapshot")
    require(
        view(dest, commit, review_sha, False) == files, "snapshot readback mismatch"
    )
    return {"commit": commit, "tree": public_tree, "files_for_release": len(files)}


def archive(files):
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, filename="") as zipped,
        tarfile.open(fileobj=zipped, mode="w", format=tarfile.USTAR_FORMAT) as tar,
    ):
        for name, (mode, data) in sorted(files.items()):
            if name != INDEX:
                check_path(name)
            member = tarfile.TarInfo(PREFIX + "/" + name)
            member.mode, member.size = mode, len(data)
            tar.addfile(member, io.BytesIO(data))
    return buf.getvalue()


def package(action, commit, review_sha, dest):
    files = view(PROJECT, commit, review_sha, False)
    payload = archive(files)
    name = PREFIX + ".tar.gz"
    bundle = {name: payload, name + ".sha256": f"{sha(payload)}  {name}\n".encode()}
    if action == "build":
        separate(dest)
        dest.mkdir(mode=0o700)
        for k, v in bundle.items():
            with (dest / k).open("xb") as f:
                f.write(v)
    require(
        dest.resolve() == dest and {p.name for p in dest.iterdir()} == set(bundle),
        "unexpected release inventory",
    )
    for k, v in bundle.items():
        p = dest / k
        require(
            not p.is_symlink()
            and p.is_file()
            and p.stat().st_nlink == 1
            and p.read_bytes() == v,
            "attachment mismatch",
        )
    return {
        "commit": commit,
        "archive": name,
        "sha256": sha(payload),
        "files": len(files),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("snapshot", "build", "verify"))
    parser.add_argument("commit")
    parser.add_argument("index_sha256")
    parser.add_argument("destination", type=Path)
    parser.add_argument("--epoch", type=int)
    args = parser.parse_args()
    if args.action == "snapshot":
        require(args.epoch and args.epoch > 0, "explicit commit timestamp required")
        result = snapshot(args.commit, args.index_sha256, args.destination, args.epoch)
    else:
        result = package(args.action, args.commit, args.index_sha256, args.destination)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
