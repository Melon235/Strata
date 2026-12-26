"""Standard-library acceptance suite. Runs directly under python -I -B -S."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from delivery import bank, bootstrap, recount, release


class Scratch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)


class Publication(Scratch):
    def test_verified_denominators(self):
        report = recount.verify()
        self.assertEqual(
            report["calibration"]["events"],
            {"public_pass": 6928, "hidden_pass": 77, "parent_fail": 9, "leaf_fail": 13},
        )
        for name, good, compare in [
            ("sol", [6, 8], 6),
            ("flash", [3, 5], 2),
            ("closed", [0, 0], 0),
            ("supplement", [1, 2], 1),
            ("diagnosis", [5, 8], 7),
        ]:
            row = report["experiments"][name]
            self.assertEqual(row["comparable_pairs"], compare)
            self.assertEqual([row["arms"][a]["passed"] for a in recount.ARMS], good)
            self.assertFalse(row["full_design_gate"])
        self.assertEqual(report["experiments"]["closed"]["causes"]["not_started"], 15)
        self.assertEqual(
            report["experiments"]["diagnosis"]["two_repeat_pattern"], {"C": 1}
        )
        self.assertEqual(report["selection"]["supplement_checked"], 4312)
        self.assertEqual(report["selection"]["supplement_ranked"], 406)
        self.assertIsNone(report["selection"]["formal_n"])
        self.assertEqual(report["selection"]["real_requests"], 0)
        self.assertEqual(report["offline_fixture"]["positions"]["formal"], 16)

    def test_object_check_is_a_subset_of_the_eight_isolation_controls(self):
        simulation = recount.verify()["offline_fixture"]
        self.assertEqual(simulation["isolation_mock_calls"], 28)
        self.assertEqual(simulation["positive"], 8)
        self.assertEqual(simulation["cross_version_object_checks"], 4)
        self.assertEqual(simulation["negative"], 6)
        copy = shutil.copytree(recount.ROOT, self.work / "coverage")
        path = copy / "sources.json"
        data = json.loads(path.read_bytes())
        data["simulation"]["isolation"][0][0][4] = True
        path.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            recount.compute(copy)

    def test_accounting(self):
        report = recount.verify()
        self.assertEqual(report["final_probe_resumed"], 2)
        for account, n, missing, total, peak in [
            ("1", 431, 2, 10451413520, 12669776960),
            ("2", 399, 1, 7125804560, 9347931280),
        ]:
            a = report["accounts"][account]
            t = a["segments"]["total"]
            self.assertEqual(
                (t["requests"], t["unknown"], t["upper_nano"]), (n, missing, total)
            )
            self.assertEqual(t["held_nano"], missing * recount.RESERVE)
            self.assertEqual(a["peak_including_pending_nano"], peak)
        self.assertEqual(
            report["accounts"]["2"]["segments"]["preflight"]["requests"], 71
        )

    def test_third_attempt_requires_both_distinct_metered_chains_even_if_resealed(self):
        for mutation in (
            "ordinal",
            "shift_and_restate",
            "index",
            "threshold",
            "resume_input",
            "kind",
            "cross_arm",
            "cross_batch",
        ):
            with self.subTest(mutation=mutation):
                copy = shutil.copytree(recount.ROOT, self.work / mutation)
                meta = copy / "sources.json"
                data = json.loads(meta.read_bytes())
                native = data["probe_3"]["native"][0]
                if mutation == "ordinal":
                    native.update(compact=14, resumed=15)
                elif mutation == "shift_and_restate":
                    native.update(compact=14, resumed=15, compact_metered_input=120000)
                elif mutation == "index":
                    native.update(compact_ledger_row=53, resume_ledger_row=54)
                elif mutation == "threshold":
                    native["compact_metered_input"] += 1
                elif mutation == "resume_input":
                    native["resumed_metered_input"] += 1
                elif mutation == "cross_arm":
                    data["probe_3"]["oracle"][0] = native
                else:
                    path = copy / "charges.csv"
                    lines = path.read_text().splitlines()
                    # First charge of account 2 follows the 431 recorded in account 1.
                    if mutation == "kind":
                        lines[431 + 54] = lines[431 + 54].replace(
                            ",compact,", ",solve,"
                        )
                        lines[431 + 55] = lines[431 + 55].replace(
                            ",solve,", ",compact,"
                        )
                    else:
                        lines[431 + 55] = lines[431 + 55].replace(
                            ",probe_3,", ",probe_2,"
                        )
                    path.write_text("\n".join(lines) + "\n")
                meta.write_text(json.dumps(data))
                index = recount.manifest(copy)
                (copy / "SHA256SUMS").write_bytes(index)
                # Simulate reissuing the index and its trust pin. Require a semantic failure.
                with (
                    patch.object(recount, "PIN", hashlib.sha256(index).hexdigest()),
                    self.assertRaisesRegex(ValueError, "probe"),
                ):
                    recount.verify(copy)

    def test_missing_prevents_numeric_gate_with_three_other_qualifying_cases(self):
        rows = [
            r for r in recount.csv_data(recount.ROOT, "trials") if r["sample"] == "sol"
        ]
        for row in rows:
            row["status"] = "passed"
            row["parent_fail"] = row["leaf_fail"] = "0"
            if row["arm"] == "native" and row["case"] in ("1", "2", "4"):
                row["status"] = "contract_failure"
                row["leaf_fail"] = "1"
        self.assertTrue(recount.series("sol", rows)["full_design_gate"])
        spare = next(r for r in rows if r["case"] == "3" and r["arm"] == "native")
        for status in ("missing", recount.ERROR):
            spare.update(status=status, public_pass="0", hidden_pass="0", requests="0")
            result = recount.series("sol", rows)
            self.assertEqual(sum(result["two_repeat_pattern"].values()), 3)
            self.assertEqual(result["arms"]["oracle"]["passed"], 8)
            self.assertFalse(result["full_design_gate"])

    def test_provenance_scope(self):
        sources = json.loads((recount.ROOT / "sources.json").read_bytes())
        bindings = sources["provenance"]
        self.assertEqual(
            bindings["worker_reports_revision"],
            "cd5dcb860986c7a2d08a47b94ba40b66f379263b",
        )
        self.assertEqual(
            bindings["simulation_evidence"],
            "private_rehearsal_outside_investigation_index_aggregates_only",
        )
        for kind in ("worker_reports", "simulation_records"):
            self.assertEqual(len(set(bindings[kind])), 3)
            for key in bindings[kind]:
                self.assertRegex(sources["sha256"][key], r"^[a-f0-9]{64}$")

    def test_resealed_tampering_fails(self):
        copy = shutil.copytree(recount.ROOT, self.work / "facts")
        for name in recount.FILES:
            p = copy / name
            raw = p.read_bytes()
            p.write_bytes(raw + b" ")
            (copy / "SHA256SUMS").write_bytes(recount.manifest(copy))
            with self.assertRaises(ValueError):
                recount.verify(copy)
            p.write_bytes(raw)

    def test_schedule_and_usage_corruption_before_result_comparison(self):
        for k, (name, mutate) in enumerate(
            [
                ("trials", lambda rows: rows[:-1]),
                ("trials", lambda rows: rows + [rows[-1]]),
                (
                    "trials",
                    lambda rows: [
                        rows[0],
                        rows[1].replace(",native,", ",oracle,"),
                        *rows[2:],
                    ],
                ),
                ("charges", lambda rows: rows + [rows[-1]]),
                ("charges", lambda rows: rows[:-1]),
                (
                    "charges",
                    lambda rows: [
                        rows[0],
                        rows[1].replace("2228224000", "0"),
                        *rows[2:],
                    ],
                ),
                (
                    "charges",
                    lambda rows: [*rows[:-1], rows[-1].replace("supplement", "closed")],
                ),
            ]
        ):
            with self.subTest(k=k):
                copy = shutil.copytree(recount.ROOT, self.work / str(k))
                p = copy / (name + ".csv")
                p.write_text("\n".join(mutate(p.read_text().splitlines())) + "\n")
                with self.assertRaises(ValueError):
                    recount.compute(copy)

    def test_release_whitelist(self):
        for path in [
            ".orchestrator/internal.md",
            "data/snapshots/raw/x",
            "vendor/AtlasRAG/x",
            "eval/../private",
            "eval/.env",
            "tests/.git/info",
            "/root/secret",
            "../key",
        ]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                release.check_path(path)
        with self.assertRaises(ValueError):
            release.approved(("0" * 64 + "  README.md\n").encode() * 2)

    def test_deterministic_archive(self):
        source = {"README.md": (0o644, b"clean"), "docs/guide.md": (0o755, b"ok")}
        a = release.archive(source)
        self.assertEqual(a, release.archive(dict(reversed(list(source.items())))))
        with tarfile.open(fileobj=io.BytesIO(a)) as tar:
            for entry in tar:
                self.assertTrue(entry.isfile())
                mode, data = source[entry.name.split("/", 1)[1]]
                self.assertEqual(entry.mode, mode)
                self.assertEqual(tar.extractfile(entry).read(), data)
                self.assertEqual(entry.mtime, 0)

    def test_pinned_vendor(self):
        with (
            patch.object(
                bootstrap, "git", side_effect=[os.fsencode(self.work), b"0" * 40]
            ),
            self.assertRaisesRegex(ValueError, "revision"),
        ):
            bootstrap.verify_vendor(self.work)
        with (
            patch.object(
                bootstrap,
                "git",
                side_effect=[
                    os.fsencode(self.work),
                    bootstrap.ATLAS.encode(),
                    b"dirty",
                ],
            ),
            self.assertRaisesRegex(ValueError, "modifications"),
        ):
            bootstrap.verify_vendor(self.work)

    def test_no_credential_or_subprocess_access_in_public_path(self):
        code = """
import sys, runpy
def audit(event, args):
    if event.startswith(('socket.', 'subprocess.')): raise RuntimeError(event)
    if event=='open' and isinstance(args[0], str) and any(
            p in args[0] for p in ('/.codex/', '/.dsh/', '/.ssh/', '/.aws/', '-private/')):
        raise RuntimeError(event)
sys.addaudithook(audit)
for name,args in [('recount',[]),('bank',['selftest']),('bootstrap',['probe'])]:
    sys.argv=['delivery/'+name+'.py',*args]
    runpy.run_path(sys.argv[0],run_name='__main__')
"""
        subprocess.run(
            [sys.executable, "-I", "-B", "-S", "-c", code],
            cwd=bootstrap.PROJECT,
            env={"PATH": os.defpath, "HOME": str(self.work)},
            stdout=subprocess.DEVNULL,
            check=True,
        )


class Intake(Scratch):
    def setUp(self):
        super().setUp()
        self.root = self.work / "staging"
        self.empty = bank.init(self.root, "fixture")["inventory_sha256"]

    def test_single_use(self):
        with self.assertRaises(FileExistsError):
            bank.init(self.root, "fixture")
        with self.assertRaises(ValueError):
            bank.init(self.work / "live", "intake")
        with self.assertRaises(ValueError):
            bank.add(self.root, bank.fixture(), purpose="intake", expected=self.empty)
        self.assertFalse(bank.check(self.root, self.empty)["qualified"])

    def test_private_import_and_anonymous_export(self):
        # Simulate persistent storage with a temp fixture only in this test.
        with patch.object(bank, "TEMP_DIRS", ()):
            root = self.work / "controlled"
            digest = bank.init(root, "intake")["inventory_sha256"]
            record = bank.fixture()
            record["source"]["lib/public_test.go"] = "package lib\n"
            src = self.work / "input.json"
            bank.create(src, bank.canonical(record))
            state = bank.ingest(root, src, digest)
            self.assertFalse(state["qualified"])
            with self.assertRaises(ValueError):
                bank.ingest(root, src, digest)
            with self.assertRaises(FileExistsError):
                bank.ingest(root, src, state["inventory_sha256"])
            key = state["candidate_sha256"]
            out = self.work / "anon"
            bank.export(root, key, out, state["inventory_sha256"])
            with self.assertRaises(FileExistsError):
                bank.export(root, key, out, state["inventory_sha256"])
            public = (out / "task.md").read_text()
            self.assertIn("0644 sample.go", public)
            self.assertTrue(public.endswith(record["task"]))
            self.assertNotIn("Synthetic boundary", public)
            self.assertNotIn(key, public)
            for line in (out / "SHA256SUMS").read_text().splitlines():
                digest, name = line.split("  ")
                self.assertEqual(
                    hashlib.sha256((out / name).read_bytes()).hexdigest(), digest
                )
                self.assertEqual(os.stat(out / name).st_mode & 0o777, 0o644)
            self.assertEqual(
                sorted(p.name for p in out.iterdir()),
                ["SHA256SUMS", "source", "task.md"],
            )
            (root / (key + ".json")).unlink()
            with self.assertRaises(ValueError):
                bank.check(root, state["inventory_sha256"])

    def test_bad_authority_and_roles(self):
        for change in [
            lambda x: x.update(W=[]),
            lambda x: x.update(T=[]),
            lambda x: x["T"][0].update(leaf=x["W"][0]["leaf"]),
            lambda x: x["T"][0].update(basis="not cited"),
            lambda x: x["W"][0].update(basis="not stated"),
            lambda x: x.update(answers="extra"),
            lambda x: x["authority"].update(effective_utc="2003-01-01T00:00:00Z"),
            lambda x: x.update(task=x["task"] + " " + x["T"][0]["basis"]),
            lambda x: x.update(editable=["unlisted.go"]),
            lambda x: (
                x["source"].update({"x_test.go": "package x\n"})
                or x.update(editable=["x_test.go"])
            ),
            lambda x: x["source"].update({"main.go": "password: dummy"}),
            lambda x: x["source"].update({"sample.go": "// TestGroup/Boundary"}),
        ]:
            record = bank.fixture()
            change(record)
            with self.assertRaises(ValueError):
                bank.validate(record)
        with self.assertRaises(ValueError):
            json.loads('{"a":0,"a":1}', object_pairs_hook=bank.unique)

    def test_private_markers_block_admission_and_existing_exports(self):
        # Use the real importer, simulating persistent storage only in the test.
        with patch.object(bank, "TEMP_DIRS", ()):
            self.check_private_markers()

    def check_private_markers(self):
        root = self.work / "controlled"
        empty = bank.init(root, "intake")["inventory_sha256"]
        for channel in (
            "filename",
            "editable",
            "directory",
            "task_revision",
            "code_revision",
            "path_revision",
            "editable_revision",
            "effective_utc",
            "target_utc",
            "scope",
            "manifest",
            "witness_path",
        ):
            with self.subTest(channel=channel):
                record = bank.fixture()
                auth = record["authority"]
                revision = auth["revision"]
                marker = "sk-" + "x" * 18
                source = record["source"]
                if channel in {"filename", "editable", "directory"}:
                    suffix = "/example.go" if channel == "directory" else ".go"
                    name = "lib/" + marker + suffix
                    source[name] = "package sample\n"
                    if channel == "editable":
                        record["editable"].append(name)
                elif channel == "task_revision":
                    record["task"] += " " + revision
                elif channel == "code_revision":
                    source["sample.go"] += "// " + revision.upper()
                elif channel in {"path_revision", "editable_revision"}:
                    name = "lib/" + revision + ".go"
                    source[name] = "package sample\n"
                    if channel == "editable_revision":
                        record["editable"].append(name)
                elif channel in {"effective_utc", "target_utc"}:
                    record["task"] += " " + auth[channel]
                elif channel == "scope":
                    record["T"][0]["basis"] = "0644 sample.go"
                    auth["paragraph"] += " 0644 sample.go"
                elif channel == "manifest":
                    auth["revision"] = bank.sha(source["sample.go"].encode())
                else:
                    source[record["W"][0]["leaf"] + ".go"] = "package sample\n"

                raw = bank.canonical(record)
                src = self.work / (channel + ".json")
                bank.create(src, raw)
                with self.assertRaises(ValueError):
                    bank.ingest(root, src, empty)
                self.assertEqual(bank.check(root, empty)["candidates"], 0)
                # Even a correctly sealed record from a previous importer must be checked.
                key = bank.sha(raw)
                name = key + ".json"
                candidate = root / name
                bank.create(candidate, raw)
                header = bank.sha((root / "bank.json").read_bytes())
                seal = bank.sha(bank.canonical({"bank.json": header, name: key}))
                out = self.work / "anonymous"
                with self.assertRaisesRegex(ValueError, "sensitive|authority|exposed"):
                    bank.check(root, seal)
                with self.assertRaisesRegex(ValueError, "sensitive|authority|exposed"):
                    bank.export(root, key, out, seal)
                self.assertFalse(out.exists())
                candidate.unlink()

    def test_import_requires_strict_utf8(self):
        with patch.object(bank, "TEMP_DIRS", ()):
            root = self.work / "controlled"
            empty = bank.init(root, "intake")
            record = bank.fixture()
            record["task"] += " 测试中文任务"
            record["source"]["sample.go"] += "// 中文源码\n"
            payload = bank.canonical(record)
            bad = {
                encoding: payload.decode().encode(encoding)
                for encoding in ("utf-16", "utf-32", "utf-8-sig")
            }
            bad["broken"] = payload.replace("中文".encode(), b"\xff", 1)
            bad["duplicate"] = b'{"task":"duplicate",' + payload[1:]
            for name, raw in bad.items():
                with self.subTest(name=name):
                    src = self.work / (name + ".json")
                    bank.create(src, raw)
                    with self.assertRaises(ValueError):
                        bank.ingest(root, src, empty["inventory_sha256"])
                    self.assertEqual(bank.check(root), empty)
            src = self.work / "utf8.json"
            bank.create(src, payload)
            state = bank.ingest(root, src, empty["inventory_sha256"])
            out = self.work / "anonymous"
            bank.export(root, state["candidate_sha256"], out, state["inventory_sha256"])
            self.assertTrue(
                (out / "task.md").read_bytes().endswith(record["task"].encode())
            )
            self.assertEqual(
                (out / "source/sample.go").read_bytes(),
                record["source"]["sample.go"].encode(),
            )

    def test_export_name_cannot_disclose_private_bindings(self):
        record = bank.fixture()
        state = bank.add(self.root, record, purpose="fixture", expected=self.empty)
        key, seal = state["candidate_sha256"], state["inventory_sha256"]
        for marker in (key, seal, record["authority"]["revision"], "sk-" + "x" * 18):
            out = self.work / ("anonymous-" + marker.upper())
            with self.subTest(), self.assertRaises(ValueError):
                bank.export(self.root, key, out, seal)
            self.assertFalse(out.exists())

    def test_git_links_and_modes(self):
        nested = self.work / "nested"
        nested.mkdir(mode=0o700)
        (nested / ".git").mkdir()
        with self.assertRaises(ValueError):
            bank.init(nested / "inside", "fixture")
        alias = self.work / "link"
        alias.symlink_to(self.root, target_is_directory=True)
        for path in [alias, alias / "child", self.work / "missing" / ".." / "other"]:
            with self.assertRaises(ValueError):
                bank.init(path, "fixture")
        meta = self.root / "bank.json"
        meta.chmod(0o644)
        with self.assertRaises(ValueError):
            bank.check(self.root)
        meta.chmod(0o600)
        os.link(meta, self.work / "hard")
        with self.assertRaises(ValueError):
            bank.check(self.root)
        (self.work / "hard").unlink()
        (self.root / "extra").symlink_to(meta)
        with self.assertRaises(ValueError):
            bank.check(self.root)

    def test_unsafe_files(self):
        for path in (
            "../main.go",
            ".git/evil.go",
            "/abs.go",
            "x\\a.go",
            "./x.go",
            "x//a.go",
            "notes.md",
            "private.env",
        ):
            record = bank.fixture()
            record["source"][path] = "package fixture\n"
            with self.subTest(path=path), self.assertRaises(ValueError):
                bank.validate(record)


if __name__ == "__main__":
    unittest.main()
