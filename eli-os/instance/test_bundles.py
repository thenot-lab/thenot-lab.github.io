#!/usr/bin/env python3
"""No commit is lost when machines, repos and bundles come and go, and setup never takes a bad bundle.

Until 2027-01-01 every machine wrote the same eli.bundle, and a repo rebuilt from it had one branch,
so its next snapshot dropped the others. PowerShell can't be run here, so Setup reads the repo part
of bootstrap.ps1 and runs it: its ifs, its loop and its git lines, with real git. Only what is in
STAND_INS is done by Python instead. HOME and every ELI_ folder are throwaway. GitHub is a folder.
"""

import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import snapshot  # noqa: E402

SCRIPT = (HERE / "bootstrap.ps1").read_text(encoding="utf-8")
GITHUB = re.search(r'^\$GitHub = "(.+)"$', SCRIPT, re.M)[1]


def remove(folder):
    """git's objects are read-only files, and Windows deletes no such file."""
    for path in folder.rglob("*"):
        if path.is_file():
            path.chmod(0o600)
    shutil.rmtree(folder)


class Stopped(Exception):
    """The script's own throw."""


class Setup:
    """Runs part 3 of bootstrap.ps1, and says what it said."""

    STAND_INS = {
        "$HostTag =": lambda s: s.v.update(HostTag=s.host),
        "$Id =": lambda s: None,
        "$Found =": lambda s: s.v.update(Found=[
            SimpleNamespace(Name=p.name, BaseName=p.stem, FullName=str(p)) for p in s.bundles()]),
        "try { $Hash =": lambda s: s.v.update(Hash=s.hash(s.v["Bundle"])),
        "try { $Made =": lambda s: s.v.update(Made=snapshot.fingerprints(Path(s.v["Mark"]))),
        "$Heads = @(git -C $Runtime": lambda s: s.git("git -C $Runtime bundle list-heads $Bundle", into="Heads"),
        "$Heads = @(git -C $RepoDir": lambda s: s.git("git -C $RepoDir bundle unbundle $Bundle", into="Heads"),
        "$Rest =": lambda s: s.v.update(Rest=", ".join(f.Name for f in s.v["Found"] if f.Name != s.v["Used"])),
    }

    def __init__(self, core, runtime, host, env):
        self.core, self.runtime, self.host, self.env = core, runtime, host, dict(env)
        self.v, self.said = {"Core": str(core), "Runtime": str(runtime), "LASTEXITCODE": 0}, []
        core.mkdir(exist_ok=True)
        (core / "repo").mkdir(exist_ok=True)
        text = SCRIPT[SCRIPT.index("# 3. "):SCRIPT.index('Write-Host "repo: ')]
        text = re.sub(r"\|\n\s+", "| ", re.sub(r"(?m)\s*#(?![^\"]*\"[^\"]*$).*$", "", text))
        text = re.sub(r"(?m)^( *(?:if|elseif) \(.*\)) \{ (.*) \}$", r"\1 {\n\2\n}", text)
        code, depth = [], 0
        for line in filter(None, map(str.strip, text.splitlines())):
            if line.startswith("}"):
                depth, line = depth - 1, line[1:].strip()
            if line:
                code.append("    " * depth + self.python(line))
                depth += line.endswith("{")
        self.code = "\n".join(code)

    def bundles(self):
        with mock.patch.object(snapshot, "host", lambda: self.host):
            return snapshot.bundles(self.core, self.runtime)

    def python(self, line):
        for start in self.STAND_INS:
            if line.startswith(start):
                return f"s.STAND_INS[{start!r}](s)"
        if line.startswith("git "):
            return f"s.git({line!r})"
        if m := re.fullmatch(r"(Write-Host|Write-Warning|throw) (\".*\")", line):
            return f"s.{'stop' if m[1] == 'throw' else 'say'}({self.value(m[2])})"
        if m := re.fullmatch(r"\$env:(\w+) = (.+)", line):
            return f"s.env[{m[1]!r}] = {self.value(m[2])}"
        if m := re.fullmatch(r"\$(\w+) = (.+)", line):
            return f"s.v[{m[1]!r}] = {self.value(m[2])}"
        if m := re.fullmatch(r"foreach \(\$(\w+) in \$(\w+)\) \{", line):
            return f"for s.v[{m[1]!r}] in s.v[{m[2]!r}]:"
        if m := re.fullmatch(r"(if|elseif) \((.+)\) \{", line):
            return f"{m[1].replace('else', 'el')} {self.value(m[2])}:"
        return {"else {": "else:", "continue": "continue", "break": "break"}[line]

    def value(self, text):
        """A PowerShell expression as a Python one. Strings are filled in when it runs."""
        strings = re.findall('"[^"]*"', text)
        text = re.sub('"[^"]*"', "\0", text)
        for a, b in ((r"Get-ChildItem -LiteralPath (\S+) -Force \| Select-Object -First 1", r"s.filled(\1)"),
                     (r"Test-Path -LiteralPath (\$\w+|\(.+?\))", r"os.path.lexists(\1)"),
                     (r"Join-Path (\S+) ([\0$]\w*)", r"os.path.join(\1, \2)"),
                     (r"([^\s(]\S*) -match (\0)", r"s.match(\1, \2)"), (r"(\$\w+) -contains (\$\w+)", r"\2 in \1"),
                     (r"-eq", "=="), (r"-(not|and|or)\b", r"\1"),
                     (r"\$null", "None"), (r"\$false", "False"), (r"\$(\w+)", r"s.v['\1']")):
            text = re.sub(a, b, text)
        return re.sub("\0", lambda m: f"s.fill({strings.pop(0)[1:-1]!r})", text)

    def fill(self, text):
        text = re.sub(r"\$\(\$(\w+)\.(\w+)\)", lambda m: getattr(self.v[m[1]], m[2]), text)
        return re.sub(r"\$(\w+)", lambda m: str(self.v[m[1]]), text)

    def hash(self, file):
        try:
            return snapshot.file_hash(file)
        except OSError:
            return None

    def match(self, value, pattern):  # of a list it gives those that fit
        return [v for v in (value if isinstance(value, list) else [value]) if re.search(pattern, v)]

    def filled(self, folder):
        return os.listdir(folder)

    def git(self, line, into=None):
        r = subprocess.run([self.fill(w) for w in shlex.split(line)], env=self.env, capture_output=True, text=True)
        self.v["LASTEXITCODE"] = r.returncode
        if into:
            self.v[into] = r.stdout.splitlines()

    def say(self, text):
        self.said.append(text)

    def stop(self, text):
        raise Stopped(text)

    def run(self):
        exec(self.code, {"s": self, "os": os, "re": re})
        return "\n".join(self.said)


class BundleTests(unittest.TestCase):
    """A machine is a runtime folder, with the repo in it, as bootstrap.ps1 makes them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.core, self.github = self.root / "core", self.root / "github" / "repo"
        self.folder = self.core / "repo"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "ELI_"))}
        self.env.update(HOME=str(self.root), USERPROFILE=str(self.root), ELI_CORE=str(self.core),
                        GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        (self.root / ".gitconfig").write_text(f'[url "{self.github.as_posix()}"]\n\tinsteadOf = {GITHUB}\n')

    # ---- what can happen to a machine ---- #

    def git(self, machine, *args):
        return self.run_git("-C", str(self.repo(machine)), *args)

    def run_git(self, *args):
        r = subprocess.run(["git", *args], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def repo(self, machine):
        return self.root / machine / "repo"

    def commit(self, machine, branch):
        """A new branch with a commit that is nowhere else. Returns the commit."""
        self.git(machine, "checkout", "-q", "-b", branch)
        self.git(machine, "commit", "-q", "--allow-empty", "-m", f"{branch} on {machine}")
        made = self.git(machine, "rev-parse", "HEAD")
        self.git(machine, "checkout", "-q", "main")
        return made

    def new_repo(self, machine):
        self.repo(machine).mkdir(parents=True)
        self.git(machine, "init", "-q", "-b", "main")
        self.git(machine, "commit", "-q", "--allow-empty", "-m", "start")

    def remember(self, machine, value):
        (self.root / machine).mkdir(exist_ok=True)
        con = sqlite3.connect(self.root / machine / "eli_memory.db")
        con.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
        con.execute("INSERT INTO t VALUES (?)", (value,))
        con.commit()
        con.close()

    def tool(self, machine, *args, ok=True, host=None, when=None):
        r = subprocess.run([sys.executable, "-c", (
            "import sys, snapshot; name, now = sys.argv.pop(1), sys.argv.pop(1); snapshot.host = lambda: name\n"
            "if now: snapshot.stamp = lambda: now\n"
            "sys.exit(snapshot.main(sys.argv))"), host or machine, when or "", *args],
            cwd=HERE, env={**self.env, "ELI_RUNTIME": str(self.root / machine)}, capture_output=True, text=True)
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(list(self.root.rglob("*.part")), [])
        return json.loads(r.stdout), r.stderr

    def backup(self, machine, *args, repo=None, **how):
        if not (self.root / machine / "eli_memory.db").exists():
            self.remember(machine, "x")
        out, err = self.tool(machine, "snapshot", "--repo", str(self.repo(repo or machine)), *args, **how)
        return out["bundle"], err

    def setup_script(self, machine, host=None):
        """What bootstrap.ps1 does about the repo. Returns what it says."""
        (self.root / machine).mkdir(exist_ok=True)
        return Setup(self.core, self.root / machine, host or machine, self.env).run()

    def lose(self, machine):
        remove(self.root / machine)

    def refs(self, machine):
        lines = self.git(machine, "for-each-ref", "--format=%(refname) %(objectname)").splitlines()
        return dict(ln.split() for ln in lines)

    def heads(self, bundle):
        return self.run_git("bundle", "list-heads", str(self.folder / bundle))

    def names(self):
        return sorted(p.name for p in self.folder.iterdir())

    def as_named_before(self, name, old="eli.bundle"):
        (self.folder / name).replace(self.folder / old)

    # ---- nothing is lost ---- #

    def test_every_branch_survives_two_lost_machines(self):
        self.new_repo("a")
        made = {"refs/heads/not-pushed": self.commit("a", "not-pushed"),
                "refs/heads/deep/er": self.commit("a", "deep/er"),
                "refs/heads/main": self.git("a", "rev-parse", "main")}
        self.assertRegex(self.backup("a")[0], "^eli-a_[0-9a-f]{6}[.]bundle$")
        self.lose("a")
        self.setup_script("b")
        self.assertLessEqual(made.items(), self.refs("b").items())
        made["refs/heads/of-b"] = self.commit("b", "of-b")
        of_b = self.backup("b")[0]
        self.lose("b")
        said = self.setup_script("c")
        self.assertIn(f"{of_b} not checked", said)
        self.assertEqual(said.count("bundles not used: eli-a_"), 1)
        self.assertLessEqual(made.items(), self.refs("c").items())
        self.assertEqual(self.git("c", "status", "--porcelain"), "")
        self.assertEqual(self.git("c", "rev-parse", "--abbrev-ref", "HEAD"), "main")
        self.setup_script("c")  # running it again changes none of them
        self.assertLessEqual(made.items(), self.refs("c").items())

    def test_branches_of_a_plain_clone_and_of_another_repo_survive_too(self):
        self.new_repo("a")
        lost = self.commit("a", "not-pushed")
        self.as_named_before(self.backup("a")[0])
        self.run_git("clone", "-q", str(self.folder / "eli.bundle"), str(self.repo("b")))
        self.assertNotIn("refs/heads/not-pushed", self.refs("b"))  # as the old bootstrap.ps1 left it
        of_b = Path(self.backup("b")[0]).stem
        self.setup_script("c")
        self.assertEqual(self.refs("c")[f"refs/remotes/bundle/{of_b}/origin/not-pushed"], lost)

        self.new_repo("d")  # as from GitHub, and it has gone its own way
        self.git("d", "commit", "-q", "--allow-empty", "-m", "its own")
        own = self.refs("d")
        of_c = Path(self.backup("c")[0]).stem
        self.setup_script("d")
        self.assertLessEqual(own.items(), self.refs("d").items())
        self.assertEqual(self.refs("d")[f"refs/remotes/bundle/{of_c}/main"], self.refs("c")["refs/heads/main"])

    def test_two_clones_on_one_machine_do_not_overwrite_each_other(self):
        for clone in ("a", "other"):
            self.new_repo(clone)
        made = [self.commit("a", "of-a"), self.commit("other", "of-other")]
        name, err = self.backup("a")
        self.assertEqual(err, "")
        for n, clone in enumerate(("other", "a", "other", "a")):
            err = self.backup("a", repo=clone, when=f"20270101T00000{n}Z")[1]
            self.assertEqual("doesn't have" in err, n < 2)  # each is put aside once
        self.assertEqual(len(self.names()), 3)
        for n, commit in enumerate(made):
            self.assertIn(commit, self.heads(name.replace(".", f"_20270101T00000{n}Z.")))
        self.commit("other", "more")
        self.backup("a", repo="other", when="20270101T000005Z")
        before = {n: (self.folder / n).read_bytes() for n in self.names()}
        err = self.backup("a", when="20270101T000000Z", ok=False)[1]  # not over one that was put aside
        self.assertIn("Run this again", err)
        self.assertEqual({n: (self.folder / n).read_bytes() for n in self.names()}, before)

    def test_one_put_aside_counts_only_if_all_of_it_can_be_read(self):
        for clone in ("a", "other"):
            self.new_repo(clone)
        lost = self.commit("a", "of-a")
        name = self.backup("a")[0]
        bad = self.folder / name.replace(".", "_20270101T000000Z.")
        bad.write_bytes((self.folder / name).read_bytes()[:-20])  # its list of heads is whole
        self.assertIn(lost, self.heads(bad.name))
        self.assertIn("doesn't have", self.backup("a", repo="other", when="20270101T000001Z")[1])
        kept = self.folder / name.replace(".", "_20270101T000001Z.")
        self.run_git("clone", "-q", "--bare", str(kept), str(self.root / "whole"))
        self.assertIn(lost, self.heads(kept.name))

    def test_a_lock_that_cannot_be_used_is_said_and_leaves_the_old_bundle(self):
        self.new_repo("a")
        good = (self.folder / self.backup("a")[0]).read_bytes()
        lock = self.root / "a" / "snapshot.lock"
        lock.write_bytes(b"not a database at all" * 99)
        for make, why in ((lambda: None, "delete it when no snapshot is running"),
                          (lambda: (lock.unlink(), lock.mkdir()), "Check that")):
            make()
            self.commit("a", f"more-{len(why)}")
            name, err = self.backup("a", ok=False)
            self.assertIsNone(name)
            self.assertRegex(err, f"INCOMPLETE: the repo was not backed up.*two snapshots can't be kept apart.*{why}")
            self.assertEqual((self.folder / self.names()[0]).read_bytes(), good)
            self.assertEqual(len(self.names()), 1)
        lock.rmdir()
        self.backup("a")

    def test_a_damaged_repo_does_not_replace_a_good_bundle(self):
        self.new_repo("a")
        (self.repo("a") / "file").write_bytes(os.urandom(3000))
        self.git("a", "add", "file")
        self.git("a", "commit", "-q", "-m", "a file")
        self.git("a", "gc", "-q")
        good = (self.folder / self.backup("a")[0]).read_bytes()
        pack, = (self.repo("a") / ".git" / "objects" / "pack").glob("*.pack")
        pack.chmod(0o600)
        data = bytearray(pack.read_bytes())
        data[len(data) // 2] ^= 255
        pack.write_bytes(data)
        self.assertIn("BACKUP INCOMPLETE", self.backup("a", ok=False)[1])
        self.assertEqual((self.folder / self.names()[0]).read_bytes(), good)

    def test_a_branch_that_shares_its_name_is_saved_too(self):
        self.new_repo("github")
        self.git("github", "branch", "-q", "dep")
        self.run_git("clone", "-q", str(self.github), str(self.repo("a")))
        made = [self.commit("a", b) for b in ("work", "origin/dep", "deep/er")]
        self.git("a", "tag", "work", "main")
        name, err = self.backup("a")
        self.assertEqual(err, "")
        for commit in made:
            self.assertIn(commit, self.heads(name))

    def test_two_snapshots_never_run_at_once_on_one_machine(self):
        self.new_repo("a")
        runtime = self.root / "a"
        with mock.patch.dict(os.environ, {**self.env, "ELI_RUNTIME": str(runtime)}), \
                mock.patch.object(snapshot, "LOCK_SECONDS", 0.1), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            args = ["snapshot.py", "snapshot", "--repo", str(self.repo("a"))]
            with snapshot.one_at_a_time(runtime), self.assertRaisesRegex(SystemExit, "another snapshot of"):
                snapshot.main(args)
            self.assertFalse((runtime / "machine-id").exists() or self.names())
            snapshot.main(args)
        self.assertEqual(len(self.names()), 1)

    def test_a_repo_that_was_deleted_and_cloned_again_does_not_overwrite_the_old_work(self):
        self.new_repo("github")
        self.run_git("clone", "-q", str(self.github), str(self.repo("a")))
        lost = self.commit("a", "not-pushed")
        name = self.backup("a")[0]
        remove(self.repo("a"))
        self.run_git("clone", "-q", str(self.github), str(self.repo("a")))
        err = self.backup("a")[1]
        kept, = [n for n in self.names() if n != name]
        self.assertIn(f"warn: {name} holds commits that {self.repo('a')} doesn't have", err)
        self.assertIn(f"was kept as {kept}", err)
        self.assertIn(lost, self.heads(kept))
        self.assertEqual(self.backup("a")[1], "")  # once
        # a branch that was deleted or rewritten here is no reason: the commit is still in this repo
        self.commit("a", "done-with")
        self.backup("a")
        self.git("a", "branch", "-q", "-D", "done-with")
        self.git("a", "commit", "-q", "--amend", "--allow-empty", "-m", "better")
        self.assertEqual(self.backup("a")[1], "")
        (self.folder / name).write_bytes(b"junk")  # what it held can't be told
        self.assertIn("can't be read, so it was kept as", self.backup("a", when="20270101T000000Z")[1])
        self.assertEqual(len(self.names()), 3)

    def test_a_worktree_is_backed_up_too(self):
        self.new_repo("a")
        (self.root / "b").mkdir()
        self.git("a", "worktree", "add", "-q", str(self.repo("b")), "-b", "beside")
        self.assertTrue((self.repo("b") / ".git").is_file())
        self.git("b", "commit", "-q", "--allow-empty", "-m", "in the worktree")
        made = self.git("b", "rev-parse", "HEAD")
        for machine in ("b", "a"):  # from either one, every branch
            self.assertIn(f"{made} refs/heads/beside", self.heads(self.backup(machine)[0]))

    def test_what_cannot_be_bundled_is_said_and_removes_nothing(self):
        self.new_repo("a")
        for n in range(1, 5):
            self.backup("a", when=f"20270101T00000{n}Z")
        self.remember("a", "y")
        bundle = self.folder / self.names()[0]
        good = bundle.read_bytes()

        self.commit("a", "second")
        self.git("a", "merge", "-q", "second")
        self.run_git("clone", "-q", "--depth", "1", f"file://{self.repo('a').as_posix()}", str(self.repo("shallow")))
        self.repo("a/repo/inside").mkdir(parents=True)  # no repo, in one
        self.repo("empty").mkdir(parents=True)
        self.git("empty", "init", "-q")
        self.new_repo("broken")
        first = self.git("broken", "rev-parse", "main")
        self.git("broken", "commit", "-q", "--allow-empty", "-m", "on top")
        gone = self.repo("broken") / ".git" / "objects" / first[:2] / first[2:]
        gone.chmod(0o600)  # as in remove()
        gone.unlink()
        for n, (repo, why) in enumerate((("nowhere", "git can't use "), ("a/repo/inside", "git can't use "),
                                         ("empty", "has no commit on the branch that is checked out"),
                                         ("shallow", "Run `git fetch --unshallow` in it"),
                                         ("broken", "git made no bundle of ")) * 2):
            with self.subTest(repo):
                name, err = self.backup("a", repo=repo, ok=False, when=f"20270101T0001{n:02}Z")
                self.assertIsNone(name)
                self.assertRegex(err, f"BACKUP INCOMPLETE: the repo was not backed up.*{re.escape(why)}")
                self.assertEqual(bundle.read_bytes(), good)
                self.assertEqual(len(self.names()), 1)
        self.assertEqual(len(list((self.core / "state").iterdir())), 14)  # all of them, more than are kept
        self.git("shallow", "fetch", "-q", "--unshallow")  # what the message says to do
        self.backup("a", repo="shallow")

    # ---- two machines with one name ---- #

    def test_two_machines_with_one_name_keep_their_own_backups(self):
        for machine in ("win", "wsl"):
            self.new_repo(machine)
            self.commit(machine, f"of-{machine}")
        self.remember("win", "precious")
        (self.root / "win" / "telemetry.jsonl").write_text("precious\n")
        self.backup("win", host="pc", when="20261201T000000Z")
        for day in range(1, 9):  # more than are kept
            self.remember("wsl", "much more " * 1000)
            (self.root / "wsl" / "telemetry.jsonl").write_text("{}\n")
            self.assertEqual(self.backup("wsl", host="pc", when=f"202612{day + 1:02}T000000Z")[1], "")
        self.assertEqual(self.backup("win", host="pc", when="20261202T000000Z")[1], "")
        self.assertEqual(len(self.names()), 2)
        for machine, held in (("win", "precious"), ("wsl", "much more " * 1000)):
            (self.root / machine / "eli_memory.db").unlink()
            out, err = self.tool(machine, "restore", host="pc")
            self.assertIn(": checked: ", out["bundle"])
            self.assertEqual("from other machines there is state-eli_memory-pc_" in err, machine == "win")
            with sqlite3.connect(self.root / machine / "eli_memory.db") as con:
                self.assertEqual(con.execute("SELECT v FROM t").fetchone()[0], held)
            con.close()
            self.assertIn(f"fits the fingerprint at {self.root / machine}", self.setup_script(machine, host="pc"))
        self.assertIn("precious\n", [p.read_text() for p in (self.core / "telemetry").iterdir()])

    def test_what_was_named_the_old_way_still_works(self):
        self.new_repo("a")
        name = self.backup("a")[0]
        self.as_named_before(name, "eli-a.bundle")
        for p in (self.core / "state").iterdir():
            p.replace(p.with_name(re.sub("_[0-9a-f]{6}-", "-", p.name)))
        self.lose("a")
        self.assertIn("eli-a.bundle not checked", self.setup_script("a"))
        out, err = self.tool("a", "restore")
        self.assertEqual(len(out["restored"]), 1)
        self.assertRegex(err, "^warn: eli-a.bundle could not be compared with what was saved: .+\nwarn: .+ made this bundle, and it isn't here. .+\nwarn: .+ could not be compared with what was saved: .+\nwarn: this machine had no backup of its own. "
                              "Taken: state-eli_memory-a-.+, from a\n$")
        self.backup("a")
        self.assertEqual(len(self.names()), 2)  # the old one is left alone
        self.assertEqual(len(list((self.core / "state").iterdir())), 2)

    def test_the_order_in_which_bundles_are_tried(self):
        self.folder.mkdir(parents=True)
        (self.root / "a").mkdir()
        (self.root / "a" / "machine-id").write_text("0a1b2c\n")
        names = ["eli-b_111111.bundle", "eli-aa.bundle", "eli.bundle",  # newest first
                 "eli-a_222222.bundle", "eli-a_0a1b2c_20270101T000000Z.bundle", "eli-a.bundle", "eli-a_0a1b2c.bundle"]
        odd = ["eli-a-LAPTOP.bundle", "eli-a (1).bundle", "eli-a.bundle.part", "notes.bundle"]
        for age, name in enumerate(odd + names):
            (self.folder / name).touch()
            os.utime(self.folder / name, (1800000000 - age,) * 2)
        with mock.patch.object(snapshot, "host", lambda: "a"):
            self.assertEqual([p.name for p in snapshot.bundles(self.core, self.root / "a")],
                             names[-1:] + names[3:6] + names[:3])
            self.assertEqual([p.name for p in snapshot.bundles(self.core, self.root)], names[3:] + names[:3])
        # PowerShell sorts by the same things, and that can't be run here
        self.assertIn(f"$_.Name -cmatch '^{snapshot.BUNDLE_NAME}$'", SCRIPT)
        self.assertRegex(SCRIPT, r'Sort-Object \{ [^}]+"eli-\$\{HostTag\}_\$Id\.bundle" \}, \{ [^}]+"\^eli-\$\{HostTag\}'
                                 r'\[_\.\]" \}, LastWriteTimeUtc, Name -Descending')
        self.assertIn('-creplace "[^A-Za-z0-9]", ""', SCRIPT)

    def test_a_name_keeps_only_plain_letters_and_digits_of_the_host(self):
        for name, tag in (("My-Box_2.lan", "mybox2"), ("-", "host"), ("Bob (2)", "bob2"), ("a/../b", "a"),
                          ("b\u00fcro", "bro"), ("\u0130x\u212a", "x"), ("\u65e5\u672c", "host")):
            with mock.patch.object(snapshot.socket, "gethostname", lambda: name):
                self.assertEqual(snapshot.host(), tag)
                self.assertRegex(f"eli-{snapshot.machine(self.root)}.bundle", f"^{snapshot.BUNDLE_NAME}$")

    # ---- bootstrap.ps1 ---- #

    def test_a_bundle_that_cannot_be_cloned_is_named_and_the_next_one_tried(self):
        self.new_repo("github")
        outer = self.root / "x"  # an enclosing repo, which git must never take for ours
        outer.mkdir()
        self.run_git("init", "-q", "-b", "main", str(outer))
        self.run_git("-C", str(outer), "commit", "-q", "--allow-empty", "-m", "theirs")
        outer_refs = self.run_git("-C", str(outer), "for-each-ref")
        self.new_repo("a")
        lost = self.commit("a", "not-pushed")
        good = self.backup("a")[0]
        cut = self.folder / "eli-x.bundle"
        cut.write_bytes((self.folder / good).read_bytes()[:-20])
        said = self.setup_script("x")
        self.assertIn("eli-x.bundle could not be cloned", said)
        self.assertIn("bundles not used: eli-x.bundle", said)
        self.assertEqual(self.refs("x")["refs/heads/not-pushed"], lost)

        (self.folder / good).unlink()
        remove(self.repo("x"))
        said = self.setup_script("x")
        self.assertIn("bundles not used: eli-x.bundle", said)
        self.assertEqual(self.refs("x")["refs/remotes/origin/main"], self.git("github", "rev-parse", "main"))

        for repo in ("github", "x"):
            remove(self.repo(repo))
        with self.assertRaisesRegex(Stopped, "There is no repo: no bundle in .+ could be used, and GitHub"):
            self.setup_script("x")
        self.assertFalse(self.repo("x").exists())
        self.assertEqual(self.run_git("-C", str(outer), "for-each-ref"), outer_refs)

    def test_a_bundle_cut_so_early_that_git_sees_an_empty_repo_is_named_and_the_next_one_tried(self):
        self.new_repo("a")
        lost = self.commit("a", "not-pushed")
        good = self.backup("a")[0]
        cut = self.folder / "eli-x.bundle"
        for size in (0, 16, 40, 61):
            with self.subTest(size):
                cut.write_bytes((self.folder / good).read_bytes()[:size])
                if self.repo("x").exists():
                    remove(self.repo("x"))
                self.assertIn("eli-x.bundle is damaged", self.setup_script("x"))
                self.assertEqual(self.refs("x")["refs/heads/not-pushed"], lost)
                self.assertIn("eli-x.bundle is damaged", self.setup_script("x"))  # a repo that is there is left as it is

    def test_a_cut_bundle_is_never_taken_for_a_repo_that_is_there(self):
        self.new_repo("github")
        self.new_repo("a")
        self.backup("a")
        self.setup_script("x")  # it has all but the branch below
        self.commit("a", "rescued")
        good = self.folder / self.backup("a")[0]
        whole = good.read_bytes()
        end = whole.index(b"PACK")
        cut = self.folder / "eli-x.bundle"
        for size in sorted({*range(20, end + 14, 9), end - 1, end, len(whole) - 1}):
            with self.subTest(size, end=end):
                cut.write_bytes(whole[:size])
                said = self.setup_script("x")
                self.assertRegex(said, "eli-x.bundle (is damaged|could not be read into the repo)")
                self.assertIn(f"refs/remotes/bundle/{good.stem}/rescued", self.refs("x"))

    def test_a_bundle_that_cannot_be_read_is_named_and_the_next_one_tried(self):
        self.new_repo("a")
        self.backup("a")
        (self.folder / "eli-x.bundle").write_bytes(b"in use")
        real = Setup.hash
        with mock.patch.object(Setup, "hash", lambda s, file: None if file.endswith("eli-x.bundle") else real(s, file)):
            said = self.setup_script("x")
        self.assertIn("eli-x.bundle could not be read", said)
        self.assertIn("bundles not used: eli-x.bundle", said)
        self.assertIn("refs/heads/main", self.refs("x"))

    def test_an_existing_repo_gets_the_branches_that_a_bundle_has_as_remote_ones_only(self):
        self.new_repo("github")
        lost = self.commit("github", "not-pushed")
        self.run_git("clone", "-q", str(self.github), str(self.repo("a")))  # as from an old bundle
        name = Path(self.backup("a")[0]).stem
        self.new_repo("b")
        for _ in range(2):  # and again changes nothing
            self.setup_script("b")
            refs = self.refs("b")
            self.assertEqual(refs[f"refs/remotes/bundle/{name}/origin/not-pushed"], lost)
        self.git("github", "checkout", "-q", "not-pushed")  # rewritten on GitHub, as Dependabot does
        self.git("github", "commit", "-q", "--amend", "--allow-empty", "-m", "better")
        self.git("a", "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*")
        self.backup("a")
        said = self.setup_script("b")
        self.assertIn("nothing needs to be done", said)
        self.assertNotIn("Keep that file", said)
        self.assertEqual(self.refs("b"), refs)
        self.backup("b")
        self.setup_script("b")
        own = Path([n for n in self.names() if n != f"{name}.bundle"][0]).stem
        self.assertEqual({r for r in self.refs("b") if r not in refs}, {f"refs/remotes/bundle/{own}/main"})

    def test_a_folder_with_files_and_no_repo_stops_it(self):
        self.new_repo("a")
        self.backup("a")
        outer = self.root / "x"
        (self.repo("x") / "left").mkdir(parents=True)
        self.run_git("init", "-q", "-b", "main", str(outer))
        with self.assertRaisesRegex(Stopped, "holds files but no git repo. Nothing was changed"):
            self.setup_script("x")
        self.assertEqual(self.run_git("-C", str(outer), "for-each-ref"), "")
        (self.repo("x") / ".git").mkdir()  # as a clone that was killed may leave it
        self.assertIn("could not be read into the repo", self.setup_script("x"))
        self.assertEqual(self.run_git("-C", str(outer), "for-each-ref"), "")
        remove(self.repo("x"))
        self.repo("x").mkdir()  # an empty one is fine
        self.setup_script("x")
        self.assertIn("refs/heads/main", self.refs("x"))

    def test_running_it_again_deletes_and_replaces_nothing_that_was_rescued(self):
        self.new_repo("a")
        lost = [self.commit("a", "x"), self.commit("a", "y")]
        self.as_named_before(self.backup("a")[0])
        self.new_repo("b")
        self.setup_script("b")
        rescued = {f"refs/remotes/bundle/eli/{b}": c for b, c in zip("xy", lost)}
        self.assertLessEqual(rescued.items(), self.refs("b").items())
        with open(self.root / ".gitconfig", "a") as f:
            f.write("[fetch]\n\tprune = true\n")
        own = self.backup("b")[0]
        self.setup_script("b")  # from its own bundle, which has no heads x and y
        self.assertLessEqual(rescued.items(), self.refs("b").items())

        self.new_repo("c")  # and the old name now holds something else
        new = self.commit("c", "x")
        (self.folder / own).unlink()
        self.as_named_before(self.backup("c")[0])
        said = self.setup_script("b")
        self.assertIn("not every branch came out", said)
        self.assertLessEqual(rescued.items(), self.refs("b").items())
        self.git("b", "branch", "-q", "kept", "bundle/eli/x")  # what the message says to do
        self.git("b", "branch", "-q", "-rd", "bundle/eli/x")
        self.setup_script("b")
        self.assertEqual(self.refs("b")["refs/remotes/bundle/eli/x"], new)
        held = self.heads(self.backup("b")[0])
        for commit in (*lost, new):
            self.assertIn(commit, held)

    def test_a_clone_from_a_bundle_gets_its_updates_from_github(self):
        self.new_repo("github")
        self.run_git("clone", "-q", str(self.github), str(self.repo("a")))
        self.commit("a", "not-pushed")
        self.backup("a")
        self.setup_script("b")
        self.assertEqual(self.git("b", "config", "remote.origin.url"), GITHUB)
        self.assertEqual([r for r in self.refs("b") if r.startswith("refs/remotes/origin/")], [])  # it has none of these
        self.git("github", "commit", "-q", "--allow-empty", "-m", "news")
        self.git("b", "pull", "-q", "origin", "main")  # as the README says
        self.assertEqual(self.git("b", "rev-parse", "main"), self.git("github", "rev-parse", "main"))

    def test_a_bundle_that_was_changed_is_never_used(self):
        self.new_repo("github")
        self.new_repo("a")
        name = self.backup("a")[0]
        mark = self.root / "a" / f"{name}.sha256"
        self.new_repo("evil")
        self.commit("evil", "planted")
        self.run_git("-C", str(self.repo("evil")), "bundle", "create", "-q", str(self.folder / name), "--all", "HEAD")
        before = self.refs("a")
        self.assertIn(f"{name} CHANGED", self.setup_script("a"))
        self.assertEqual(self.refs("a"), before)
        remove(self.repo("a"))
        said = self.setup_script("a")
        self.assertIn(f"bundles not used: {name}", said)
        self.assertNotIn("refs/heads/planted", self.refs("a"))  # it came from GitHub
        mark.write_text(f"{snapshot.file_hash(self.folder / name).upper()}  x\n")
        self.assertIn(f"{name} checked", self.setup_script("a"))
        mark.write_bytes(b"\x80\x81 x")
        self.assertIn(f"{name} not checked", self.setup_script("a"))


if __name__ == "__main__":
    unittest.main()
