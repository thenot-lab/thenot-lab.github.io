#!/usr/bin/env python3
"""Phase 2 acceptance tests (eli-os/plans/roadmap.md):
- escalation handoff carries the FULL short-term context, not a summary
- a stable (project, workflow, version, role) yields an identical cache key /
  byte-identical prefix; bumping the workflow version changes the key
Offline: in-memory SQLite, deterministic hash embedding, real brain-stack files. Tests that
need a database file make it in a throwaway folder.
"""

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import memory
import prompt_assembly


class ShortTermTests(unittest.TestCase):
    def setUp(self):
        self.conn = memory.connect(":memory:")
        self.st = memory.ShortTermStore(self.conn)

    def test_records_outputs_with_confidence(self):
        self.st.create_session("s", project="eli_guardian")
        self.st.append_output("s", "n3", "opus", "finding A", 0.55)
        ctx = self.st.get("s")
        self.assertEqual(len(ctx["intermediate_outputs"]), 1)
        self.assertEqual(ctx["intermediate_outputs"][0]["confidence"], 0.55)

    def test_missing_session_raises(self):
        with self.assertRaises(KeyError):
            self.st.append_message("nope", "user", "hi")
        self.st.create_session("s", project="p")  # and it left no transaction open
        self.st.append_message("s", "user", "hi")

    def test_an_id_in_use_is_refused_and_its_session_kept(self):
        self.st.create_session("s", project="a")
        self.st.append_message("s", "user", "keep me")
        for project in ("a", "b"):
            with self.assertRaisesRegex(
                    ValueError, r"there is a session 's' already.* evict\(\) it first, or use another id"):
                self.st.create_session("s", project=project)
        self.assertEqual(self.st.get("s")["project"], "a")
        self.assertEqual(self.st.get("s")["messages"], [{"role": "user", "content": "keep me"}])
        self.st.evict("s")
        self.st.create_session("s", project="b")
        self.assertEqual(self.st.get("s")["messages"], [])

    def test_a_session_needs_a_project(self):
        for project in (None, "", "  ", ["a"]):
            with self.subTest(project=project), self.assertRaisesRegex(ValueError, "a project is needed"):
                self.st.create_session("s", project=project)
        self.assertIsNone(self.st.get("s"))


class DatabaseFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "m.db"

    def connect(self, path=None):
        conn = memory.connect(path or self.db)
        self.addCleanup(conn.close)
        return conn

    def test_writers_at_once_lose_nothing(self):
        code = ("import sys, memory; st = memory.ShortTermStore(memory.connect(sys.argv[1]))\n"
                "print('ready', flush=True); sys.stdin.read()\n"  # until all of them are ready
                "for i in range(50): st.append_message('s', sys.argv[2], i)")
        memory.ShortTermStore(self.connect()).create_session("s", project="p")
        writers = [subprocess.Popen([sys.executable, "-c", code, str(self.db), str(n)], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    cwd=Path(memory.__file__).parent) for n in range(4)]
        for w in writers:
            self.assertEqual(w.stdout.readline(), "ready\n")
        for w in writers:
            w.stdin.close()
            w.stdin = None  # so that communicate() leaves it alone
        for w in writers:
            self.assertEqual((w.communicate()[1], w.returncode), ("", 0))
        kept = [(m["role"], m["content"]) for m in memory.ShortTermStore(self.connect()).get("s")["messages"]]
        self.assertEqual(sorted(kept), sorted((str(n), i) for n in range(4) for i in range(50)))

    def test_a_database_from_before_still_opens_and_shows_its_old_records_only_by_name(self):
        conn = self.connect()
        conn.execute("INSERT INTO short_term (session_id, updated_at) VALUES ('old', 0)")
        conn.execute("INSERT INTO long_term (id, text, embedding, created_at) VALUES ('m', 'no project', ?, 0)",
                     (memory.json.dumps(memory.hash_embed("x")),))
        conn.commit()
        conn = self.connect()
        st, lt = memory.ShortTermStore(conn), memory.LongTermStore(conn)
        lt.write("consulting", "finding", "t", "a client's finding")
        st.append_output("old", "n", "opus", "finding", 0.5)
        with self.assertRaisesRegex(ValueError, r"a project is needed.* Pass project=\.\.\., .*memory\.ALL_PROJECTS"):
            memory.assemble_handoff("old", st, lt, "why")
        named = memory.assemble_handoff("old", st, lt, "why", project="eli_guardian")
        self.assertEqual(named["relevant_memory"], [])
        self.assertEqual(len(named["short_term_context"]["intermediate_outputs"]), 1)
        self.assertEqual({h["text"] for h in lt.search("x", project=memory.ALL_PROJECTS)},
                         {"no project", "a client's finding"})
        lt.write("consulting", "decision", "t", "replaces it", supersedes="m")
        self.assertEqual({h["text"] for h in lt.search("x", project=memory.ALL_PROJECTS)},
                         {"replaces it", "a client's finding"})
        for blank in ("", "  "):
            conn.execute("UPDATE long_term SET project=?, superseded=0 WHERE id='m'", (blank,))
            lt.write("consulting", "decision", "t", "again", supersedes="m")
            self.assertEqual(conn.execute("SELECT superseded FROM long_term WHERE id='m'").fetchone()[0], 1)

    @unittest.skipIf(os.name == "nt", "this system has no file modes")
    def test_only_the_owner_can_open_a_new_database(self):
        def mode(path):
            return oct(path.stat().st_mode & 0o777)
        old_umask = os.umask(0o022)  # the usual one
        self.addCleanup(os.umask, old_umask)
        with mock.patch.dict(os.environ, {"ELI_RUNTIME": str(self.root / "new"), "ELI_MEMORY_DB": ""}), \
                mock.patch.object(memory, "OLD_DB", self.root / "none" / "eli_memory.db"):
            conn = memory.connect()
        self.addCleanup(conn.close)
        memory.LongTermStore(conn).write("p", "decision", "t", "x")
        self.assertEqual(mode(self.root / "new"), "0o700")
        self.assertEqual({p.name: mode(p) for p in (self.root / "new").iterdir()},
                         {f"eli_memory.db{x}": "0o600" for x in ("", "-wal", "-shm")})
        link = self.root / "link.db"
        link.symlink_to(self.root / "target.db")
        self.connect(link)
        self.assertEqual(mode(self.root / "target.db"), "0o600")
        sqlite3.connect(self.db).close()
        self.db.touch(0o640)
        self.db.chmod(0o640)
        self.connect()
        self.assertEqual(mode(self.db), "0o640")  # one that was there keeps its mode


class LongTermTests(unittest.TestCase):
    def setUp(self):
        self.conn = memory.connect(":memory:")
        self.lt = memory.LongTermStore(self.conn)

    def test_search_ranks_lexically_related_first(self):
        self.lt.write("eli_guardian", "decision", "auth uses parameterized queries",
                      "All auth.py database queries are parameterized.")
        self.lt.write("eli_guardian", "decision", "logging retention policy",
                      "Logs are retained for 30 days then rotated.")
        hits = self.lt.search("is auth.py vulnerable to sql injection via queries",
                              project="eli_guardian", k=2)
        self.assertEqual(hits[0]["title"], "auth uses parameterized queries")

    def test_project_filter(self):
        self.lt.write("eli_guardian", "decision", "g", "guardian note")
        self.lt.write("consulting", "decision", "c", "consulting note")
        hits = self.lt.search("note", project="consulting")
        self.assertTrue(all(h["project"] == "consulting" for h in hits))

    def test_write_back_supersedes_and_hides_old(self):
        old = self.lt.write("eli_guardian", "decision", "x", "old decision")
        self.lt.write("eli_guardian", "decision", "x", "new decision", supersedes=old)
        titles = [h["text"] for h in self.lt.search("decision", project="eli_guardian", k=5)]
        self.assertIn("new decision", titles)
        self.assertNotIn("old decision", titles)  # superseded hidden by default

    def test_without_a_project_nothing_is_read_or_written(self):
        self.lt.write("consulting", "finding", "c", "a client's finding")
        for project in (None, "", " ", ["consulting"]):
            with self.subTest(project=project):
                with self.assertRaisesRegex(ValueError, "a project is needed"):
                    self.lt.search("finding", project=project)
                with self.assertRaisesRegex(ValueError, "a project is needed"):
                    self.lt.write(project, "finding", "t", "x")
        self.assertEqual(self.lt.search("finding", project="*"), [])  # no name means all of them
        self.assertEqual(len(self.lt.search("finding", project=memory.ALL_PROJECTS)), 1)

    def test_one_project_cannot_hide_anothers_record(self):
        theirs = self.lt.write("consulting", "decision", "x", "theirs")
        for wrong in (theirs, "mem_none"):
            with self.subTest(wrong), self.assertRaisesRegex(KeyError, "no record .* in project 'eli_guardian'"):
                self.lt.write("eli_guardian", "decision", "x", "mine", supersedes=wrong)
        self.assertEqual([h["text"] for h in self.lt.search("x", project="consulting")], ["theirs"])
        self.assertEqual(self.lt.search("x", project="eli_guardian"), [])  # and nothing was half saved


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.ps = memory.PolicyStore()

    def test_force_top_tier_on_security_critical(self):
        matched = self.ps.force_top_tier({"output_is_security_critical": True})
        self.assertIn("output_is_security_critical", matched)

    def test_no_force_when_routine(self):
        self.assertEqual(self.ps.force_top_tier({"decision_is_high_impact": False}), [])

    def test_budget_and_target_present(self):
        self.assertEqual(self.ps.daily_ceiling("eli_guardian"), 2000000)
        self.assertEqual(self.ps.top_tier_share_target(), 0.10)

    def test_an_accented_project_name_is_read_in_any_locale(self):
        with tempfile.TemporaryDirectory() as tmp:
            seed = Path(tmp) / "seed.json"
            seed.write_bytes('{"policies": {"budgets": {"per_project_daily_token_ceiling": {"caf\u00e9": 7}}}}'
                             .encode("utf-8"))
            r = subprocess.run(
                [sys.executable, "-c", "import sys, memory; "
                 "print(memory.PolicyStore(sys.argv[1]).daily_ceiling('caf\\u00e9'))", str(seed)],
                cwd=Path(memory.__file__).parent, capture_output=True, text=True,
                env={**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"})
        self.assertEqual((r.stdout.strip(), r.returncode), ("7", 0), r.stderr)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.conn = memory.connect(":memory:")
        self.st = memory.ShortTermStore(self.conn)
        self.lt = memory.LongTermStore(self.conn)

    def test_handoff_carries_full_trace_not_a_summary(self):
        self.st.create_session("s", project="eli_guardian", cache_key="k1")
        # Two conflicting low-confidence outputs — the contradiction is the signal.
        self.st.append_output("s", "n3a", "opus", "SQLi likely in auth.py:42", 0.55)
        self.st.append_output("s", "n3b", "opus", "false positive, parameterized", 0.50)
        self.lt.write("eli_guardian", "decision", "auth parameterized",
                      "auth.py queries are parameterized")
        h = memory.assemble_handoff("s", self.st, self.lt,
                                    "conflicting_outputs_across_runs")
        # Full trace: every output preserved, with confidence — not condensed.
        self.assertFalse(h["is_summary"])
        outs = h["short_term_context"]["intermediate_outputs"]
        self.assertEqual(len(outs), 2)
        self.assertEqual({o["confidence"] for o in outs}, {0.55, 0.50})
        self.assertEqual(h["cache_key"], "k1")
        self.assertEqual(h["escalation_reason"], "conflicting_outputs_across_runs")
        self.assertTrue(h["relevant_memory"])  # prior decision retrieved

    def test_the_memory_is_of_the_named_project_or_else_the_sessions_own(self):
        self.st.create_session("s", project="a")
        self.st.append_output("s", "n", "opus", "finding", 0.5)
        for project in ("a", "b"):
            self.lt.write(project, "finding", "t", f"finding of {project}")
        for named, found in ((None, "a"), ("a", "a"), ("b", "b")):
            h = memory.assemble_handoff("s", self.st, self.lt, "why", project=named)
            self.assertEqual([m["text"] for m in h["relevant_memory"]], [f"finding of {found}"])


class PromptAssemblyTests(unittest.TestCase):
    def test_stable_prefix_and_key_are_deterministic(self):
        a1 = prompt_assembly.assemble("net_sec_hardening", "reasoner",
                                      "goal A", "plan", ["c1"], "ctx A")
        a2 = prompt_assembly.assemble("net_sec_hardening", "reasoner",
                                      "goal B", "analysis", ["c2"], "ctx B")
        # Different variable suffixes, identical stable prefix + cache key.
        self.assertEqual(a1["cache_key"], a2["cache_key"])
        self.assertEqual(a1["stable_prefix"], a2["stable_prefix"])
        self.assertNotEqual(a1["variable_suffix"], a2["variable_suffix"])

    def test_key_encodes_project_workflow_version_role(self):
        a = prompt_assembly.assemble("net_sec_hardening", "reasoner",
                                     "g", "plan", [], "")
        self.assertEqual(
            a["cache_key"],
            f"project:dominion|workflow:net_sec_hardening|version:{a['version']}|role:reasoner")

    def test_different_role_changes_key_but_reuses_body(self):
        a = prompt_assembly.assemble("net_sec_hardening", "reasoner", "g", "plan", [], "")
        b = prompt_assembly.assemble("net_sec_hardening", "auditor", "g", "plan", [], "")
        self.assertNotEqual(a["cache_key"], b["cache_key"])
        # The pattern/workflow body is shared; only the SYSTEM role line differs.
        self.assertIn("net_sec_hardening", a["stable_prefix"])
        self.assertIn("net_sec_hardening", b["stable_prefix"])

    def test_ui_workflow_version_is_2(self):
        a = prompt_assembly.assemble("ui_surface_design", "architect", "g", "plan", [], "")
        self.assertEqual(a["version"], "2.0")
        self.assertIn("version:2.0", a["cache_key"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
