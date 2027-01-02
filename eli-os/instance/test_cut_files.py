#!/usr/bin/env python3
"""A synced folder can hold half a file. None of it may be restored as if it were whole, and what is in the
local runtime stays as it is. Every test runs snapshot.py as a program, in throwaway folders."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import snapshot

HERE = Path(__file__).resolve().parent
GIT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_NOSYSTEM": "1"}


class CutFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.core, self.repo = self.root / "core", self.root / "repo"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "ELI_"))}
        self.env = {**env, **GIT, "HOME": str(self.root), "USERPROFILE": str(self.root), "ELI_CORE": str(self.core)}
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True, env=self.env)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=self.env)

    def runtime(self, name):
        path = self.root / name
        path.mkdir(exist_ok=True)
        return path

    def tool(self, where, *args, at=None):
        """Returns the exit code, what it printed, and what it said. `at` is the time it is given, as a stamp."""
        code = f"import sys; sys.path.insert(0, {str(HERE)!r}); import snapshot\n"
        if at:
            code += f"snapshot.stamp = lambda: {at!r}\n"
        r = subprocess.run([sys.executable, "-c", f"{code}sys.exit(snapshot.main(['snapshot.py', *sys.argv[1:]]))", *args],
                           env={**self.env, "ELI_RUNTIME": str(self.runtime(where))}, capture_output=True, text=True)
        return r.returncode, r.stdout, r.stderr

    def fill(self, where, rows, name="eli_memory"):
        con = sqlite3.connect(self.runtime(where) / f"{name}.db")
        con.execute("CREATE TABLE IF NOT EXISTS m (id INTEGER PRIMARY KEY, body TEXT)")
        con.executemany("INSERT INTO m (body) VALUES (?)", [(f"record {n} " + "x" * 300,) for n in range(rows)])
        con.commit()
        con.close()

    def rows(self, where, name="eli_memory"):
        con = sqlite3.connect(self.runtime(where) / f"{name}.db")
        try:
            return [b for (b,) in con.execute("SELECT body FROM m ORDER BY id")]
        finally:
            con.close()

    def snapshot(self, where, day):
        at = f"2027010{day}T000000Z"
        code, out, err = self.tool(where, "snapshot", "--repo", str(self.repo), at=at)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def restore(self, where, *args):
        code, out, err = self.tool(where, "restore", *args)
        return code, json.loads(out), err

    def damages(self, good):
        """Each way a file may come out wrong. Only the last keeps its size."""
        for keep in (0, 7, len(good) // 2, len(good) - 4096, len(good) - 100, len(good) - 20, len(good) - 1):
            if 0 <= keep < len(good):
                yield f"cut to {keep}", good[:keep]
        yield "one byte changed", good[:len(good) * 3 // 4] + b"\x7f" + good[len(good) * 3 // 4 + 1:]

    def test_a_cut_database_is_never_restored_and_the_live_one_is_not_touched(self):
        for rows in (1, 5, 40, 200):
            with self.subTest(rows=rows):
                self.core = self.root / f"core{rows}"
                self.env["ELI_CORE"] = str(self.core)
                self.fill(f"a{rows}", rows)
                name, = self.snapshot(f"a{rows}", 1)["dbs"]
                copy, want = self.core / "state" / name, self.rows(f"a{rows}")
                good = copy.read_bytes()
                live = self.runtime(f"live{rows}")
                self.fill(live.name, 3)
                before = (live / "eli_memory.db").read_bytes()
                for n, (how, data) in enumerate(self.damages(good)):
                    with self.subTest(how=how):
                        copy.write_bytes(data)
                        new = self.runtime(f"new{rows}-{n}")
                        code, out, _ = self.restore(new.name)
                        self.assertEqual((code, out["restored"]), (1, []), out)
                        self.assertIn(f"{name}: the snapshot is damaged", out["failed"][0])
                        self.assertEqual(list(new.glob("*.db")), [])
                        code, out, _ = self.restore(live.name, "--force")
                        self.assertEqual((code, out["restored"], out["saved_aside"]), (1, [], []))
                        self.assertEqual((live / "eli_memory.db").read_bytes(), before)
                        self.assertEqual([p.name for p in live.iterdir()], ["eli_memory.db"])
                copy.write_bytes(good)
                self.assertEqual(self.restore(f"end{rows}")[0], 0)
                self.assertEqual(self.rows(f"end{rows}"), want)

    def test_an_older_good_copy_is_taken_and_named(self):
        self.fill("a", 5)
        old, = self.snapshot("a", 1)["dbs"]
        want = self.rows("a")
        self.fill("a", 5)
        new, = self.snapshot("a", 2)["dbs"]
        copy = self.core / "state" / new
        copy.write_bytes(copy.read_bytes()[:-20])
        for where in ("b", "a"):  # a new machine, and the same one after a loss
            (self.runtime(where) / "eli_memory.db").unlink(missing_ok=True)
            code, out, err = self.restore(where)
            self.assertEqual((code, out["restored"]), (0, [f"{old} -> eli_memory.db"]))
            self.assertIn(f"warn: {new}: the snapshot is damaged: it has", err)
            self.assertIn(f"An older one was taken instead: {old}", err)
            self.assertEqual(self.rows(where), want)

    def test_a_cut_copy_from_before_there_were_sums_is_refused_too(self):
        for rows in (1, 3, 5, 40, 120):
            with self.subTest(rows=rows):
                self.core = self.root / f"core{rows}"
                self.env["ELI_CORE"] = str(self.core)
                self.fill(f"a{rows}", rows, "other")
                self.fill(f"a{rows}", rows)
                names = self.snapshot(f"a{rows}", 1)["dbs"]
                for p in (self.core / "sums").iterdir():
                    p.unlink()
                for cut in (1, 20, 1000, 4096):
                    for name in names:
                        copy = self.core / "state" / name
                        good = copy.read_bytes()
                        copy.write_bytes(good[:-cut])
                        code, out, _ = self.restore(f"n{rows}-{cut}-{name[6:9]}")
                        self.assertEqual(code, 1)
                        self.assertIn(f"{name}: the snapshot is damaged", "".join(out["failed"]))
                        self.assertEqual(len(out["restored"]), 1)
                        copy.write_bytes(good)

    def test_a_damaged_log_or_manifest_is_named_by_restore_and_status(self):
        self.fill("a", 5)
        log = self.runtime("a") / "telemetry.jsonl"
        log.write_text('{"n": 1}\n' * 50)
        old, = self.snapshot("a", 1)["telemetry"]
        log.write_text('{"n": 1}\n' * 99)
        new, = self.snapshot("a", 2)["telemetry"]
        self.assertEqual(self.tool("a", "status")[0], 0)
        for file, says in ((self.core / "telemetry" / new, f"The newest good one: {old}"),
                           (self.core / "instance.json", "instance.json: it is damaged")):
            good = file.read_bytes()
            for n, (how, data) in enumerate(self.damages(good)):
                if file.suffix == ".json" and how == "one byte changed":
                    continue  # it is checked for being whole only, and a person may edit it
                with self.subTest(file=file.name, how=how):
                    file.write_bytes(data)
                    code, out, _ = self.restore(f"new-{file.suffix[1:]}-{n}")
                    self.assertEqual((code, len(out["restored"])), (1, 1))  # the database is there
                    self.assertIn(says, "".join(out["failed"]))
                    code, _, err = self.tool("a", "status")
                    self.assertEqual(code, 1)
                    self.assertIn(f"warn: {file.name}", err)
            file.write_bytes(good)
        self.assertEqual(self.restore("last")[0], 0)

    def test_a_note_that_lost_its_end_is_shown_with_a_warning(self):
        note = self.root / "note.md"
        note.write_text("do this first\nthen that\n")
        self.assertEqual(self.tool("a", "handoff", "--write", str(note))[0], 0)
        self.assertEqual(self.tool("a", "handoff", "--read")[2], "")
        saved, = (self.core / "handoffs").iterdir()
        saved.write_text("do this")
        code, out, err = self.tool("a", "handoff", "--read")
        self.assertEqual((code, out), (0, "do this\n"))
        self.assertIn(f"warn: {saved.name} may not be whole", err)

    def test_a_damaged_sum_blames_no_good_copy(self):
        self.fill("a", 5)
        name, = self.snapshot("a", 1)["dbs"]
        file = self.core / "sums" / f"{name}.sha256"
        good = file.read_bytes()
        for n, data in enumerate((b"", good[:30], good[:-1], b"\xff\xfe" + good)):
            file.write_bytes(data)
            self.assertEqual(self.restore(f"n{n}")[0], 0)

    def test_sums_go_when_their_files_do(self):
        self.fill("a", 5)
        (self.runtime("a") / "telemetry.jsonl").write_text("{}\n")
        for day in range(1, 9):
            self.fill("a", 1)
            self.snapshot("a", day)
        made = {p.name for d in ("state", "telemetry") for p in (self.core / d).iterdir()}
        self.assertEqual({p.stem for p in (self.core / "sums").iterdir()}, made)

    def test_only_old_leftovers_of_runs_that_were_killed_are_removed(self):
        self.fill("a", 1)
        self.snapshot("a", 1)
        a, old = self.runtime("a"), time.time() - 2 * 24 * 60 * 60
        gone = [self.core / "state" / "tmpab12cd_3.part", self.core / "tmpab12cd_3.part", a / "tmpab12cd_3.part",
                a / "check-ab12cd_3"]
        stays = [self.core / "state" / "tmpab12cd_4.part", self.core / "state" / "mine.part", a / "tmpab12cd_3.txt",
                 a / "check-mine-too", a / "replaced-20270101T000000Z-ab12cd_3"]
        for p in gone + stays:
            if p.suffix:
                p.write_text("x")
            else:
                (p / "r" / "objects").mkdir(parents=True)
                (p / "r" / "objects" / "ab").write_text("x")
                (p / "r" / "objects" / "ab").chmod(0o400)
            if p != stays[0]:
                os.utime(p, (old, old))
        self.snapshot("a", 2)
        self.assertEqual([p.name for p in gone if p.exists()], [])
        self.assertEqual([p.name for p in stays if not p.exists()], [])

    def test_a_kill_between_the_bundle_and_its_fingerprint_leaves_one_that_fits(self):
        self.fill("a", 1)
        self.snapshot("a", 1)
        runtime = self.runtime("a")
        for step in range(1, 5):  # each rename of the bundle's part: both fingerprints, the bundle, the new one
            subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "--allow-empty", "-m", str(step)],
                           check=True, env=self.env)
            done, real = [], snapshot.atomic_publish

            def publish(tmp, dest):
                done.append(dest.name)
                if len(done) == step:
                    raise KeyboardInterrupt
                return real(tmp, dest)
            with mock.patch.dict(os.environ, self.env), mock.patch.object(snapshot, "atomic_publish", publish), \
                    mock.patch("sys.stderr"):
                try:
                    snapshot.snapshot_repo(self.core, runtime, self.repo)
                except KeyboardInterrupt:
                    pass
            self.assertIn("checked: it fits", snapshot.check_bundle(self.core, runtime), done)
        self.assertEqual(len(done), 3)
        bundle, = (self.core / "repo").glob("*.bundle")
        bundle.write_bytes(bundle.read_bytes() + b"x")  # someone else's change is still seen, and not blessed
        self.assertIn("CHANGED", snapshot.check_bundle(self.core, runtime))


if __name__ == "__main__":
    unittest.main()
