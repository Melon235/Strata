"""Build clean snapshots and apply content-only Git patches to allowed files."""

from __future__ import annotations

import gzip
import io
import os
import posixpath
import re
import shutil
import subprocess
import tarfile
from codecs import BOM_UTF8
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from stat import S_IMODE, S_ISREG

from eval.oracle.bank import regular_file, relative_path

_PATCH_BYTES = 1024 * 1024
_INDEX = re.compile(rb"index [0-9a-f]+\.\.[0-9a-f]+(?: 100(?:644|755))?")
# The whitespace used by Go's strings.TrimSpace and bytes.TrimSpace.
_GO_SPACE = "\t\n\v\f\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000" + "".join(
    chr(codepoint) for codepoint in range(0x2000, 0x200B)
)


class PatchRejected(ValueError):
    """The patch does not qualify as an edit to the permitted source files."""


def pack_snapshot(
    root: Path,
    files: Iterable[str],
    overrides: Mapping[str, bytes],
    destination: Path,
) -> None:
    """Archive an explicit file projection with deterministic headers and no Git history."""
    ordered = sorted(set(files))
    if not overrides.keys() <= set(ordered):
        raise ValueError("snapshot overrides must name exported files")
    with (
        destination.open("wb") as output,
        gzip.GzipFile(
            filename="", mode="wb", compresslevel=1, fileobj=output, mtime=0
        ) as zipped,
        tarfile.open(fileobj=zipped, mode="w", format=tarfile.GNU_FORMAT) as archive,
    ):
        for name in ordered:
            source = root.joinpath(relative_path(name))
            member = archive.gettarinfo(str(source), name)
            member.uid = member.gid = member.mtime = 0
            member.uname = member.gname = ""
            member.mode = 0o755 if member.mode & 0o111 else 0o644
            if member.issym() and name not in overrides:
                _check_link(member)
                archive.addfile(member)
            elif member.isreg():
                if name in overrides:
                    member.size = len(overrides[name])
                    archive.addfile(member, io.BytesIO(overrides[name]))
                else:
                    with source.open("rb") as handle:
                        archive.addfile(member, handle)
            else:
                raise ValueError("unexpected snapshot member")


def _check_link(member: tarfile.TarInfo) -> None:
    target = member.linkname
    if not target or target.startswith("/") or "\\" in target:
        raise ValueError("unsafe snapshot link")
    relative_path(
        posixpath.normpath(posixpath.join(posixpath.dirname(member.name), target))
    )


def unpack_snapshot(source: Path, destination: Path) -> None:
    """Allow in-tree links from the prepare side without traversing them at extraction."""
    destination.mkdir(mode=0o700)
    with tarfile.open(source, "r:gz") as archive:
        members = {}
        for member in archive.getmembers():
            path = relative_path(member.name)
            if path in members or not (
                member.isreg() or member.isdir() or member.issym()
            ):
                raise ValueError("unexpected snapshot member")
            if member.issym():
                _check_link(member)
            members[path] = member
        for path in members:
            if any(
                parent in members and not members[parent].isdir()
                for parent in path.parents
            ):
                raise ValueError("snapshot path crosses a non-directory member")
        archive.extractall(destination, filter="data")


def _git(
    root: Path, args: Sequence[str], payload: bytes = b""
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root,
        env={
            "PATH": os.environ.get("PATH", os.defpath),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CEILING_DIRECTORIES": str(root.parent),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Strata",
            "GIT_AUTHOR_EMAIL": "strata@example.invalid",
            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
            "GIT_COMMITTER_NAME": "Strata",
            "GIT_COMMITTER_EMAIL": "strata@example.invalid",
            "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
        },
        # Git creates a replacement file. Use the archive's canonical permissions
        # within the private parent directory, even when the runner uses umask 077.
        umask=0o022,
        input=payload,
        capture_output=True,
        timeout=120,
        check=False,
    )


def make_solver_commit(root: Path) -> None:
    for args in (
        ["init", "--template=", "-b", "work"],
        ["config", "gc.auto", "0"],
        ["add", "-Af"],
        ["commit", "-m", "Starting source"],
    ):
        if _git(root, args).returncode:
            raise ValueError("could not initialize the standalone solver worktree")


def read_patch(path: Path) -> bytes:
    try:
        with open(path, "rb", opener=_open_patch) as handle:
            info = os.fstat(handle.fileno())
            if not S_ISREG(info.st_mode) or info.st_size > _PATCH_BYTES:
                raise PatchRejected("patch input must be a bounded regular file")
            payload = handle.read(_PATCH_BYTES + 1)
    except OSError as exc:
        raise PatchRejected("could not open or read patch input") from exc
    if len(payload) > _PATCH_BYTES:
        raise PatchRejected("patch input exceeded the byte limit while reading")
    return payload


def _open_patch(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _patch_paths(payload: bytes, allowed: tuple[str, ...]) -> set[bytes]:
    if len(payload) > _PATCH_BYTES or b"\0" in payload:
        raise PatchRejected("patch exceeds the text size limit or contains binary data")
    prefixes = {f"a/{path} b/{path}".encode(): path.encode() for path in allowed}
    if not payload.startswith(b"diff --git "):
        raise PatchRejected("expected a Git text diff")
    declared = set()
    for block in re.split(rb"(?m)^diff --git ", payload)[1:]:
        header, _, body = block.partition(b"\n")
        path = prefixes.get(header)
        if path is None or path in declared:
            raise PatchRejected("patch changes an unapproved path or repeats a file")
        declared.add(path)
        before, hunk, _ = body.partition(b"\n@@ ")
        lines = before.splitlines()
        if lines and _INDEX.fullmatch(lines[0]):
            lines = lines[1:]
        if not hunk or lines != [b"--- a/" + path, b"+++ b/" + path]:
            raise PatchRejected("patch must modify existing file contents only")
    return declared


def _go_directives(source: bytes) -> tuple[tuple[str, ...], int]:
    text = source.removeprefix(BOM_UTF8).decode("utf-8", errors="surrogateescape")
    directives = []
    in_header = True
    legacy_count = active_legacy_count = 0
    for raw in text.removesuffix("\n").split("\n"):
        line = raw.strip(_GO_SPACE)
        if not line:
            if in_header:
                # Go only reads legacy constraints before the header's last blank line.
                active_legacy_count = legacy_count
            continue
        if not line.startswith("//"):
            in_header = False
            continue
        if not line.startswith("//go:"):
            comment = line[2:].lstrip(_GO_SPACE)
            if not comment.startswith("+build"):
                continue
            suffix = comment[len("+build") :]
            if suffix and suffix[0] not in _GO_SPACE:
                continue
            legacy_count += 1
        directives.append(raw.removesuffix("\r"))
    return tuple(directives), active_legacy_count


def apply_candidate(root: Path, payload: bytes, allowed: tuple[str, ...]) -> None:
    # An empty submission is evaluated as the unmodified starting version.
    if not payload:
        return
    paths = _patch_paths(payload, allowed)
    try:
        originals = {}
        for path in paths:
            file = regular_file(root, os.fsdecode(path))
            originals[file] = (
                S_IMODE(file.stat().st_mode),
                _go_directives(file.read_bytes()),
            )
    except (OSError, ValueError) as exc:
        raise PatchRejected(
            "editable path is missing or not a regular source file"
        ) from exc
    parsed = _git(root, ["apply", "--numstat", "-z", "-"], payload)
    records = [line.split(b"\t", 2) for line in parsed.stdout.split(b"\0")[:-1]]
    if (
        parsed.returncode
        or any(
            len(record) != 3 or not (record[0].isdigit() and record[1].isdigit())
            for record in records
        )
        or sorted(record[2] for record in records) != sorted(paths)
    ):
        raise PatchRejected("Git did not parse precisely the approved text changes")
    args = ["apply", "--whitespace=nowarn"]
    if (
        _git(root, [*args, "--check", "-"], payload).returncode
        or _git(root, [*args, "-"], payload).returncode
    ):
        raise PatchRejected("patch does not apply cleanly to the starting source")
    for file, (mode, directives) in originals.items():
        file = regular_file(root, file.relative_to(root).as_posix())
        if S_IMODE(file.stat().st_mode) != mode:
            raise PatchRejected("patch changes file permissions")
        if _go_directives(file.read_bytes()) != directives:
            raise PatchRejected("patch changes Go build or generation directives")


def install_hidden(root: Path, destination: str, source: Path) -> None:
    path = root.joinpath(relative_path(destination))
    if path.parent.resolve(strict=True) != path.parent or path.is_symlink():
        raise ValueError("hidden overlay crosses a link")
    if path.exists():
        regular_file(root, destination)
    shutil.copyfile(source, path)
