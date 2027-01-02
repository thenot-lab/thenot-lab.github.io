#!/usr/bin/env python3
"""The default backup must hold the memory database, and must not pass when it doesn't.

Before 2027-01-01 memory.py kept its database inside the repo while snapshot.py looked in
the runtime folder, so a backup reported "dbs": [] and exited 0. Runs both real programs
from a throwaway copy of the repo. HOME and every ELI_ folder are throwaway too.
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ELI_OS = Path(__file__).resolve().parents[1]
# The real command, with a clock that moves between runs: two in one second share a file name.
# A test that sets self.host runs it as that machine.
SNAPSHOT = ("import sys, snapshot; now = sys.argv.pop(1); snapshot.stamp = lambda: now; "
            "name = sys.argv.pop(1); snapshot.host = (lambda: name) if name else snapshot.host; "
            "sys.exit(snapshot.main(sys.argv))")


class BackupFindsMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo, self.core = self.root / "repo" / "eli-os", self.root / "core"
        for f in ("instance/snapshot.py", "instance/bootstrap.ps1", "memory/memory.py", "memory/policy_seed.json"):
            (self.repo / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ELI_OS / f, self.repo / f)
        self.old = self.repo / "memory" / "eli_memory.db"
        self.runtime = self.root / "runtime"
        self.db = self.runtime / "eli_memory.db"
        self.runs, self.host = 0, ""
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("ELI_", "GIT_")) and k != "LOCALAPPDATA"}
        self.env.update(HOME=str(self.root), USERPROFILE=str(self.root), GIT_CONFIG_NOSYSTEM="1",
                        ELI_CORE=str(self.core), ELI_RUNTIME=str(self.runtime))
        for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                      "commit", "-q", "--allow-empty", "-m", "start"]):
            subprocess.run(["git", *args], cwd=self.repo.parent, env=self.env, check=True)

    def python(self, folder, code, *args):
        return subprocess.run([sys.executable, "-c", code, *args], cwd=self.repo / folder,
                              env=self.env, capture_output=True, text=True)

    def remember(self, text, ok=True, then=""):
        r = self.python("memory", "import os, sys, memory; c = memory.connect(); "
                        "c.execute('PRAGMA wal_autocheckpoint=0'); memory.LongTermStore(c)"
                        ".write('p', 'decision', 't', sys.argv[1]); " + then, text)
        self.assertEqual(r.returncode == 0, ok, r.stderr)
        return r.stderr

    def run_snapshot(self):
        self.runs += 1
        return self.python("instance", SNAPSHOT, f"20270101T{self.runs:06}Z", self.host, "snapshot")

    def snapshot(self, ok=True):
        r = self.run_snapshot()
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        self.assertEqual("BACKUP INCOMPLETE" in r.stderr, not ok, r.stderr)
        return json.loads(r.stdout), r.stderr

    def other_db(self, name):
        self.runtime.mkdir(exist_ok=True)
        con = sqlite3.connect(self.runtime / name)
        con.execute("CREATE TABLE t (v TEXT)")
        con.commit()
        con.close()

    def lose(self, start_again=True):
        for f in self.runtime.glob("eli_memory.db*"):
            f.unlink()
        if start_again:
            r = self.python("memory", "import memory; memory.connect().close()")
            self.assertEqual(r.returncode, 0, r.stderr)

    def link(self, path, target):
        try:
            path.symlink_to(target)
        except OSError:  # Windows, without the right to make links
            self.skipTest("can't make a symlink here")

    def saved(self, kind, prefix=""):
        return sorted(p.name for p in (self.core / kind).glob(prefix + "*"))

    def texts(self, path):
        con = sqlite3.connect(path)
        try:
            return [r[0] for r in con.execute("SELECT text FROM long_term ORDER BY created_at")]
        finally:
            con.close()

    def test_memory_written_by_default_is_in_the_default_backup(self):
        for name, env, folder in (
                ("ELI_RUNTIME", {"ELI_RUNTIME": str(self.root / "a")}, self.root / "a"),
                ("LOCALAPPDATA", {"LOCALAPPDATA": str(self.root / "b")}, self.root / "b" / "EliOS"),
                ("home", {}, self.root / ".eli-os"),
                ("empty", {"ELI_RUNTIME": "", "LOCALAPPDATA": "", "ELI_MEMORY_DB": ""},
                 self.root / ".eli-os")):
            with self.subTest(name):
                self.env.pop("ELI_RUNTIME", None)
                self.env.pop("LOCALAPPDATA", None)
                self.env.update(env, ELI_CORE=str(self.root / f"core-{name}"))
                self.remember(f"kept by {name}")
                self.assertTrue((folder / "eli_memory.db").exists())
                out, _ = self.snapshot()
                self.assertEqual(len(out["dbs"]), 1)
                saved = self.root / f"core-{name}" / "state" / out["dbs"][0]
                self.assertIn(f"kept by {name}", self.texts(saved))
        self.assertEqual(list(self.repo.rglob("*.db")), [])

    def test_a_backup_without_a_database_fails_and_keeps_the_good_ones(self):
        _, err = self.snapshot(ok=False)
        self.assertIn("On a new machine that is expected", err)
        self.assertFalse((self.core / "instance.json").exists())

        self.remember("good")
        good = self.snapshot()[0]["dbs"]
        manifest = (self.core / "instance.json").read_text()
        self.db.unlink()
        (self.runtime / "telemetry.jsonl").write_text("{}\n")
        for _ in range(7):  # more than KEEP_PER_HOST
            out, err = self.snapshot(ok=False)
        self.assertEqual(out["dbs"], [])
        self.assertEqual(len(out["telemetry"]), 1)  # what there is, is still saved
        self.assertIn("1 database backup(s) made earlier are untouched", err)
        self.assertEqual([p.name for p in (self.core / "state").iterdir()], good)
        self.assertEqual((self.core / "instance.json").read_text(), manifest)

    def test_a_database_in_the_old_place_stops_both_until_it_is_moved(self):
        self.env["ELI_MEMORY_DB"] = str(self.old)
        self.remember("from before")
        del self.env["ELI_MEMORY_DB"]
        before = self.old.read_bytes()

        self.assertIn("still in its old place", self.remember("new", ok=False))
        self.assertFalse(self.runtime.exists())  # no empty second database
        out, err = self.snapshot(ok=False)
        self.assertEqual(out["dbs"], [])
        self.assertIn(str(self.old), err)
        self.assertNotIn("On a new machine", err)
        self.assertEqual(self.old.read_bytes(), before)

        shutil.copy(self.old, self.db)
        self.assertIn("two memory databases", self.remember("new", ok=False))
        self.snapshot(ok=False)
        self.assertEqual(self.old.read_bytes(), before)

        self.old.unlink()
        self.remember("new")
        self.snapshot()
        self.assertEqual(self.texts(self.db), ["from before", "new"])

    def test_eli_memory_db_wins_and_is_reported_when_backups_miss_it(self):
        self.remember("in the runtime folder")
        elsewhere = self.root / "elsewhere.db"
        self.env["ELI_MEMORY_DB"] = str(elsewhere)
        self.remember("elsewhere")
        self.assertEqual(self.texts(elsewhere), ["elsewhere"])
        out, err = self.snapshot(ok=False)
        self.assertEqual(len(out["dbs"]), 1)  # the one it can reach is still saved
        self.assertIn(str(elsewhere), err)
        self.env["ELI_MEMORY_DB"] = str(self.runtime / "mine.db")
        self.remember("mine")
        self.assertEqual(len(self.snapshot()[0]["dbs"]), 2)

    def test_another_database_does_not_stand_in_for_the_memory_one(self):
        self.other_db("notes.db")
        out, err = self.snapshot(ok=False)
        self.assertEqual(len(out["dbs"]), 1)  # notes.db is still saved
        self.assertIn(f"there is no memory database at {self.db}", err)
        self.assertIn("On a new machine that is expected", err)
        self.assertFalse((self.core / "instance.json").exists())
        self.remember("now there is one")
        self.assertEqual(len(self.snapshot()[0]["dbs"]), 2)
        self.env["ELI_MEMORY_DB"] = str(self.runtime / "gone.db")
        self.assertIn(f"there is no memory database at {self.runtime / 'gone.db'}", self.snapshot(ok=False)[1])

    def test_a_database_without_tables_is_no_backup_and_pushes_none_out(self):
        self.remember("good")
        good = self.snapshot()[0]["dbs"]
        content = self.db.read_bytes()
        self.db.unlink()
        con = sqlite3.connect(self.root / "bare.db")
        con.execute("PRAGMA user_version=1")  # a sound file with a header and nothing else
        con.close()
        for hollow in (b"", (self.root / "bare.db").read_bytes()):
            self.db.write_bytes(hollow)
            for _ in range(5):
                out, err = self.snapshot(ok=False)
                self.assertEqual(out["dbs"], [])
                self.assertIn(f"{self.db} has no tables", err)
            self.assertEqual(self.saved("state"), good)
        self.assertEqual(self.texts(self.core / "state" / good[0]), ["good"])

        self.db.write_bytes(content)
        (self.runtime / "notes.db").touch()  # any database that went empty is reported
        out, err = self.snapshot(ok=False)
        self.assertEqual(len(out["dbs"]), 1)
        self.assertIn("notes.db has no tables", err)

    def test_a_fresh_empty_database_does_not_push_out_the_real_one(self):
        self.remember("worth keeping")
        good = self.snapshot()[0]["dbs"]
        self.lose()
        for _ in range(7):
            out, err = self.snapshot(ok=False)
            self.assertEqual(out["dbs"], [])
            self.assertIn("is empty and its newest backup isn't", err)
        self.assertEqual(self.saved("state"), good)
        self.remember("new start")  # a database with rows in it is saved again
        self.snapshot()
        self.assertEqual(len(self.saved("state")), 2)

    def test_rows_removed_while_the_copy_is_made_do_not_let_an_empty_one_in(self):
        self.remember("worth keeping")
        good = self.snapshot()[0]["dbs"]
        code = ("import sqlite3; from pathlib import Path; real = sqlite3.connect\n"
                "class C(sqlite3.Connection):\n"
                "    def execute(self, sql, *a):\n"
                "        if sql.startswith('VACUUM'):\n"
                "            c = real(db); c.execute('DELETE FROM long_term'); c.commit(); c.close()\n"
                "        return super().execute(sql, *a)\n"
                "import sys, snapshot; db = Path(sys.argv[2])\n"
                "sqlite3.connect = lambda p, **k: real(p, factory=C, **k)\n"
                "saved, skipped = snapshot.snapshot_dbs(Path(sys.argv[1]), db.parent, db)\n"
                "assert not saved and 'is empty' in skipped[db], (saved, skipped)")
        r = self.python("instance", code, str(self.core), str(self.db))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.saved("state"), good)

    def test_an_empty_database_is_held_against_the_newest_backup_of_any_machine(self):
        self.lose()
        self.host = "zeta"
        self.snapshot()  # an empty one, last by name and first by time
        self.remember("worth keeping")
        self.host = "alpha"
        self.snapshot()
        good = self.saved("state")
        self.lose()
        for self.host in ("alpha", "zeta", "renamed"):
            with self.subTest(self.host):
                self.assertIn("is empty and its newest backup isn't", self.snapshot(ok=False)[1])
                self.assertEqual(self.saved("state"), good)
        self.lose(start_again=False)  # what the message says to do
        r = self.python("instance", SNAPSHOT, "", "", "restore")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.texts(self.db), ["worth keeping"])

        self.lose()
        for name in good:  # and if it was emptied on purpose
            (self.core / "state" / name).replace(self.root / name)
        self.snapshot()

    def test_a_newest_backup_that_cannot_be_read_does_not_let_an_empty_one_in(self):
        self.remember("worth keeping")
        older, newest = [self.core / "state" / self.snapshot()[0]["dbs"][0] for _ in range(2)]
        content = newest.read_bytes()
        self.lose()
        for junk in (b"", b"x", b"not a database" * 100, content[:5000], None):
            with self.subTest(junk=junk and junk[:20]):
                newest.unlink()
                newest.mkdir() if junk is None else newest.write_bytes(junk)
                before = sorted(self.root.rglob("*"))
                self.assertIn("or that one can't be read", self.snapshot(ok=False)[1])
                self.assertEqual(sorted(self.root.rglob("*")), before)
        newest.rmdir()
        self.assertIn("is empty", self.snapshot(ok=False)[1])  # the next one counts now

    def test_looking_at_a_backup_leaves_nothing_beside_it(self):
        self.remember("worth keeping")
        good = self.snapshot()[0]["dbs"]
        # copied by hand, so in WAL mode: opened in place and read-only, this kind leaves -wal and -shm
        (self.core / "state" / good[0]).write_bytes(self.db.read_bytes())
        self.lose()
        self.snapshot(ok=False)
        self.assertEqual(self.saved("state"), good)

    def test_only_the_memory_database_is_read_for_lost_rows(self):
        self.remember("a")
        self.other_db("search.db")
        con = sqlite3.connect(self.runtime / "search.db")
        con.execute("PRAGMA writable_schema=ON")  # as a table of an extension that isn't loaded here
        con.execute("INSERT INTO sqlite_master VALUES ('table', 'v', 'v', 0, "
                    "'CREATE VIRTUAL TABLE v USING not_loaded(x)')")
        con.commit()
        con.close()
        for _ in range(2):
            self.assertEqual(len(self.snapshot()[0]["dbs"]), 2)

    def test_tidying_up_leaves_other_databases_and_machines_alone(self):
        self.remember("a")
        self.other_db("eli_memory-box.db")  # as a sync conflict on the machine "box" names it
        for self.host in ("other", "box"):
            for _ in range(7):
                named = self.snapshot()[0]["dbs"]
                self.assertEqual(len(named), 2)
                self.assertLessEqual(set(named), set(self.saved("state")))
        for prefix in ("eli_memory-other_", "eli_memory-box_", "eli_memory-box-other_", "eli_memory-box-box_"):
            self.assertEqual(len(self.saved("state", f"state-{prefix}")), 5, prefix)

    def test_the_largest_backup_outlives_a_week_of_small_ones(self):
        self.remember("years of memory " * 1800)
        (self.runtime / "telemetry.jsonl").write_text("{}\n" * 1000)
        for _ in range(6):
            self.snapshot()
        big = self.saved("state")[-1]
        self.lose()
        (self.runtime / "telemetry.jsonl").write_text("{}\n")
        for day in range(7):
            self.remember(f"day {day}")
            self.snapshot()
        self.assertEqual(len(self.saved("state")), 6)
        self.assertEqual(self.texts(self.core / "state" / big), ["years of memory " * 1800])
        self.assertEqual(len(self.saved("telemetry")), 5)

    def test_the_command_for_a_new_machine_works_as_written(self):
        err = self.snapshot(ok=False)[1]
        folder, command = re.search(r"go to the folder (.+) and run: (.+)", err).groups()
        r = subprocess.run(command, shell=True, cwd=folder, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.snapshot()[0]["dbs"]), 1)
        self.env["ELI_MEMORY_DB"] = str(self.root / "no such folder" / "m.db")  # it would fail for this one
        self.assertNotIn("and run:", self.snapshot(ok=False)[1])

    def test_a_database_that_was_always_empty_is_saved(self):
        self.remember("a")
        self.other_db("notes.db")
        for _ in range(2):
            self.snapshot()
        self.assertEqual(len(self.saved("state", "state-notes-")), 2)

    def test_an_incomplete_snapshot_removes_no_older_one(self):
        self.remember("good")
        self.other_db("notes.db")
        (self.runtime / "telemetry.jsonl").write_text("{}\n")
        content = self.db.read_bytes()
        last = self.snapshot()[0]
        manifest = (self.core / "instance.json").read_text()

        def named_files_exist():
            named = json.loads((self.core / "instance.json").read_text())["last_snapshot"]
            self.assertLessEqual(set(named["dbs"]), set(self.saved("state")))
            self.assertLessEqual(set(named["telemetry"]), set(self.saved("telemetry")))

        self.assertEqual(len(last["dbs"]), 2)
        self.db.unlink()
        for _ in range(7):  # more than KEEP_PER_HOST
            self.snapshot(ok=False)
        self.assertEqual(len(self.saved("state", "state-notes-")), 8)
        self.assertEqual(len(self.saved("telemetry")), 8)

        self.db.write_bytes(content)
        (self.runtime / "z.db").write_bytes(b"not a database" * 100)  # fails after the others are saved
        for _ in range(7):
            self.assertIn("z.db could not be backed up", self.snapshot(ok=False)[1])
        self.assertEqual(len(self.saved("state", "state-eli_memory-")), 8)
        self.assertEqual(len(self.saved("telemetry")), 15)
        self.assertEqual((self.core / "instance.json").read_text(), manifest)
        named_files_exist()

        (self.runtime / "z.db").unlink()
        self.snapshot()
        for kind, prefix in (("state", "state-notes-"), ("state", "state-eli_memory-"), ("telemetry", "")):
            self.assertEqual(len(self.saved(kind, prefix)), 5)  # a complete one tidies up
        self.assertNotEqual((self.core / "instance.json").read_text(), manifest)
        named_files_exist()

    def test_a_log_left_in_the_old_place_stops_both(self):
        old_log, log = Path(f"{self.old}-wal"), Path(f"{self.db}-wal")
        self.env["ELI_MEMORY_DB"] = str(self.old)
        self.remember("from before")
        self.remember("only in the log", then="os._exit(0)")  # as a killed program leaves it
        self.remember("with its database, the log stops nobody", then="os._exit(0)")
        del self.env["ELI_MEMORY_DB"]
        self.runtime.mkdir()
        self.old.replace(self.db)
        before = old_log.read_bytes()
        self.assertTrue(before)
        for chosen in ("", str(self.db)):
            self.env["ELI_MEMORY_DB"] = chosen
            self.assertIn(f"{old_log} was left behind", self.remember("new", ok=False))
            self.assertIn(f"{old_log} was left behind", self.snapshot(ok=False)[1])
        self.assertEqual(old_log.read_bytes(), before)

        old_log.replace(log)  # what the message says to do
        self.remember("new")
        self.assertEqual(self.texts(self.db), ["from before", "only in the log",
                                               "with its database, the log stops nobody", "new"])
        old_log.write_bytes(before)  # again, and now something was written since the move
        err = self.snapshot(ok=False)[1]
        self.assertIn("If something was, or you can't tell, don't", err)
        self.assertIn("Move it out of that folder to the safe place instead", err)
        old_log.replace(self.root / "safe-wal")
        self.remember("and on")
        self.snapshot()
        self.assertEqual(self.texts(self.db)[-2:], ["new", "and on"])
        old_log.touch()  # an empty one holds nothing
        self.remember("newer")
        self.snapshot()
        self.link(self.old, self.db)  # a link to the new place doesn't rescue a log either
        old_log.write_bytes(before)
        self.assertIn("was left behind", self.remember("no", ok=False))
        self.assertIn("was left behind", self.snapshot(ok=False)[1])

    def test_a_link_between_the_two_places_is_one_database(self):
        self.remember("new place")
        self.link(self.old, self.db)
        self.remember("through the link")
        self.assertEqual(len(self.snapshot()[0]["dbs"]), 1)

        self.old.unlink()
        self.db.replace(self.old)
        self.link(self.db, self.old)
        self.remember("the other way round", then="os._exit(0)")  # its live log is in the old place
        con = sqlite3.connect(self.db)
        self.addCleanup(con.close)
        con.execute("SELECT * FROM long_term").fetchall()  # in use, so the log outlives the snapshot
        out, _ = self.snapshot()
        logs = [Path(f"{p}-wal") for p in (self.old, self.db)]  # Windows keeps it beside the link
        self.assertTrue(any(p.exists() and p.stat().st_size for p in logs))
        con.close()
        self.assertEqual(self.texts(self.core / "state" / out["dbs"][0]),
                         ["new place", "through the link", "the other way round"])

        self.other_db("other.db")
        self.db.unlink()
        self.old.unlink()
        self.link(self.old, self.runtime / "other.db")  # a link to something else is not
        self.assertIn("old place", self.remember("no", ok=False))
        self.assertIn("old place", self.snapshot(ok=False)[1])

    def test_a_path_may_start_with_home_but_must_be_full(self):
        self.env["ELI_RUNTIME"] = "~/mine"
        self.remember("a")
        self.assertEqual(self.texts(self.root / "mine" / "eli_memory.db"), ["a"])
        self.env["ELI_MEMORY_DB"] = "~/mine/b.db"
        self.remember("b")
        self.assertEqual(self.texts(self.root / "mine" / "b.db"), ["b"])
        self.assertEqual(len(self.snapshot()[0]["dbs"]), 2)

        before = sorted(self.root.rglob("*"))
        for var, value in (("ELI_RUNTIME", "mine"), ("ELI_RUNTIME", "./mine"),
                           ("ELI_MEMORY_DB", "mine.db"), ("ELI_MEMORY_DB", ":memory:")):
            with self.subTest(var=var, value=value):
                self.env.update(ELI_RUNTIME="~/mine", ELI_MEMORY_DB="")
                self.env[var] = value
                r = self.run_snapshot()
                for err in (self.remember("no", ok=False), r.stderr):
                    self.assertIn(f"{var} is {value!r}, which is not a full path", err)
                self.assertEqual((r.returncode, r.stdout), (1, ""))
                self.assertNotIn("Traceback", r.stderr)
                self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_a_store_in_memory_touches_no_file(self):
        for var, value in (("ELI_MEMORY_DB", ""), ("ELI_MEMORY_DB", "mine.db"), ("ELI_RUNTIME", "mine")):
            with self.subTest(var=var, value=value):
                self.env[var] = value
                r = self.python("memory", "import memory; c = memory.connect(':memory:'); "
                                "memory.LongTermStore(c).write('p', 'decision', 't', 'x')")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertFalse(self.runtime.exists())
                self.assertEqual([p for p in self.root.rglob("*memory*") if p.suffix not in (".py", ".pyc")],
                                 [self.repo / "memory"])


if __name__ == "__main__":
    unittest.main()
