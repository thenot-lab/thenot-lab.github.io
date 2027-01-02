#!/usr/bin/env python3
"""This repo is a public website, so the instance tool must never publish from it.

Before 2027-01-01 `handoff --push` ran `git add -A` here and pushed whatever lay in the
folder. The tests run the real command line in a throwaway repo full of private-looking
loose files, and look at what reached the remote. Offline: the remote is a local folder.
"""

import ast
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "snapshot.py"


class HandoffPushTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("GIT_", "ELI_", "OneDrive", "ONEDRIVE"))}
        self.env.update(HOME=str(self.root), ELI_CORE=str(self.root / "core"),
                        ELI_RUNTIME=str(self.root / "runtime"), GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.public, self.repo = self.root / "public.git", self.root / "repo"
        self.script = self.repo / "eli-os" / "instance" / "snapshot.py"
        self.script.parent.mkdir(parents=True)
        shutil.copy(SCRIPT, self.script)
        self.git(None, "init", "-q", "--bare", str(self.public))
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-q", "-m", "start")
        self.git(self.repo, "remote", "add", "origin", str(self.public))
        self.git(self.repo, "push", "-q", "origin", "main")
        for name in ("client-notes.txt", "local.env", "eli_memory.db"):
            (self.repo / name).write_text("PRIVATE-MARKER")
        self.note = self.root / "note.md"
        self.note.write_text("# Handoff\nhello\n", encoding="utf-8")
        self.before = self.state()

    def git(self, cwd, *args):
        r = subprocess.run(["git", *args], cwd=cwd, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def state(self):
        return (self.git(self.public, "for-each-ref"), self.git(self.repo, "for-each-ref"),
                self.git(self.repo, "rev-parse", "--abbrev-ref", "HEAD"),
                self.git(self.repo, "status", "--porcelain=v1"))

    def run_tool(self, *args):
        return subprocess.run([sys.executable, str(self.script), *args], cwd=self.repo,
                              env=self.env, capture_output=True, text=True)

    def handoffs(self):
        return list((self.root / "core" / "handoffs").glob("*.md"))

    def test_push_refuses_in_every_form(self):
        for form in (["--push", "handoff"], ["--push"], ["--push", ""], ["--push=handoff"]):
            for args in (["--write", str(self.note), *form], [*form, "--write", str(self.note)]):
                with self.subTest(args=args[:2]):
                    r = self.run_tool("handoff", *args)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn("nothing was saved or sent", r.stderr)
                    self.assertEqual(r.stdout, "")
                    self.assertEqual(self.handoffs(), [])
                    self.assertEqual(self.state(), self.before)
        r = self.run_tool("--push", "handoff", "handoff", "--write", str(self.note))
        self.assertIn("nothing was saved or sent", r.stderr)
        self.assertFalse((self.root / "core").exists())  # every refusal comes before any write

    def test_write_still_saves_the_note_and_touches_no_repo(self):
        r = self.run_tool("handoff", "--write", str(self.note))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([p.read_text(encoding="utf-8") for p in self.handoffs()],
                         ["# Handoff\nhello\n"])
        self.assertEqual(self.run_tool("handoff", "--read").stdout, "# Handoff\nhello\n\n")
        self.assertEqual(self.state(), self.before)

    def test_git_only_reads_this_repo_and_makes_a_local_bundle(self):
        nodes = list(ast.walk(ast.parse(SCRIPT.read_text(encoding="utf-8"))))
        lists = [n.elts for n in nodes if isinstance(n, (ast.List, ast.Tuple)) and n.elts
                 and getattr(n.elts[0], "value", None) == "git"]
        self.assertEqual([ast.unparse(words) for words in lists[0]], ["'git'", "'-C'", "str(repo)", "*args"])
        self.assertEqual(len(lists), 1)  # git() is the only place that runs it
        calls = [[getattr(a, "value", None) for a in n.args[:2]] for n in nodes
                 if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "git"]
        self.assertEqual(sorted(calls), [["bundle", "create"], ["bundle", "list-heads"], ["cat-file", "--batch-check"],
                                         ["clone", "-q"],  # of a bundle, to see that all of it can be read
                                         ["rev-parse", "--is-shallow-repository"]])


if __name__ == "__main__":
    unittest.main()
