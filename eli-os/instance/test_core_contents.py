#!/usr/bin/env python3
"""What goes into the synced core, who can open it, and which of it is believed.

Before 2027-01-01 the bundle took the newest stash along, a snapshot dated in the future was
always restored and pushed good ones out, and two handoffs of one day shared a name. Runs the
real command line in a throwaway repo. HOME and every ELI_ folder are throwaway too.
"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ELI_OS = Path(__file__).resolve().parents[1]
DAY = 24 * 60 * 60
ME = "box_0a1b2c"  # the machine's name and its id


def stamp(seconds_from_now):
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() + seconds_from_now))


class CoreContentsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo, self.core, self.runtime = self.root / "repo", self.root / "a" / "core", self.root / "runtime"
        self.state, self.bundle = self.core / "state", self.core / "repo" / f"eli-{ME}.bundle"
        self.live, self.mark = self.runtime / "eli_memory.db", self.runtime / f"eli-{ME}.bundle.sha256"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "ELI_"))}
        self.env.update(HOME=str(self.root), USERPROFILE=str(self.root), ELI_CORE=str(self.core),
                        ELI_RUNTIME=str(self.runtime), GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.script = self.repo / "eli-os" / "instance" / "snapshot.py"
        self.script.parent.mkdir(parents=True)
        for name in ("snapshot.py", "bootstrap.ps1"):
            shutil.copy(ELI_OS / "instance" / name, self.script.parent)

    def run_tool(self, *args, ok=True, before=""):
        """The real command on a machine named box, with the usual umask. `before` is code to run first."""
        code = ("import os, sys, snapshot; os.name == 'nt' or os.umask(0o022)\n"
                f"snapshot.host = lambda: 'box'; snapshot.secrets.token_hex = lambda n: '0a1b2c'\n{before}\n"
                "sys.exit(snapshot.main(sys.argv))")
        r = subprocess.run([sys.executable, "-c", code, *args], cwd=self.script.parent, env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(list(self.root.rglob("*.part")), [])
        return r

    def git(self, *args, cwd=None):
        r = subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def make_repo(self):
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "start")
        self.git("branch", "not-pushed")
        self.script.write_text(self.script.read_text(encoding="utf-8") + "# STASHED\n", encoding="utf-8")
        self.git("stash")

    def database(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE t (v TEXT)")
        con.execute("INSERT INTO t VALUES (?)", (value,))
        con.commit()
        con.close()

    def backup(self, date, value, name=f"eli_memory-{ME}"):
        self.database(self.state / f"state-{name}-{date}.db", value)
        return f"state-{name}-{date}.db"

    def value(self):
        con = sqlite3.connect(self.live)
        try:
            return con.execute("SELECT v FROM t").fetchone()[0]
        finally:
            con.close()

    def names(self, folder="state"):
        return sorted(p.name for p in (self.core / folder).iterdir())

    # ---- what the bundle holds, and is it the one that was made ---- #

    def refs(self):
        return {line.split()[1] for line in self.git("bundle", "list-heads", str(self.bundle)).splitlines()}

    def test_the_bundle_holds_branches_and_a_stash_only_when_asked(self):
        self.make_repo()
        self.database(self.live, "x")
        branches = {"HEAD", "refs/heads/main", "refs/heads/not-pushed"}
        self.run_tool("snapshot")
        self.assertEqual(self.refs(), branches)
        self.git("clone", "-q", str(self.bundle), str(self.root / "clone"))  # what bootstrap.ps1 does
        self.assertTrue((self.root / "clone" / "eli-os" / "instance" / "snapshot.py").exists())

        self.run_tool("snapshot", "--with-stash")
        self.assertEqual(self.refs(), branches | {"refs/stash"})
        self.git("fetch", "-q", str(self.bundle), "refs/stash:refs/heads/from-stash", cwd=self.root / "clone")
        self.assertIn("# STASHED", self.git("show", "from-stash:eli-os/instance/snapshot.py",
                                            cwd=self.root / "clone"))
        self.git("stash", "drop")
        self.run_tool("snapshot", "--with-stash")  # having none is no error
        self.assertEqual(self.refs(), branches)

    def test_the_bundle_is_compared_with_a_fingerprint_kept_outside_the_core(self):
        def said(ok=True):
            return json.loads(self.run_tool("restore", ok=ok).stdout)["bundle"]
        self.assertEqual(said(), "there is none")
        self.make_repo()
        self.database(self.live, "x")
        self.run_tool("snapshot")
        good = self.bundle.read_bytes()
        self.assertEqual(self.mark.read_text(encoding="utf-8"), f"{hashlib.sha256(good).hexdigest()}  {self.bundle.name}\n")
        self.assertFalse(self.mark.is_relative_to(self.core))
        self.assertTrue(said().startswith(f"{self.bundle.name}, SHA-256 {hashlib.sha256(good).hexdigest()}: checked: "))
        self.bundle.write_bytes(good + b"x")
        self.assertIn(f"SHA-256 {hashlib.sha256(good + b'x').hexdigest()}: DAMAGED", said(ok=False))
        self.bundle.write_bytes(good)
        for other in ("0" * 64, ""):  # an empty fingerprint fits nothing
            self.mark.write_text(other)
            self.assertIn(f"SHA-256 {hashlib.sha256(good).hexdigest()}: CHANGED", said(ok=False))
        self.mark.unlink()
        self.mark.mkdir()  # one that can't be read doesn't stop the databases from being restored
        self.assertIn("not checked: ", said())
        self.mark.rmdir()
        self.assertIn("not checked: there is no fingerprint", said())

    def test_a_fingerprint_file_is_read_however_it_was_written(self):
        def said():
            return json.loads(self.run_tool("restore").stdout)["bundle"].split(": ")[1]
        self.make_repo()
        self.database(self.live, "x")
        self.run_tool("snapshot")
        line = self.mark.read_text(encoding="utf-8")
        for how, content in (("as Get-FileHash shows it", line.upper().encode()),
                             ("UTF-8 with a BOM", b"\xef\xbb\xbf" + line.encode())):
            with self.subTest(how):
                self.mark.write_bytes(content)
                self.assertEqual(said(), "checked")
        for how, content in (("UTF-16", b"\xff\xfe" + line.encode("utf-16-le")), ("junk", b"\x80\x81 x")):
            with self.subTest(how):
                self.mark.write_bytes(content)
                self.assertEqual(said(), "not checked")

    # ---- who can open it ---- #

    @unittest.skipIf(os.name == "nt", "this system has no file modes")
    def test_only_the_owner_can_open_what_is_made(self):
        self.make_repo()
        note = self.root / "note.md"
        note.write_text("x")
        self.run_tool("handoff", "--write", str(note))  # this makes the folders
        for folder in (self.runtime, self.core, *(p for p in self.core.iterdir() if p.is_dir())):
            self.assertEqual(oct(folder.stat().st_mode & 0o777), "0o700", folder)
        self.database(self.live, "x")
        self.live.chmod(0o644)
        (self.runtime / "telemetry.jsonl").write_text("{}\n")
        self.run_tool("snapshot")
        made = [p for p in self.core.rglob("*") if p.is_file()] + [self.mark]
        self.assertEqual({p.parent.name for p in made},
                         {"state", "telemetry", "repo", "handoffs", "sums", "core", "runtime"})
        for f in made:
            self.assertEqual(oct(f.stat().st_mode & 0o777), "0o600", f)
        self.assertEqual(oct(self.live.stat().st_mode & 0o777), "0o644")  # one that was there keeps its mode
        self.live.unlink()
        self.run_tool("restore")
        self.assertEqual(oct(self.live.stat().st_mode & 0o777), "0o600")

    # ---- dates ---- #

    def test_a_snapshot_from_the_future_is_refused_and_the_next_one_restored(self):
        self.backup(stamp(-DAY), "older")
        self.backup(stamp(0.9 * DAY), "good")  # another machine's clock may be a bit ahead
        future = [self.backup(stamp(1.1 * DAY), "future"), self.backup("20370101T000000Z", "planted")]
        r = self.run_tool("restore")
        self.assertEqual(self.value(), "good")
        out = json.loads(r.stdout)
        for name in future:
            self.assertIn(f"{name} was left out, and left where it is: it is dated more than a day ahead", r.stderr)
            self.assertIn(name, str(out["refused"]))
        self.assertEqual(r.stderr.count("If the clock here is right and the file is good, put the right date"), 2)
        self.assertEqual(out["failed"], [])

    def test_restore_says_whose_backup_it_took_and_which_may_be_newer(self):
        def restored(*args):
            r = self.run_tool("restore", "--force", *args)
            self.assertEqual(r.stderr.count("warn: "), len(json.loads(r.stdout)["notes"]))
            return self.value(), r.stderr
        old, newer = self.backup(stamp(-3 * DAY), "a old", "eli_memory-a"), stamp(-2 * DAY)
        newest_a = self.backup(newer, "a", "eli_memory-a")
        value, err = restored()  # nothing of its own: the newest of all
        self.assertEqual(value, "a")
        self.assertIn(f"this machine had no backup of its own. Taken: {newest_a} ({newer[:4]}-{newer[4:6]}-{newer[6:8]} "
                      f"{newer[9:11]}:{newer[11:13]} UTC), from a\n", err)
        self.run_tool("snapshot", ok=False)  # this makes the machine's id; there is no repo to save
        own, = [n for n in self.names() if ME in n]
        self.assertEqual(restored(), ("a", ""))  # its own, and no other is newer
        b = self.backup(stamp(DAY / 2), "b", "eli_memory-b_123456")
        value, err = restored()
        self.assertEqual(value, "a")
        self.assertIn(f"from other machines there is {b} (", err)
        self.assertNotIn(newest_a, err)
        value, err = restored("--from", "b_123456")  # what the note says to do
        self.assertEqual(value, "b")
        self.assertIn(f"{b} (", err)
        self.assertIn("is dated ahead of this machine's clock, so others may be newer", err)
        for name in (own, newest_a):
            self.assertIn(f"{name} (", err)
        self.assertNotIn(old, err)
        out = json.loads(self.run_tool("restore", "--force", "--from", "c", ok=False).stdout)
        self.assertEqual((out["restored"], out["failed"]), ([], ["eli_memory.db: no backup of it is from c"]))

    def test_a_date_that_cannot_be_read_is_refused(self):
        self.backup(stamp(-DAY), "good")
        odd = ("99999999T999999Z", "20270230T000000Z", "2027011T10000Z", "20270101T000000", "zzz",
               "\u0662\u0660270101T000000Z", stamp(0) + "-LAPTOP", stamp(0) + " (1)")  # the last two: sync conflicts
        for date in odd:
            self.backup(date, date)
        out = json.loads(self.run_tool("restore").stdout)
        self.assertEqual((self.value(), len(out["refused"]), len(out["restored"])), ("good", len(odd), 1))
        advice = f"copy of state-eli_memory-{ME}-{stamp(0)[:8]}"
        copies = [r for r in out["refused"] if "Compare the two, then move this one out of the folder" in r]
        self.assertEqual([advice in r and "put the right date" not in r for r in copies], [True, True])

    def test_with_nothing_but_refused_snapshots_restore_fails(self):
        name = self.backup("20370101T000000Z", "planted")
        self.backup(stamp(0), "notes", name="notes-box")
        out = json.loads(self.run_tool("restore", ok=False).stdout)
        self.assertEqual(out["failed"], [f"{name}: refused, and its database has no other backup"])
        self.assertEqual(len(out["restored"]), 1)
        self.assertFalse(self.live.exists())
        self.database(self.live, "live")
        self.assertEqual(json.loads(self.run_tool("restore").stdout)["failed"], [])
        self.run_tool("restore", "--force", ok=False)
        self.assertEqual(self.value(), "live")

    def test_a_refused_snapshot_is_held_against_its_own_database_only(self):
        for good, lost in (("notes", "notes-old"), ("notes-old", "notes")):
            for end in ("", "-LAPTOP"):  # a sync conflict has no date at the end
                with self.subTest(lost=lost, end=end):
                    self.backup(stamp(0), "x", name=f"{good}-box")
                    name = self.backup("20370101T000000Z" + end, "x", name=f"{lost}-box")
                    out = json.loads(self.run_tool("restore", ok=False).stdout)
                    self.assertEqual(out["failed"], [f"{name}: refused, and its database has no other backup"])
                    self.assertIn(f"-> {good}.db", str(out["restored"]))
                    for made in (*self.state.iterdir(), self.runtime / f"{good}.db"):
                        made.unlink()

    def test_with_only_refused_backups_it_is_no_new_machine_and_no_empty_one_is_saved(self):
        self.make_repo()
        names = [self.backup("20370101T000000Z", "worth keeping"), self.backup("zzz", "older")]
        self.backup("20370101T000000Z", "x", name="eli_memory-old-box")  # of another database
        before = self.names()
        err = self.run_tool("snapshot", ok=False).stderr
        self.assertNotIn("new machine", err)
        self.assertIn(f"It has 2 backup(s), all left out for the date in their name: {', '.join(names)}", err)
        con = sqlite3.connect(self.live)
        con.execute("CREATE TABLE t (v TEXT)")
        con.commit()
        err = self.run_tool("snapshot", ok=False).stderr
        self.assertIn("is empty and its newest backup isn't", err)
        self.assertIn("If a warning says that backup was left out, do what it says first", err)
        self.assertEqual(self.names(), before)
        self.assertFalse((self.core / "instance.json").exists())
        for name in names:  # when those are empty too, nothing is lost
            (self.state / name).write_bytes(self.live.read_bytes())
        self.run_tool("snapshot")
        con.execute("INSERT INTO t VALUES ('new start')")
        con.commit()
        con.close()
        (self.state / names[0]).write_bytes(b"junk")
        self.run_tool("snapshot")  # one with rows is always saved

    def test_snapshots_from_when_the_clock_was_fast_push_no_later_one_out(self):
        self.make_repo()
        self.database(self.live, "new")
        (self.runtime / "telemetry.jsonl").write_text("{}\n")
        self.run_tool("snapshot", before=f"snapshot.stamp = lambda: {stamp(-DAY)!r}")
        fast = [stamp(3600 * n) for n in range(3, 10)]  # more than KEEP_PER_HOST
        for date in fast:
            self.run_tool("snapshot", before=f"snapshot.stamp = lambda: {date!r}")
        big = self.state / f"state-eli_memory-{ME}-{fast[-1]}.db"
        self.database(self.root / "big.db", "x" * 50000)
        big.write_bytes((self.root / "big.db").read_bytes())
        before = set(self.names()), set(self.names("telemetry"))
        for n in range(6):  # the clock is right again
            new = json.loads(self.run_tool("snapshot", before=f"snapshot.stamp = lambda: {stamp(n)!r}").stdout)
            self.assertLessEqual(set(new["dbs"]), set(self.names()))
            self.assertLessEqual(set(new["telemetry"]), set(self.names("telemetry")))
        later = {n for n in before[0] if n > new["dbs"][0]}, {n for n in before[1] if n > new["telemetry"][0]}
        self.assertEqual([len(x) for x in later], [5, 5])  # what the fast clock itself left
        self.assertLessEqual(later[0], set(self.names()))
        self.assertLessEqual(later[1], set(self.names("telemetry")))
        self.assertEqual(len(self.names("telemetry")), 10)  # and five up to now

    def test_a_date_that_is_not_believed_removes_no_good_snapshot(self):
        self.make_repo()
        self.database(self.live, "new")
        good = [self.backup(stamp(-DAY * n), "good") for n in range(1, 5)]
        odd = [self.backup(f"20370101T00000{n}Z", "planted") for n in range(6)] + [self.backup("zzz", "odd")]
        (self.runtime / "telemetry.jsonl").write_text("{}\n")
        self.run_tool("status")  # makes the folders
        old_log = self.core / "telemetry" / f"telemetry-telemetry-{ME}-{stamp(-DAY)}.jsonl"
        for name in (old_log.name, *(f"telemetry-telemetry-{ME}-20370101T00000{n}Z.jsonl" for n in range(6))):
            (old_log.parent / name).write_text("{}\n")
        r = self.run_tool("snapshot")
        new = json.loads(r.stdout)
        self.assertEqual(self.names(), sorted(good + odd + new["dbs"]))  # five good ones, and all the others
        self.assertEqual(r.stderr.count("was left out"), len(odd))
        self.assertLessEqual({old_log.name, *new["telemetry"]}, set(self.names("telemetry")))

    # ---- handoffs ---- #

    def test_handoffs_of_one_day_are_all_kept_and_the_latest_is_read(self):
        folder = self.core / "handoffs"
        folder.mkdir(parents=True)
        now = int(time.time())
        old = f"next_session_handoff_{time.strftime('%Y_%m_%d', time.gmtime(now))}.md"
        (folder / old).write_text("named the old way")
        self.assertEqual(self.run_tool("handoff", "--read").stdout, "named the old way\n")
        note = self.root / "note.md"
        for host, when, text in (("zeta", now, "first"), ("zeta", now, "in the same second"),
                                 ("alpha", now + 5, "from another machine"), ("zeta", now + 6, "last")):
            note.write_text(text)
            self.run_tool("handoff", "--write", str(note), before=(
                f"snapshot.host = lambda: {host!r}; clock = [{when}]; real = snapshot.time.gmtime\n"
                "snapshot.time.gmtime = lambda: real(clock[0])\n"
                "snapshot.time.sleep = lambda s: clock.append(clock.pop() + 1)"))
            self.assertEqual(self.run_tool("handoff", "--read").stdout, f"{text}\n")
        self.assertEqual(len(self.names("handoffs")), 5)
        self.assertEqual(len(list(folder.glob("*Z_zeta.md"))), 3)

    def test_two_handoffs_at_once_are_both_kept(self):
        for n in range(4):
            (self.root / f"{n}.md").write_text(f"note {n}")
        self.run_tool("status", before=(  # each has chosen its name before any of them saves
            "import threading; from pathlib import Path; core = snapshot.core_dir(); clock = [1800000000]\n"
            "real, publish, all_here = snapshot.time.gmtime, snapshot.atomic_publish, threading.Barrier(4)\n"
            "snapshot.time.gmtime = lambda *a: real(clock[0])\n"
            "snapshot.time.sleep = lambda s: clock.__setitem__(0, clock[0] + 1)\n"
            "def together(*a): all_here.wait(20); return publish(*a)\n"
            "snapshot.atomic_publish = together\n"
            f"ts = [threading.Thread(target=snapshot.handoff_write, args=(core, Path({str(self.root)!r}) / f'{{n}}.md'))"
            " for n in range(4)]\n"
            "[t.start() for t in ts]; [t.join() for t in ts]"))
        notes = [p.read_text() for p in (self.core / "handoffs").iterdir()]
        self.assertEqual(sorted(notes), [f"note {n}" for n in range(4)])

    def test_a_handoff_that_cannot_be_saved_leaves_no_empty_one(self):
        (self.root / "note.md").write_text("x")
        err = self.run_tool("handoff", "--write", str(self.root / "note.md"), ok=False, before=(
            "def full(*a): raise OSError(28, 'No space left on device')\nsnapshot.os.replace = full")).stderr
        self.assertIn("error: stopped before the end: [Errno 28] No space left on device", err)
        self.assertEqual(self.names("handoffs"), [])

    def test_an_empty_handoff_is_skipped_and_named(self):
        (self.root / "note.md").write_text("good")
        self.run_tool("handoff", "--write", str(self.root / "note.md"))
        empty = self.core / "handoffs" / f"next_session_handoff_{time.strftime('%Y_%m_%d', time.gmtime())}_zz.md"
        empty.touch()  # its writer was stopped between taking the name and filling it
        r = self.run_tool("handoff", "--read")
        self.assertEqual((r.stdout, r.stderr), ("good\n", f"warn: {empty.name} was skipped: it is empty\n"))

    def test_a_handoff_from_the_future_is_skipped_and_named(self):
        folder = self.core / "handoffs"
        folder.mkdir(parents=True)
        def name(days, time_and_host=""):
            return f"next_session_handoff_{time.strftime('%Y_%m_%d', time.gmtime(time.time() + days * DAY))}{time_and_host}.md"
        odd = [name(3), name(2, "_120000Z_box"), "next_session_handoff_9999_99_99.md",
               "next_session_handoff_zzz.md"]
        for n in odd:
            (folder / n).write_text("planted")
        err = self.run_tool("handoff", "--read", ok=False).stderr
        self.assertIn("no handoffs in core", err)
        for n, text in ((name(-1), "old"), (name(0, "_000000Z_box"), "good")):
            (folder / n).write_text(text)
            r = self.run_tool("handoff", "--read")
            self.assertEqual(r.stdout, f"{text}\n")
            for o in odd:
                self.assertIn(f"{o} was skipped, and left where it is", r.stderr)
            self.assertEqual(r.stderr.count("was skipped"), 4)

    # ---- a folder that can't be written to ---- #

    def test_a_runtime_folder_that_takes_no_files_is_reported_plainly(self):
        self.make_repo()
        self.database(self.live, "x")
        full = ("import errno; make = snapshot.tempfile.mkstemp\n"
                "def mkstemp(dir, **k):\n"
                "    if str(dir) == os.environ['ELI_RUNTIME']: raise OSError(errno.EROFS, 'Read-only file system', str(dir))\n"
                "    return make(dir=dir, **k)\n"
                "snapshot.tempfile.mkstemp = mkstemp")
        r = self.run_tool("snapshot", ok=False, before=full)
        self.assertIn("BACKUP INCOMPLETE: the log or the repo could not be backed up: [Errno", r.stderr)
        self.assertIn(f"Check that {self.runtime} and", r.stderr)
        self.assertEqual(len(json.loads(r.stdout)["dbs"]), 1)  # what it can reach is still saved
        self.assertEqual(self.names("repo"), [])  # no bundle without its fingerprint
        self.live.unlink()
        err = self.run_tool("restore", ok=False, before=full).stderr
        self.assertIn("error: stopped before the end: [Errno", err)
        self.assertIn("check that it can be written to and has room", err)

    def test_an_id_that_cannot_be_kept_is_reported_and_nothing_is_removed(self):
        self.make_repo()
        self.database(self.live, "x")
        (self.runtime / "machine-id").mkdir()
        for n in range(-7, 0):
            err = self.run_tool("snapshot", ok=False, before=f"snapshot.stamp = lambda: {stamp(n)!r}").stderr
            self.assertIn("BACKUP INCOMPLETE: this machine's id could not be written to", err)
        self.assertEqual(len(self.names()), 7)

    def test_a_disk_that_fills_up_leaves_no_half_file(self):
        self.make_repo()
        self.database(self.live, "x")
        (self.runtime / "telemetry.jsonl").write_text("{}\n")
        for call in ("shutil.copyfile", "file_hash"):  # the log, and then the bundle's fingerprint
            with self.subTest(call):
                err = self.run_tool("snapshot", ok=False, before=(
                    "def full(*a): raise OSError(28, 'No space left on device')\n"
                    f"snapshot.{call} = full")).stderr
                self.assertIn("could not be backed up: [Errno 28] No space left on device", err)

    # ---- what the README says ---- #

    def test_the_core_has_the_setup_script(self):
        self.make_repo()
        self.database(self.live, "x")
        self.run_tool("snapshot")
        self.assertEqual((self.core / "bootstrap.ps1").read_bytes(), (ELI_OS / "instance" / "bootstrap.ps1").read_bytes())

    def test_the_readme_has_the_names_of_the_files_that_are_made(self):
        text = (ELI_OS / "instance" / "README.md").read_text(encoding="utf-8")
        told = re.findall(r"^├── (\w+)\\ +(\S+) ", text, re.M)
        self.assertEqual([t[0] for t in told], ["state", "telemetry", "repo", "handoffs", "sums"])
        self.make_repo()
        self.database(self.live, "x")
        (self.runtime / "telemetry.jsonl").write_text("{}\n")
        (self.root / "note.md").write_text("x")
        self.run_tool("handoff", "--write", str(self.root / "note.md"))
        self.run_tool("snapshot")
        for folder, name in told:
            made = self.names(folder)
            self.assertEqual(len(made), 3 if folder == "sums" else 1)
            parts = {"<ts>": "[0-9]{8}T[0-9]{6}Z", "<date>": "[0-9_]{10}", "<time>": "[0-9]{6}Z", "<host>": f"(box|{ME})",
                     "<database>": "eli_memory", "<log>": "telemetry", "<file>": ".+"}
            for n in made:
                self.assertRegex(n, f"^{re.sub('<.+?>', lambda m: parts[m[0]], re.escape(name))}$")
        self.assertIn("`eli-<host>.bundle.sha256`", text)
        self.assertTrue(self.mark.exists())


class ServiceUnitTests(unittest.TestCase):
    """deploy/ has no test folder of its own, and the service can't be started here."""

    def test_the_service_is_not_root_and_writes_only_to_its_own_folder(self):
        lines = (ELI_OS / "deploy" / "eli-os-gateway.service").read_text(encoding="utf-8").splitlines()
        for line in ("DynamicUser=yes", "CapabilityBoundingSet=", "RestrictAddressFamilies=AF_INET AF_INET6",
                     "ProtectSystem=strict", "NoNewPrivileges=true", "UMask=0077",
                     "StateDirectory=eli-os", "StateDirectoryMode=0700", "Environment=ELI_RUNTIME=/var/lib/eli-os",
                     "Environment=ELI_TELEMETRY=/var/lib/eli-os/telemetry.jsonl"):
            self.assertIn(line, lines)
        self.assertFalse([ln for ln in lines if ln.startswith(("User=", "ReadWritePaths="))])

    def test_the_update_steps_say_where_the_clone_must_be(self):
        text = (ELI_OS / "deploy" / "README.md").read_text(encoding="utf-8")
        steps = text[text.index("To update an older install"):text.index("## Acceptance")]
        self.assertIn("outside `/home`, owned by root and readable by every user", steps)
        self.assertLess(steps.index("outside `/home`"), steps.index("systemctl restart"))

    def test_no_file_holds_the_path_of_one_persons_folder(self):
        for f in (ELI_OS / "deploy").iterdir():
            self.assertNotRegex(f.read_text(encoding="utf-8"), r"(?i)[a-z]:[\\/]+users[\\/]+[^<%\s]", f.name)
        bat = (ELI_OS / "deploy" / "ELI_OS_GATEWAY.bat").read_text(encoding="utf-8").splitlines()
        self.assertIn('if "%BRIGHTVALLEY_ROOT%"=="" set "BRIGHTVALLEY_ROOT=%USERPROFILE%\\BrightValley"', bat)
        entry = json.loads((ELI_OS / "deploy" / "brayai_service.json").read_text(encoding="utf-8"))["eli_os_gateway"]
        root = "%USERPROFILE%\\BrightValley\\"  # the places the launcher uses
        self.assertEqual(entry["env_file"], root + "eli\\.env")
        self.assertEqual(entry["env"], {"ELI_TELEMETRY": root + "brayai\\logs\\eli_os_telemetry.jsonl"})


if __name__ == "__main__":
    unittest.main()
