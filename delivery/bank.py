"""Offline staging for a NEW private intake. Never approves a case or invokes a solver."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path

FORMAT = "strata-intake-1"
LIMIT = 16 * 1024 * 1024
TEMP_DIRS = ("/tmp", "/var/tmp", "/dev/shm")
PROJECT = Path(__file__).resolve().parents[1]
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
DIGEST = re.compile("[0-9a-f]{64}")
UNSAFE = re.compile(
    r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY|(?:api[_-]?key|password|authorization|access_token)\s*[:=]"
    r"|\b(?:gh[pousr]_|github_pat_|sk-)[\w-]{16,}|\bAKIA[A-Z0-9]{16}|https?://[^\s/]+@"
    r"|(?:/home/|/Users/|/root/|/tmp/|\.credentials\b|\.git/|\.orchestrator/)"
)


def require(ok, code):
    if not ok:
        raise ValueError(code)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return (
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        + "\n"
    ).encode()


def unique(pairs):
    require(len(dict(pairs)) == len(pairs), "duplicate key")
    return dict(pairs)


def parse_record(raw):
    # json.loads(bytes) also accepts UTF-16 and UTF-32 via encoding detection.
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)


def private_dir(path):
    st = path.lstat()
    require(
        stat.S_ISDIR(st.st_mode)
        and st.st_uid == os.geteuid()
        and stat.S_IMODE(st.st_mode) == 0o700,
        "private directory required",
    )


def location(path):
    require(
        path.is_absolute()
        and path.resolve() == path
        and not path.is_relative_to(PROJECT),
        "absolute unaliased path outside checkout required",
    )
    private_dir(path.parent)
    for p in (path, *path.parents):
        marker = p / ".git"
        # Some sandboxes mask .git with an empty read-only mount at the temp root.
        masked = (
            p == Path("/tmp")
            and marker.is_mount()
            and not marker.is_symlink()
            and os.statvfs(marker).f_flag & os.ST_RDONLY
            and not any(marker.iterdir())
        )
        require(
            (masked or not os.path.lexists(marker))
            and not ((p / "HEAD").exists() and (p / "objects").exists()),
            "Git storage forbidden",
        )


def read(path):
    s = path.lstat()
    require(
        stat.S_ISREG(s.st_mode)
        and stat.S_IMODE(s.st_mode) == 0o600
        and s.st_uid == os.geteuid()
        and s.st_nlink == 1
        and s.st_size <= LIMIT,
        "unsafe record",
    )
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        require(os.path.samestat(s, os.fstat(f.fileno())), "record changed")
        data = f.read(LIMIT + 1)
    require(len(data) == s.st_size, "record size changed")
    return data


def create(path, data, mode=0o600):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as f:
        os.fchmod(fd, mode)
        f.write(data)
        f.flush()
        os.fsync(fd)


def fields(record, keys):
    require(
        type(record) is dict and set(record) == set(keys.split()), "unexpected fields"
    )


def text(s):
    require(
        type(s) is str
        and s.strip()
        and not UNSAFE.search(s)
        and all(ch in "\n\t" or ch.isprintable() for ch in s),
        "invalid text or sensitive marker",
    )


def public_files(record):
    """Render the exact solver view before checking it or creating an export."""
    scope = "\n".join("  0644 " + p for p in sorted(record["editable"]))
    task = (
        "Edit only these existing implementation files relative to source/ (contents only).\n"
        + scope
        + "\nKeep all paths and modes. Tests are read-only. Do not add files.\n\n"
        + record["task"]
    )
    files = {"task.md": task}
    files.update({"source/" + p: s for p, s in record["source"].items()})
    files["SHA256SUMS"] = "".join(
        f"{sha(value.encode())}  {name}\n" for name, value in sorted(files.items())
    )
    return files


def validate(record, *, export_name=None):
    fields(record, "task source editable authority W T")
    text(record["task"])
    source, editable = record["source"], record["editable"]
    require(type(source) is dict and 0 < len(source) <= 2048, "source inventory")
    require(
        type(editable) is list
        and editable
        and len(set(editable)) == len(editable)
        and set(editable) <= set(source),
        "editable inventory",
    )
    for path, content in source.items():
        text(path)
        parts = path.split("/")
        require(
            len(path) <= 240
            and all(TOKEN.fullmatch(x) and len(x) <= 128 for x in parts)
            and (path.endswith(".go") or parts[-1] in {"go.sum", "go.mod"}),
            "unsafe source path",
        )
        require(not any(str(p) in source for p in Path(path).parents), "path collision")
        text(content)
    require(len({s.casefold() for s in source}) == len(source), "case collision")
    require(
        all(s.endswith(".go") and not s.endswith("_test.go") for s in editable),
        "implementation only",
    )
    authority = record["authority"]
    fields(authority, "kind revision effective_utc target_utc paragraph")
    require(
        authority["kind"] in ("formal", "synthetic")
        and DIGEST.fullmatch(authority["revision"]),
        "authority needs a source digest",
    )

    def instant(name):
        return datetime.strptime(authority[name], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=UTC
        )

    require(instant("effective_utc") <= instant("target_utc"), "late authority")
    text(authority["paragraph"])
    require(len(canonical(record)) <= LIMIT, "oversized intake")
    files = public_files(record)
    visible = [*files, *files.values()]
    if export_name is not None:
        visible.append(export_name)
    for item in visible:
        text(item)
    public = "\n".join(visible).casefold()
    for field in ("paragraph", "revision", "effective_utc", "target_utc"):
        require(
            authority[field].casefold() not in public, "authority in public material"
        )
    ids = set()
    for role, target in [("W", record["task"]), ("T", authority["paragraph"])]:
        rows = record[role]
        require(type(rows) is list and rows, "missing witness group")
        for entry in rows:
            fields(entry, "leaf basis")
            leaf, basis = entry["leaf"], entry["basis"]
            text(basis)
            require(
                re.fullmatch(r"Test\w+(?:/[A-Za-z0-9_-]+)+", leaf)
                and not any(
                    leaf == v or leaf.startswith(v + "/") or v.startswith(leaf + "/")
                    for v in ids
                )
                and leaf.casefold() not in public,
                "overlapping or exposed witness",
            )
            require(
                basis in target and (role == "W" or basis.casefold() not in public),
                "unbound or exposed basis",
            )
            ids.add(leaf)
    return files


def init(root, kind):
    location(root)
    require(kind in ("fixture", "intake"), "unknown purpose")
    if kind == "intake":
        require(not any(root.is_relative_to(p) for p in TEMP_DIRS), "temporary intake")
    root.mkdir(mode=0o700)
    private_dir(root)
    create(
        root / "bank.json",
        canonical({"format": FORMAT, "purpose": kind, "nonce": secrets.token_hex(16)}),
    )
    return check(root)


def check(root, expected=None):
    location(root)
    private_dir(root)
    header = read(root / "bank.json")
    info = parse_record(header)
    fields(info, "format purpose nonce")
    require(
        info["format"] == FORMAT
        and info["purpose"] in ("intake", "fixture")
        and re.fullmatch("[a-f0-9]{32}", info["nonce"]),
        "bad header",
    )
    if info["purpose"] == "intake":
        require(not any(root.is_relative_to(p) for p in TEMP_DIRS), "temporary intake")
    inventory = {"bank.json": sha(header)}
    for path in sorted(root.iterdir()):
        if path.name == "bank.json":
            continue
        raw = read(path)
        require(path.name == sha(raw) + ".json", "record not bound to digest")
        record = parse_record(raw)
        validate(record)
        require(raw == canonical(record), "noncanonical record")
        inventory[path.name] = sha(raw)
    digest = sha(canonical(inventory))
    require(expected is None or digest == expected, "inventory mismatch")
    return {
        "purpose": info["purpose"],
        "candidates": len(inventory) - 1,
        "qualified": False,
        "inventory_sha256": digest,
    }


def add(root, record, *, purpose, expected):
    location(root)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _append(root, record, purpose, expected)
    finally:
        os.close(fd)


def _append(root, record, purpose, expected):
    require(check(root, expected)["purpose"] == purpose, "purpose mismatch")
    validate(record)
    data = canonical(record)
    key = sha(data)
    create(root / (key + ".json"), data)
    return {**check(root), "candidate_sha256": key}


def ingest(root, file, expected):
    location(file)
    require(not file.is_relative_to(root), "use a separate intake file")
    record = parse_record(read(file))
    return add(root, record, purpose="intake", expected=expected)


def export(root, key, dest, expected):
    check(root, expected)
    require(
        DIGEST.fullmatch(key)
        and key not in str(dest).casefold()
        and expected not in dest.name.casefold(),
        "invalid candidate digest",
    )
    data = read(root / (key + ".json"))
    require(sha(data) == key, "changed candidate")
    record = parse_record(data)
    files = validate(record, export_name=dest.name)
    location(dest)
    require(
        not dest.is_relative_to(root) and not root.is_relative_to(dest),
        "overlapping export",
    )
    dest.mkdir(mode=0o700)
    private_dir(dest)
    for name, value in files.items():
        f = dest / name
        f.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        create(f, value.encode(), 0o644)
    return {
        "export_sha256": sha(files["SHA256SUMS"].encode()),
        "files": len(files) - 1,
        "qualified": False,
    }


def fixture():
    salt = secrets.token_hex(8)
    return {
        "source": {"sample.go": "package sample\n// " + salt + "\n"},
        "editable": ["sample.go"],
        "task": "Synthetic input " + salt,
        "authority": {
            "kind": "synthetic",
            "revision": sha(salt.encode()),
            "effective_utc": "2001-01-01T00:00:00Z",
            "target_utc": "2002-01-01T00:00:00Z",
            "paragraph": "Synthetic boundary " + salt,
        },
        "W": [{"leaf": "TestGroup/Ordinary", "basis": "Synthetic input"}],
        "T": [{"leaf": "TestGroup/Boundary", "basis": "Synthetic boundary"}],
    }


def selftest():
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        base = Path(tmp)
        root = base / "demo"
        empty = init(root, "fixture")
        record = fixture()
        result = add(
            root, record, purpose="fixture", expected=empty["inventory_sha256"]
        )
        out = base / "anonymous"
        export(root, result["candidate_sha256"], out, result["inventory_sha256"])
        require(
            {str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()}
            == {"SHA256SUMS", "task.md", "source/sample.go"},
            "unexpected export",
        )
        require(b"boundary" not in (out / "task.md").read_bytes(), "leak")
        return {
            "purpose": "fixture",
            "candidates": 1,
            "qualified": False,
            "exported": 1,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("selftest")
    for cmd in ("init", "check", "import", "export"):
        p = commands.add_parser(cmd)
        p.add_argument("root", type=Path)
        if cmd == "init":
            p.add_argument("--private-persistent", required=True, action="store_true")
        else:
            p.add_argument("--expect", required=True)
        if cmd == "import":
            p.add_argument("file", type=Path)
        if cmd == "export":
            p.add_argument("candidate")
            p.add_argument("destination", type=Path)
            p.add_argument("--reviewed-public", required=True, action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "init":
            result = init(args.root, "intake")
        elif args.command == "check":
            result = check(args.root, args.expect)
        elif args.command == "import":
            result = ingest(args.root, args.file, args.expect)
        elif args.command == "export":
            result = export(args.root, args.candidate, args.destination, args.expect)
        else:
            result = selftest()
    except (ValueError, OSError, TypeError, RecursionError, RuntimeError):
        parser.exit(
            1,
            "Intake refused. Check isolation, schema, rights and pinned digests privately.\n",
        )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
