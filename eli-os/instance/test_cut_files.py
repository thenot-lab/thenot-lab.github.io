#!/usr/bin/env python3
"""A synced folder can hold half a file. None of it may be restored as if it were whole, and what is in the
local runtime stays as it is. Every test runs snapshot.py as a program, in throwaway folders."""

import json
import os
import shutil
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

    def tool(self, where, *args, at=None, before=""):
        """Returns the exit code, what it printed, and what it said. `at` is the time it is given, as a stamp."""
        code = f"import sys; sys.path.insert(0, {str(HERE)!r}); import snapshot\n"
        if at:
            code += f"snapshot.stamp = lambda: {at!r}\n"
        r = subprocess.run([sys.executable, "-c", f"{code}{before}sys.exit(snapshot.main(['snapshot.py', *sys.argv[1:]]))", *args],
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
        at = f"2026120{day}T000000Z"
        code, out, err = self.tool(where, "snapshot", "--repo", str(self.repo), at=at)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def restore(self, where, *args, **how):
        code, out, err = self.tool(where, "restore", *args, **how)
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
            self.assertIn(f"An older copy was taken instead: {old}", err)
            self.assertNotIn("isn't here", err)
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
                        code, out, _ = self.tool(f"a{rows}", "status")
                        self.assertEqual(code, 1)
                        self.assertIn(f"{name}: it is no whole database", "".join(json.loads(out)["damaged"]))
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
        saved.write_bytes("do thé".encode()[:-1])  # inside a letter
        code, out, err = self.tool("a", "handoff", "--read")
        self.assertEqual((code, out[:5], len(out)), (0, "do th", 7))
        self.assertIn(f"warn: {saved.name} may not be whole", err)

    def test_a_letter_that_the_output_cannot_take_is_no_crash(self):
        note = self.root / "note.md"
        note.write_text("first \u2192 then", encoding="utf-8")
        self.env["PYTHONIOENCODING"] = "cp1252"  # as in a pipe on Windows
        self.assertEqual(self.tool("a", "handoff", "--write", str(note))[0], 0)
        self.assertEqual(self.tool("a", "handoff", "--read")[:2], (0, "first ? then\n"))

    def test_a_damaged_sum_blames_no_good_copy(self):
        self.fill("a", 5)
        name, = self.snapshot("a", 1)["dbs"]
        file = self.core / "sums" / f"{name}.sha256"
        good = file.read_bytes()
        for n, data in enumerate((b"", good[:30], good[:-1], b"\xff\xfe" + good)):
            file.write_bytes(data)
            self.assertEqual(self.restore(f"n{n}")[0], 0)

    def test_a_second_save_in_one_second_that_fails_leaves_a_copy_that_can_be_used(self):
        for stop in (1, 2, 3, 4):
            self.core = self.root / f"core{stop}"
            self.env["ELI_CORE"] = str(self.core)
            self.fill("a", 3)
            self.snapshot("a", 1)
            self.fill("a", 3)
            self.tool("a", "snapshot", "--repo", str(self.repo), at="20261201T000000Z", before=(
                "n, real = [0], snapshot.os.replace\n"
                f"def r(a, b):\n    n[0] += 1\n    if n[0] == {stop}: snapshot.os._exit(9)\n    real(a, b)\n"
                "snapshot.os.replace = r\n"))
            code, out, err = self.restore(f"n{stop}")
            self.assertEqual((code, len(out["restored"])), (0, 1), err)

    def test_sums_go_when_their_files_do(self):
        self.fill("a", 5)
        (self.runtime("a") / "telemetry.jsonl").write_text("{}\n")
        for day in range(1, 9):
            self.fill("a", 1)
            self.snapshot("a", day)
        made = {p.name for d in ("state", "telemetry", "repo") for p in (self.core / d).iterdir()}
        self.assertEqual({p.stem for p in (self.core / "sums").iterdir()}, made)

    def test_only_old_leftovers_of_runs_that_were_killed_are_removed(self):
        self.fill("a", 1)
        self.snapshot("a", 1)
        a, old = self.runtime("a"), time.time() - 2 * 24 * 60 * 60
        mine = self.root / "mine"  # a folder of the person's own, linked from the core
        mine.mkdir()
        (self.core / "photos").mkdir()
        gone = [self.core / "state" / "tmpab12cd_3.part", self.core / "tmpab12cd_3.part", a / "tmpab12cd_3.part",
                self.core / "sums" / "tmpab12cd_3.part", self.core / "repo" / "tmpab12cd_3.part.lock",
                a / "tmpab12cd_3.part-journal", a / "eli-os-check-ab12cd_3"]
        stays = [self.core / "state" / "tmpab12cd_4.part", self.core / "state" / "mine.part", a / "tmpab12cd_3.txt",
                 self.core / "photos" / "tmpab12cd_3.part", mine / "tmpab12cd_3.part", self.core / "check-20261229",
                 self.core / "handoffs" / "check-20261229", a / "check-20261229", self.core / "eli-os-check-ab12cd_3",
                 a / "replaced-20261201T000000Z-ab12cd_3"]
        for p in gone + stays:
            if p.suffix:
                p.write_text("x")
            else:
                (p / "r" / "objects").mkdir(parents=True)
                (p / "r" / "objects" / "ab").write_text("x")
                (p / "r" / "objects" / "ab").chmod(0o400)
            if p != stays[0]:
                os.utime(p, (old, old))
        if os.name != "nt":  # a link needs a right there
            (self.core / "linked").symlink_to(mine)
            (self.core / "repo" / "tmpab12cd_5.part").symlink_to(stays[1])
            shutil.rmtree(self.core / "handoffs")
            (self.core / "handoffs").symlink_to(mine)
            stays = [p for p in stays if p.parent.name != "handoffs"] + [self.core / "repo" / "tmpab12cd_5.part"]
        self.snapshot("a", 2)
        self.assertEqual([p.name for p in gone if p.exists()], [])
        self.assertEqual([p.name for p in stays if not p.exists()], [])

    def unreadable(self, path):
        """What a file that OneDrive has only online is like while there is no network."""
        return (f"real = [open, snapshot.shutil.copyfile]\n"
                f"def no(p):\n    if str(p) == {str(path)!r}: raise OSError(22, 'Invalid argument')\n"
                "def o(p, *a, **k): no(p); return real[0](p, *a, **k)\n"
                "def c(p, *a, **k): no(p); return real[1](p, *a, **k)\n"
                "snapshot.open, snapshot.shutil.copyfile = o, c\n")

    def test_a_copy_that_cannot_be_read_stops_nothing(self):
        self.fill("a", 5)
        (self.runtime("a") / "telemetry.jsonl").write_text("{}\n")
        first = self.snapshot("a", 1)
        self.fill("a", 5)
        new = self.snapshot("a", 2)
        code, out, _ = self.restore("b", before=self.unreadable(self.core / "telemetry" / new["telemetry"][0]))
        self.assertEqual((code, out["restored"]), (1, [f"{new['dbs'][0]} -> eli_memory.db"]))
        self.assertIn("it can't be read: Invalid argument", out["failed"][0])
        self.assertIn(f"The newest good one: {first['telemetry'][0]}", out["failed"][0])
        (self.core / "sums" / f"{new['telemetry'][0]}.sha256").unlink()  # and the same without a sum
        code, out, _ = self.restore("b2", before=self.unreadable(self.core / "telemetry" / new["telemetry"][0]))
        self.assertIn("it can't be read: Invalid argument", out["failed"][0])
        code, out, err = self.restore("c", before=self.unreadable(self.core / "state" / new["dbs"][0]))
        self.assertEqual((code, out["restored"]), (0, [f"{first['dbs'][0]} -> eli_memory.db"]))
        self.assertIn("it can't be read: Invalid argument", err)

    @unittest.skipIf(os.name == "nt", "the modes of a folder do nothing there")
    def test_a_core_from_before_that_takes_no_files_can_be_restored(self):
        self.fill("a", 5)
        self.snapshot("a", 1)
        shutil.rmtree(self.core / "sums")
        made = "snapshot.Path.mkdir = lambda p, *a, **k: p.exists() or exec('raise OSError(30, \"read-only\")')\n"
        code, out, err = self.restore("b", before=made)
        self.assertEqual((code, len(out["restored"])), (0, 1), err)

    def test_what_could_not_be_compared_or_is_not_here_yet_is_said(self):
        self.fill("a", 5)
        first, = self.snapshot("a", 1)["dbs"]
        self.assertEqual(self.restore("b")[2], f"warn: this machine had no backup of its own. Taken: {first} (2026-12-01 "
                         f"00:00 UTC), from {first.split('-')[2]}\n")
        self.fill("a", 5)
        second, = self.snapshot("a", 2)["dbs"]
        file = self.core / "state" / second
        file.rename(self.root / "not-synced-yet")
        code, out, err = self.restore("c")
        self.assertEqual((code, out["restored"]), (0, [f"{first} -> eli_memory.db"]))
        self.assertIn(f"warn: {second} was saved later than the copy that was taken, and isn't here", err)
        (self.core / "state" / first).rename(self.root / "nor-this-one")  # only the sums are here
        code, out, err = self.restore("c0")
        self.assertEqual((code, out["restored"]), (0, []))
        self.assertIn(f"warn: {first} was saved and isn't here", err)
        self.assertIn(f"warn: {second} was saved and isn't here", err)
        (self.root / "nor-this-one").rename(self.core / "state" / first)
        (self.root / "not-synced-yet").rename(file)
        self.assertNotIn("isn't here", self.restore("d")[2])
        for n, damage in enumerate((lambda s: s.write_bytes(s.read_bytes()[:40]), lambda s: s.unlink())):
            damage(self.core / "sums" / f"{second}.sha256")
            code, _, err = self.restore(f"e{n}")
            self.assertEqual(code, 0)
            self.assertIn(f"warn: {second} could not be compared with what was saved", err)
            self.assertEqual(json.loads(self.tool("a", "status")[1])["not_checked"], [second])

    def test_restore_says_which_log_and_bundle_it_could_not_compare(self):
        self.fill("a", 5)
        (self.runtime("a") / "telemetry.jsonl").write_text('{"n": 1}\n' * 50)
        self.snapshot("a", 1)
        name = next((self.core / "repo").glob("*.bundle")).name
        log = next((self.core / "telemetry").glob("*.jsonl")).name

        def said(where):
            code, out, err = self.tool(where, "restore", "--force")
            self.assertEqual(code, 0, err)
            return [n for n in (name, log) if f"{n} could not be compared" in " ".join(json.loads(out)["notes"])]
        self.assertEqual(said("new"), [])
        for file in name, log:
            kept = self.core / "sums" / f"{file}.sha256"
            whole = kept.read_bytes()
            for left in (whole[:-len(whole) // 2], b"", None):  # cut, emptied, and not here yet
                kept.write_bytes(left) if left is not None else kept.unlink()
                self.assertEqual(said("new"), [file])
                self.assertEqual(said("a"), [log] if file == log else [])  # the fingerprint here tells it is whole
            kept.write_bytes(whole)
        bundle = self.core / "repo" / name
        bundle.write_bytes(bundle.read_bytes()[:-30])
        (self.core / "sums" / f"{name}.sha256").unlink()
        code, found, _ = self.restore("new", "--force")  # damaged is said once, not as unchecked too
        self.assertEqual((code, [n for n in found["notes"] if name in n]), (1, []))

    def test_a_newer_copy_of_another_machine_that_is_not_here_yet_is_named_on_a_new_one(self):
        for m in "ab":
            self.fill(m, 1)
        self.snapshot("a", 1)
        theirs, = self.snapshot("b", 2)["dbs"]
        (self.core / "state" / theirs).unlink()
        self.assertIn(f"warn: {theirs} was saved later", self.restore("new")[2])
        self.assertNotIn(theirs, self.restore("a", "--force")[2])  # it has its own, and that is the newest of those

    @unittest.skipIf(os.name == "nt", "no file can have such a name there")
    def test_a_database_with_an_odd_name_is_saved_too(self):
        self.fill("a", 1)
        (self.runtime("a") / "eli_memory.db").rename(os.fsdecode(bytes(self.runtime("a")) + b"/caf\xe9.db"))
        self.fill("a", 1)
        self.assertEqual(len(self.snapshot("a", 1)["dbs"]), 2)
        self.assertEqual(len(self.restore("b")[1]["restored"]), 2)

    def test_when_every_own_copy_is_damaged_each_is_named_and_so_is_another_machine(self):
        self.fill("a", 5)
        own = [self.snapshot("a", day)["dbs"][0] for day in (1, 2)]
        self.fill("b", 5)
        other, = self.snapshot("b", 3)["dbs"]
        for name in own:
            (self.core / "state" / name).write_bytes(b"")
        before = (self.runtime("a") / "eli_memory.db").read_bytes()
        code, out, _ = self.restore("a", "--force")
        self.assertEqual((code, out["restored"]), (1, []))
        for name in own:
            self.assertTrue(any(f.startswith(f"{name}: the snapshot is damaged") for f in out["failed"]))
        self.assertIn(other, out["failed"][-1])
        self.assertIn("--from", out["failed"][-1])
        self.assertEqual((self.runtime("a") / "eli_memory.db").read_bytes(), before)
        (self.core / "state" / other).write_bytes(b"")
        self.assertEqual(len(self.restore("new")[1]["failed"]), 3)

    def test_the_largest_copy_and_the_largest_whole_one_are_both_kept(self):
        self.fill("a", 300)
        good, bad = (self.snapshot("a", day)["dbs"][0] for day in (1, 2))
        data = bytearray((self.core / "state" / bad).read_bytes())
        data[len(data) // 2] ^= 255
        (self.core / "state" / bad).write_bytes(data)
        (self.runtime("a") / "eli_memory.db").unlink()
        self.fill("a", 1)
        for day in range(3, 9):
            self.snapshot("a", day)
        kept = {p.name for p in (self.core / "state").iterdir()}
        self.assertLessEqual({good, bad}, kept)  # the damaged one may be readable again later, as one that is only online
        self.assertEqual(len(kept), 7)

    def test_an_empty_database_does_not_stand_in_for_a_damaged_copy_of_a_full_one(self):
        self.fill("a", 5)
        name, = self.snapshot("a", 1)["dbs"]
        copy = self.core / "state" / name
        con = sqlite3.connect(copy)
        con.execute("DELETE FROM m")  # a whole database, and not the one that was saved
        con.commit()
        con.close()
        (self.runtime("a") / "eli_memory.db").unlink()
        self.fill("a", 0)
        self.assertEqual(self.tool("a", "snapshot", "--repo", str(self.repo))[0], 1)
        self.assertEqual([p.name for p in (self.core / "state").iterdir()], [name])

    def test_logs_of_this_machine_come_first(self):
        for m in "ab":
            self.fill(m, 1)
            (self.runtime(m) / "telemetry.jsonl").write_text("{}\n")
        mine, = self.snapshot("a", 1)["telemetry"]
        theirs, = self.snapshot("b", 2)["telemetry"]
        (self.core / "telemetry" / theirs).write_text("")
        self.assertEqual(self.restore("a", "--force")[0], 0)
        self.assertEqual(self.restore("new")[0], 1)
        (self.core / "telemetry" / mine).write_text("")
        self.assertIn(mine, self.restore("a", "--force")[1]["failed"][0])

    def test_a_bundle_that_is_cut_short_is_never_reported_as_good(self):
        self.fill("a", 3)
        name = self.snapshot("a", 1)["bundle"]
        bundle = self.core / "repo" / name
        good = bundle.read_bytes()
        pack = good.index(b"PACK")
        zeros = bytearray(good)
        zeros[pack + 20:pack + 40] = bytes(20)
        broken = {n: good[:n] for n in (0, 1, 15, 16, 17, 40, 61, pack - 1, pack, pack + 1, pack + 12, len(good) - 21, len(good) - 1)}
        for what, content in {**broken, "a block of zeros": bytes(zeros), "zeros at the start": bytes(64) + good[64:],
                              "all zeros": bytes(len(good)), "more at the end": good + b"x"}.items():
            bundle.write_bytes(content)
            for where in "a", f"new machine {what}":
                with self.subTest(what, where=where):
                    code, out, err = self.tool(where, "restore")
                    said = json.loads(out)
                    self.assertEqual((code, len(self.rows(where))), (1, 3), err)
                    self.assertIn("DAMAGED", said["bundle"])
                    self.assertIn(f"{name}: the repo's bundle is damaged", " ".join(said["failed"]))
            code, out, _ = self.tool("a", "status")
            self.assertEqual(code, 1)
            self.assertIn(name, " ".join(json.loads(out)["damaged"]))
        for at in (20, good.index(b" refs/heads/") + 13):  # git's own checksum doesn't cover the list of branches
            bundle.write_bytes(good[:at] + bytes([good[at] ^ 1]) + good[at + 1:])
            for where in "a", "new machine list":
                code, out, _ = self.tool(where, "restore")
                self.assertEqual((code, "its content isn't what was saved" in out), (1, True), at)
                code, out, _ = self.tool(where, "status")
                self.assertEqual((code, len(json.loads(out)["damaged"])), (1, 1), at)
        bundle.write_bytes(good)
        self.assertEqual(json.loads(self.tool("a", "status")[1])["not_checked"], [])
        (self.core / "repo" / "eli-older.bundle").write_bytes(good[:-1])
        os.utime(self.core / "repo" / "eli-older.bundle", (1, 1))
        self.assertEqual(self.tool("b", "restore")[0], 0)  # only the one that would be used counts
        bundle.write_bytes(good[:-1])
        (self.core / "repo" / "eli-older.bundle").write_bytes(good)
        os.utime(self.core / "repo" / "eli-older.bundle", (1, 1))
        self.assertIn("The next good one: eli-older.bundle", self.tool("b", "restore")[1])
        (self.core / "repo" / "eli-older.bundle").write_bytes(good[:-1])
        self.assertIn("The next good one: none", self.tool("b", "restore")[1])
        (self.core / "repo" / "eli-older.bundle").write_bytes(good)
        os.utime(self.core / "repo" / "eli-older.bundle", (1, 1))
        mark = self.runtime("b") / "eli-older.bundle.sha256"  # one that the setup script would refuse is no good one
        mark.write_text("0" * 64)
        self.assertIn("The next good one: none", self.tool("b", "restore")[1])
        for file in (self.core / "repo").glob("*.bundle"):
            file.unlink()
        code, out, _ = self.tool("b", "restore")
        self.assertEqual((code, json.loads(out)["bundle"]), (1, "there is none"))
        self.assertIn(f"{name}: the last complete snapshot made this bundle, and it isn't here", out)
        self.assertEqual(self.tool("b", "status")[0], 1)

    def test_bundles_that_cannot_be_listed_or_go_away_stop_no_database(self):
        self.fill("a", 3)
        name = self.snapshot("a", 1)["bundle"]
        for what, before in (("no list", "def no(*a): raise PermissionError(13, 'no')\nsnapshot.bundles = no\n"),
                             ("gone", "real = snapshot.bundles\ndef gone(*a):\n"
                                      "    found = real(*a)\n    [p.unlink(missing_ok=True) for p in found]\n    return found\nsnapshot.bundles = gone\n")):
            code, out, err = self.tool(what, "restore", before=before)
            self.assertEqual((code, len(self.rows(what))), (1, 3), err)
            self.assertNotIn("Traceback", err + self.tool(what, "status", before=before)[2])

    def test_a_bundle_that_is_put_aside_keeps_its_sum(self):
        self.fill("a", 1)
        name = self.snapshot("a", 1)["bundle"]
        self.repo = self.root / "another"  # without the commits that the bundle has
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True, env=self.env)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "--allow-empty", "-m", "other"], check=True, env=self.env)
        self.snapshot("a", 2)
        def status():
            found = json.loads(self.tool("a", "status")[1])
            return len(found["repo_bundle"]), len(found["damaged"]), found["not_checked"]
        self.assertEqual(status(), (2, 0, []), name)
        mine = self.core / "sums" / f"{name}.sha256"
        for day, before, said in ((3, lambda: mine.write_text("0" * 64 + "  1  x\n"), 0),  # as an older snapshot.py leaves it
                                  (4, lambda: (self.runtime("a") / f"{name}.sha256").unlink(), 0),
                                  (5, mine.unlink, 0)):  # none at all, and it fits the fingerprint
            subprocess.run(["git", "init", "-q", "-b", "main", str(self.root / f"r{day}")], check=True, env=self.env)
            self.repo = self.root / f"r{day}"
            subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "--allow-empty", "-m", str(day)], check=True, env=self.env)
            before()
            self.snapshot("a", day)
            self.assertEqual(status(), (day, said, []), day)
        kept = sorted(p for p in (self.core / "repo").iterdir() if p.name != name)[0]
        kept.write_bytes(kept.read_bytes()[:-1])  # not the first, and still named by status
        os.utime(kept, (1, 1))
        self.assertEqual(status()[1], 1)
        (self.core / "repo" / name).unlink()
        code, out, _ = self.tool("new", "restore")
        self.assertEqual(code, 0)  # another one is there to set up from
        self.assertIn(f"{name}: the last complete snapshot made this bundle, and it isn't here", " ".join(json.loads(out)["notes"]))

    def test_every_kind_of_whole_bundle_passes(self):
        def git(*args):
            subprocess.run(["git", "-C", str(repo), *args], check=True, env=self.env, capture_output=True)
        for kind in "sha1", "sha256":
            repo, file = self.root / kind, self.root / f"{kind}.bundle"
            subprocess.run(["git", "init", "-q", "-b", "main", f"--object-format={kind}", str(repo)], check=True, env=self.env)
            (repo / "f").write_bytes(os.urandom(3_000_000))  # more than one block
            git("add", "f")
            git("commit", "-q", "-m", "two\nlines")
            git("branch", "b\u00e9")
            git("tag", "-a", "-m", "x", "v1")
            for refs in (["--all"], ["main"], ["HEAD", "--glob=refs/heads/*"]):
                with self.subTest(kind, refs=refs):
                    git("bundle", "create", str(file), *refs)
                    self.assertIsNone(snapshot.bundle_damage(file))
            file.write_bytes(file.read_bytes()[:-1])
            self.assertIn("checksum", snapshot.bundle_damage(file))
            git("commit", "-q", "--allow-empty", "-m", "y")
            git("bundle", "create", str(file), "main~1..main")  # it names a commit it needs
            self.assertIsNone(snapshot.bundle_damage(file))

    def test_a_kill_between_the_bundle_and_its_fingerprint_leaves_one_that_fits(self):
        self.fill("a", 1)
        self.snapshot("a", 1)
        runtime = self.runtime("a")
        for step in range(1, 6):  # each rename of the bundle's part: both fingerprints, the bundle, its sum, the new one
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
            self.assertIn("checked: it fits", snapshot.check_bundle(self.core, runtime)[0], done)
            self.assertEqual(snapshot.status(self.core, runtime)["damaged"], [], done)
        self.assertEqual(len(done), 4)
        bundle, = (self.core / "repo").glob("*.bundle")
        bundle.write_bytes(bundle.read_bytes() + b"x")  # someone else's change is still seen, and not blessed
        self.assertIn("DAMAGED", snapshot.check_bundle(self.core, runtime)[0])
        for step, says in ((2, "DAMAGED"), (3, "checked: it fits")):  # the changed one is there, and then the new one
            done = []
            with mock.patch.dict(os.environ, self.env), mock.patch.object(snapshot, "atomic_publish", publish), \
                    mock.patch("sys.stderr"), self.assertRaises(KeyboardInterrupt):
                snapshot.snapshot_repo(self.core, runtime, self.repo)
            self.assertIn(says, snapshot.check_bundle(self.core, runtime)[0])


if __name__ == "__main__":
    unittest.main()
