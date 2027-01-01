#!/usr/bin/env python3
"""Restore must not lose newer work, and must not claim a restore that did not happen.

Before 2027-01-01 it always replaced the live database, and it left the old -wal file
behind, so after a crash SQLite brought the old contents back while restore said
"restored". Runs the real command line on throwaway folders.
"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent / "snapshot.py"


class RestoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.core, self.runtime = Path(tmp.name) / "core", Path(tmp.name) / "runtime"
        self.runtime.mkdir()
        self.live = self.runtime / "mem.db"

    def run_tool(self, *args, ok=True):
        env = {**os.environ, "ELI_CORE": str(self.core), "ELI_RUNTIME": str(self.runtime)}
        r = subprocess.run([sys.executable, str(SCRIPT), *args], env=env, cwd=self.runtime,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        return json.loads(r.stdout) if ok else r.stdout

    def add(self, *rows):
        con = sqlite3.connect(self.live)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
        con.executemany("INSERT INTO t VALUES (?)", [(r,) for r in rows])
        con.commit()
        con.close()

    def rows(self, path=None):
        con = sqlite3.connect(path or self.live)
        try:
            return [r[0] for r in con.execute("SELECT v FROM t ORDER BY rowid")]
        finally:
            con.close()

    def backup(self, *rows):
        self.add(*rows)
        self.run_tool("snapshot", "--repo", str(self.runtime))

    def crash(self):
        """Leave the -wal and -shm files a killed process leaves."""
        subprocess.run([sys.executable, "-c", (
            "import os,sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('PRAGMA journal_mode=WAL');"
            "c.execute('PRAGMA wal_autocheckpoint=0');"
            "c.executemany('INSERT INTO t VALUES (?)', [('crashed',)]*60); c.commit(); os._exit(0)"),
            str(self.live)], check=True)
        self.assertTrue(Path(f"{self.live}-wal").stat().st_size)

    def test_running_it_again_keeps_newer_work(self):
        self.backup("old")
        self.add("new")
        out = self.run_tool("restore")
        self.assertEqual(out["kept_live"], ["mem.db"])
        self.assertEqual(out["restored"], [])
        self.assertEqual(self.rows(), ["old", "new"])

    def test_a_fresh_machine_is_restored(self):
        self.backup("old")
        self.live.unlink()
        out = self.run_tool("restore")
        self.assertEqual(len(out["restored"]), 1)
        self.assertEqual(self.rows(), ["old"])
        self.assertEqual(out["saved_aside"], [])

    def test_force_restores_after_a_crash_and_keeps_the_old_files(self):
        self.backup(*["backup"] * 300)
        self.crash()
        out = self.run_tool("restore", "--force")
        self.assertEqual(self.rows(), ["backup"] * 300)
        aside = [self.runtime / p for p in out["saved_aside"]]
        self.assertIn("mem.db-wal", [p.name for p in aside])
        old = next(p for p in aside if p.name == "mem.db")
        self.assertEqual(self.rows(old).count("crashed"), 60)

    def test_a_leftover_log_without_its_database_is_moved_too(self):
        self.backup(*["backup"] * 300)
        self.crash()
        self.live.unlink()
        self.run_tool("restore")
        self.assertEqual(self.rows(), ["backup"] * 300)

    def test_a_damaged_snapshot_is_reported_and_the_others_still_restored(self):
        self.backup("old")
        self.add("new")
        good = next((self.core / "state").glob("state-mem-*.db"))
        for junk in (b"", b"x", b"not a database" * 100, good.read_bytes()[:5000]):
            (self.core / "state" / good.name.replace("state-mem-", "state-a-")).write_bytes(junk)
            (self.core / "state" / good.name.replace("state-mem-", "state-z-")).write_bytes(good.read_bytes())
            (self.runtime / "a.db").write_bytes(b"live a")
            (self.runtime / "z.db").unlink(missing_ok=True)
            r = self.run_tool("restore", "--force", ok=False)
            out = json.loads(r)
            self.assertEqual([f.split("-")[1] for f in out["failed"]], ["a"])
            self.assertEqual(len(out["restored"]), 2)
            self.assertEqual((self.runtime / "a.db").read_bytes(), b"live a")
            self.assertEqual(self.rows(self.runtime / "z.db"), ["old"])
        self.assertEqual(list(self.runtime.glob("*.part")), [])

    def test_a_row_that_breaks_a_check_is_not_damage(self):
        con = sqlite3.connect(self.live)
        con.execute("PRAGMA ignore_check_constraints=ON")
        con.execute("CREATE TABLE t (v TEXT CHECK (v <> 'odd'))")
        con.execute("INSERT INTO t VALUES ('odd')")
        con.commit()
        con.close()
        self.run_tool("snapshot", "--repo", str(self.runtime))
        self.live.unlink()
        self.run_tool("restore")
        self.assertEqual(self.rows(), ["odd"])

    def test_a_file_in_use_is_reported_and_nothing_is_lost(self):
        self.backup("old")
        self.crash()  # these 60 rows are only in the -wal file
        sys.path.insert(0, str(SCRIPT.parent))
        import snapshot
        in_use = PermissionError(13, "in use")
        unlink = Path.unlink

        def shm_in_use(path, *args, **kwargs):
            if path.name.endswith("-shm"):
                raise in_use
            return unlink(path, *args, **kwargs)

        for broken in (mock.patch.object(snapshot.os, "replace", side_effect=in_use),
                       mock.patch.object(snapshot.Path, "unlink", shm_in_use)):
            with broken:
                out = snapshot.restore_state(self.core, self.runtime, force=True)
            self.assertEqual(out["restored"], [])
            self.assertIn("close what is using it", out["failed"][0])
            self.assertGreater(Path(f"{self.live}-wal").stat().st_size, 0)
        self.assertEqual(self.rows(), ["old"] + ["crashed"] * 60)


if __name__ == "__main__":
    unittest.main()
