#!/usr/bin/env python3
"""Phase 4 acceptance tests (eli-os/plans/roadmap.md):
- a scan produces a report where every finding carries evidence and every
  remediation is tagged prevent/detect/respond/recover
- a contested finding escalates to the top tier (n4 runs) and is logged
Also: no secret leaves the scanned file, the report says what was read, and a
model can only add notes.
Offline: scans a temp fixture with planted vulnerabilities; no LLM required.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

import guardian

VULN = textwrap.dedent('''
    import subprocess, pickle, hashlib
    API_KEY = "EXAMPLE-not-a-real-secret"          # hardcoded-secret
    def run(cmd, blob, user_id):
        subprocess.run(cmd, shell=True)             # shell-true
        data = pickle.loads(blob)                   # pickle-loads
        h = hashlib.md5(user_id.encode())           # weak-hash (contested)
        q = f"SELECT * FROM users WHERE id = {user_id}"   # sql-fstring
        return eval(data)                           # code-eval
''')

CLEAN = "def add(a, b):\n    return a + b\n"


class GuardianReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        (Path(self.tmp) / "vuln.py").write_text(VULN, encoding="utf-8")
        self.report = guardian.run_guardian(self.tmp)

    def test_scan_found_the_planted_vulns(self):
        rules = {t["threat"] for t in self.report["threat_model"]}
        self.assertTrue(rules)
        self.assertGreaterEqual(self.report["finding_count"], 5)

    def test_every_threat_carries_evidence(self):
        for t in self.report["threat_model"]:
            self.assertIn(":", t["evidence"])  # file:line: snippet
            self.assertTrue(t["evidence"].startswith("vuln.py:"))

    def test_every_hardening_change_is_phase_tagged_and_cites_evidence(self):
        self.assertTrue(self.report["hardening_baseline"])
        for h in self.report["hardening_baseline"]:
            self.assertIn(h["phase"], {"prevent", "detect", "respond", "recover"})
            self.assertTrue(h["evidence"])
            self.assertTrue(h["closes"])

    def test_coverage_spans_all_four_phases(self):
        cov = self.report["coverage"]
        for phase in ("prevent", "detect", "respond", "recover"):
            self.assertTrue(cov[phase], f"phase {phase} is empty")

    def test_pipeline_ran_all_stages(self):
        st = self.report["_graph_statuses"]
        self.assertEqual(st["n1"], "done")
        self.assertEqual(st["n5"], "done")


class EscalationTests(unittest.TestCase):
    def test_contested_finding_escalates_and_is_logged(self):
        tmp = tempfile.mkdtemp()
        # weak-hash is the contested rule (confidence 0.55) -> must escalate.
        (Path(tmp) / "c.py").write_text("import hashlib\nh = hashlib.md5(x)\n", encoding="utf-8")
        report = guardian.run_guardian(tmp)
        self.assertTrue(report["escalated"])                      # n4 ran
        self.assertEqual(report["_graph_statuses"]["n4"], "done")
        self.assertIn("weak-hash:c.py:2", report["contested_findings"])

    def test_no_contested_finding_skips_top_tier(self):
        tmp = tempfile.mkdtemp()
        # code-eval is high-confidence, not contested -> n4 skipped.
        (Path(tmp) / "e.py").write_text("y = eval(z)\n", encoding="utf-8")
        report = guardian.run_guardian(tmp)
        self.assertFalse(report["escalated"])
        self.assertEqual(report["_graph_statuses"]["n4"], "skipped")


class CleanScanTests(unittest.TestCase):
    def test_clean_code_yields_no_findings_but_valid_report(self):
        tmp = tempfile.mkdtemp()
        (Path(tmp) / "ok.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        report = guardian.run_guardian(tmp)
        self.assertEqual(report["finding_count"], 0)
        self.assertIn("no findings", report["open_questions"][0])
        # Four-phase contract still holds (empty phases scoped out with a reason).
        for phase in ("prevent", "detect", "respond", "recover"):
            self.assertTrue(report["coverage"][phase])


class ModelFnTests(unittest.TestCase):
    def test_model_fn_refines_each_stage(self):
        tmp = tempfile.mkdtemp()
        (Path(tmp) / "e.py").write_text("y = eval(z)\n", encoding="utf-8")
        seen = []

        def model_fn(tier, stage, findings):
            seen.append((tier, stage))
            return [{"id": f["id"], "note": "looked at"} for f in findings]
        guardian.run_guardian(tmp, model_fn=model_fn)
        stages = {s for _, s in seen}
        self.assertIn("triage", stages)
        self.assertIn("semantic", stages)


class ProjectTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name)
        self.dir = self.top / "project"
        self.dir.mkdir()

    def put(self, name, text):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def link(self, name, to):
        try:
            os.symlink(to, self.dir / name)
        except OSError:  # Windows, without the right to make links
            self.skipTest("cannot make links here")

    def skipped(self, **kwargs):
        return guardian.run_guardian(self.dir, **kwargs)["scan_coverage"]["skipped"]


class SecretsStayInTheFileTests(ProjectTestCase):
    def test_a_secret_is_masked_and_still_located(self):
        self.put("app.py", "x = 1\nself.DB_PASSWORD = 'FAKE-hunter2'\n")
        threat = guardian.run_guardian(self.dir)["threat_model"][0]
        self.assertEqual(threat["evidence"], "app.py:2: PASSWORD = ***")
        self.assertEqual(threat["id"], "hardcoded-secret:app.py:2")

    def test_text_before_the_keyword_is_never_shown(self):
        for line in ("# Authorization: Bearer FAKEhunter2token='abcdef'", "u = \"FAKE-hunter2_token='abcdef'\"",
                     "FAKEhunter2.token = 'abcdef'"):
            with self.subTest(line=line):
                self.put("app.py", line + "\n")
                self.assertEqual([f["evidence"] for f in guardian.scan(self.dir)[0]], ["app.py:1: token = ***"])

    def test_every_secret_on_a_line_is_counted_and_no_name_is_widened(self):
        for line, shown in (
                ("DB_PASSWORD='FAKE-hunter2'; STRIPE_TOKEN = 'FAKE-hunter2'", "2 found: PASSWORD = ***, TOKEN = ***"),
                ("f(token='FAKE-hunter2', x=1, token='FAKE-hunter3', secret=\"FAKE-hunter4\")", "3 found: token = ***, secret = ***"),
                ("Bearer hunter2zq9token='FAKE-x'; hunter2secret='FAKE-x'", "2 found: token = ***, secret = ***"),
                ("password='oops token='FAKE-hunter2'", "2 found: password = ***, token = ***"),
                ("token='short'; api_key='FAKE-hunter2'", "api_key = ***")):
            with self.subTest(line=line):
                self.put("app.py", line + "\n")
                [finding] = guardian.scan(self.dir)[0]
                self.assertEqual(finding["evidence"], "app.py:1: " + shown)
                self.assertNotIn("hunter", json.dumps(finding))

    def test_a_password_that_looks_like_a_call_is_not_shown(self):
        self.put("app.py", "PASSWORD = 'subprocess.huntersecret(x, shell=True)'\n")
        findings, _ = guardian.scan(self.dir)
        self.assertEqual(sorted(f["evidence"] for f in findings),
                         ["app.py:1: PASSWORD = ***", "app.py:1: subprocess.*(... shell=True)"])

    def test_no_rule_copies_the_line_it_matched(self):
        for line in ("eval(x, 'FAKE-hunter2')", "subprocess.run('db -pFAKE-hunter2', shell=True)",
                     "pickle.loads(get('FAKE-hunter2'))", "hashlib.md5(b'FAKE-hunter2')",
                     "f\"select FAKE-hunter2 {name}\"", "get(key='FAKE-hunter2', verify=False)",
                     "token = 'FAKE-hunter2'"):
            with self.subTest(line=line):
                self.put("app.py", line + "\n")
                findings, _ = guardian.scan(self.dir)
                self.assertEqual(len(findings), 1)
                self.assertNotIn("hunter2", json.dumps(findings))


class CoverageTests(ProjectTestCase):
    def refused(self, target):
        with self.assertRaises(guardian.GuardianError) as caught:
            guardian.run_guardian(target)
        return str(caught.exception)

    def test_a_target_that_is_not_a_folder_is_refused(self):
        for target in (self.dir / "typo", self.put("a.py", "x = 1\n"), ""):
            with self.subTest(target=target):
                self.assertIn("not a folder", self.refused(target))

    def test_a_folder_with_nothing_to_read_is_refused_and_says_why(self):
        self.assertIn("read 0 file(s)", self.refused(self.dir))
        self.put("notes.txt", "password = 'x'\n")
        self.put("test_a.py", "x = 1\n")
        self.put("venv/b.py", "x = 1\n")
        said = self.refused(self.dir)
        for part in ("files that are not .py: 1", "test files: 1", "folders never scanned (.git, venv, ...): 1"):
            self.assertIn(part, said)
        self.put("__init__.py", "")  # a file, but nothing in it
        self.assertIn("read 1 file(s), 0 line(s)", self.refused(self.dir))

    def test_the_report_says_what_was_read_and_skipped(self):
        for name in ("a.py", "pkg/b.py"):
            self.put(name, CLEAN)
        self.put("bad.py", "eval(x)\n")
        self.put("README.md", "text\n")
        report = guardian.run_guardian(self.dir)
        self.assertEqual(report["scan_coverage"], {
            "files_read": 3, "lines_read": 5, "skipped": {"files that are not .py": 1}})
        self.assertEqual(report["asset_topology_map"], "read 3 file(s), 5 line(s); skipped "
                         "files that are not .py: 1. Findings in: bad.py")

    def test_only_a_newline_ends_a_line(self):
        (self.dir / "a.py").write_bytes("x = '\x0c \x0b \x1c \x85 \u2028 \u2029'\r\n\x0c\r\neval(x)\r\n\neval(y)".encode())
        report = guardian.run_guardian(self.dir)
        self.assertEqual([t["id"] for t in report["threat_model"]], ["code-eval:a.py:3", "code-eval:a.py:5"])
        self.assertEqual(report["scan_coverage"]["lines_read"], 5)

    def test_the_report_says_what_is_looked_for_as_the_rules_have_it(self):
        self.put("a.py", CLEAN)
        rule = {"id": "r", "re": "(x)", "shows": "{}", "stride": "I", "threat": "A new threat", "confidence": 1}
        with mock.patch.object(guardian, "RULES", [*guardian.RULES, rule]):
            [said] = [a for a in guardian.run_guardian(self.dir)["assumptions"] if "looked for" in a]
        for part in ("on single lines only: ", "; Hardcoded credential; ", "; A new threat. Anything else is not reported"):
            self.assertIn(part, said)

    def test_the_report_claims_nothing_that_no_one_checked(self):
        self.put("a.py", "eval(x)\n")
        said = json.dumps(guardian.run_guardian(self.dir))
        for claim in ("home_executable", "home-executable", "attacker_profile", "control_tradeoffs"):
            self.assertNotIn(claim, said)

    def test_what_cannot_be_read_is_counted(self):
        self.put("a.py", CLEAN)
        self.put("locked.py", "eval(x)\n")
        (self.dir / "wide.py").write_bytes("eval(x)\n".encode("utf-16"))
        read = Path.read_bytes

        def read_bytes(path):
            if path.name == "locked.py":
                raise PermissionError(13, "no")
            return read(path)
        with mock.patch.object(Path, "read_bytes", read_bytes):
            skipped = self.skipped()
        self.assertEqual(skipped, {"files that can't be read": 1, "files that are not plain text": 1})

    def test_a_folder_that_cannot_be_listed_is_counted(self):
        self.put("a.py", CLEAN)
        self.put("locked/b.py", "eval(x)\n")
        scandir = os.scandir

        def refuse(path):
            if os.path.basename(path) == "locked":
                raise PermissionError(13, "no")
            return scandir(path)
        with mock.patch("os.scandir", refuse):
            self.assertEqual(self.skipped(), {"folders that can't be read": 1})

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no pipes here")
    def test_a_pipe_is_counted_and_does_not_hang_the_scan(self):
        self.put("a.py", CLEAN)
        os.mkfifo(self.dir / "pipe.py")
        run = subprocess.run([sys.executable, guardian.__file__, str(self.dir)],
                             capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(json.loads(run.stdout)["scan_coverage"]["skipped"], {"files that can't be read": 1})

    def test_links_leading_outside_are_skipped(self):
        outside = self.top / "project-other"  # starts with the project's own path
        outside.mkdir()
        (outside / "s.py").write_text("token = 'FAKE-hunter2'\n", encoding="utf-8")
        self.put("a.py", "eval(x)\n")
        self.link("out.py", outside / "s.py")
        self.link("up.py", "../project-other/s.py")
        self.link("outdir", outside)
        self.link("inside.py", "a.py")
        report = guardian.run_guardian(self.dir)
        self.assertEqual(report["scan_coverage"]["skipped"], {"links leading outside": 3})
        self.assertEqual([t["asset"] for t in report["threat_model"]], ["a.py", "inside.py"])

    def test_links_to_folders_inside_are_counted_and_read_once(self):
        self.put("pkg/a.py", "eval(x)\n")
        self.link("again", "pkg")
        self.link("pkg/loop", "..")
        report = guardian.run_guardian(self.dir)
        self.assertEqual(report["scan_coverage"]["skipped"], {"links to folders, not followed": 2})
        self.assertEqual([t["asset"] for t in report["threat_model"]], [str(Path("pkg", "a.py"))])

    def test_names_close_to_a_skipped_one_are_read(self):
        for name in ("testing.py", "B.PY", "latest_test.py", "environment/c.py"):
            self.put(name, "eval(x)\n")
        report = guardian.run_guardian(self.dir)
        self.assertEqual((report["finding_count"], report["scan_coverage"]["skipped"]), (4, {}))

    def test_no_file_is_read_in_the_machines_own_encoding(self):
        self.put("a.py", "eval('é')\n")
        run = subprocess.run([sys.executable, "-X", "warn_default_encoding", "-W", "error::EncodingWarning",
                              guardian.__file__, str(self.dir)], capture_output=True, encoding="utf-8")
        self.assertEqual((run.returncode, run.stderr), (0, ""))

    def test_a_project_reached_through_a_link_is_read(self):
        self.put("a.py", "eval(x)\n")
        os.rename(self.dir, self.top / "real")
        self.link("", self.top / "real")
        self.assertEqual(guardian.run_guardian(self.dir)["finding_count"], 1)

    def test_a_long_line_is_cut_and_counted(self):
        self.put("a.py", "eval(x);" + " " * guardian.MAX_LINE + "pickle.loads(y)\nexec(z)\n")
        report = guardian.run_guardian(self.dir)
        self.assertEqual(report["scan_coverage"]["skipped"], {"ends of lines over 10000 characters": 1})
        self.assertEqual([t["id"] for t in report["threat_model"]], ["code-eval:a.py:1", "code-eval:a.py:2"])

    def test_no_rule_slows_down_on_a_hostile_line(self):
        # Far over the cut: a pattern that starts over at each repeat takes many seconds here.
        size = 40 * guardian.MAX_LINE
        began = time.monotonic()
        for piece in ("select {a", "subprocess.a(shell ", "subprocess.a(", "token = '", "token ", "eval ",
                      "verify ", "a"):
            for rule in guardian.RULES:
                found = list(re.finditer(rule["re"], (piece * size)[:size]))
                if found and "then" in rule:
                    re.search(rule["then"], (piece * size)[:size])
        self.assertLess(time.monotonic() - began, 5)

    def test_the_command_line_fails_loudly(self):
        run = subprocess.run([sys.executable, guardian.__file__, str(self.dir / "typo")],
                             capture_output=True, encoding="utf-8")
        self.assertEqual((run.returncode, run.stdout), (2, ""))
        self.assertIn("nothing was scanned", run.stderr)


class ModelOnlyAddsNotesTests(ProjectTestCase):
    IDS = ["code-eval:a.py:1", "weak-hash:a.py:2"]

    def run_with(self, reply, stage=None):
        """Every stage, or only the named one, gets `reply`; the others note everything."""
        self.put("a.py", "eval(x)\nhashlib.md5(y)\n")

        def model_fn(_tier, name, findings):
            if stage in (None, name):
                return reply(findings) if callable(reply) else reply
            return [{"id": f["id"], "note": "ok", "verdict": "confirmed"} for f in findings]
        report = guardian.run_guardian(self.dir, model_fn=model_fn)
        self.assertEqual([(t["id"], t["confidence"]) for t in report["threat_model"]],
                         list(zip(self.IDS, (0.85, 0.55))))  # whatever the reply
        return report

    def test_an_empty_reply_removes_nothing_and_is_listed(self):
        report = self.run_with([])
        self.assertEqual(report["not_reviewed"], self.IDS)
        self.assertEqual(report["finding_count"], 2)

    def test_a_finding_left_out_by_one_step_is_listed(self):
        report = self.run_with(lambda fs: [{"id": fs[0]["id"], "note": "seen"}], "semantic")
        self.assertEqual(report["not_reviewed"], ["weak-hash:a.py:2"])
        self.assertEqual([s["not_reviewed"] for s in report["model_steps"]], [[], [], ["weak-hash:a.py:2"], []])

    def test_a_note_stands_beside_the_scanners_own_confidence(self):
        report = self.run_with(lambda fs: [dict(f, note="unlikely", confidence=0.01, threat="none", stride="R")
                                           for f in fs], "triage")
        threat = report["threat_model"][0]
        self.assertEqual(threat["model_notes"][0], {"stage": "triage", "tier": "haiku", "note": "unlikely",
                                                    "suggested_confidence": 0.01})
        self.assertEqual((threat["threat"], threat["stride"]), ("Arbitrary code execution via eval/exec", "E"))
        self.assertTrue(report["escalated"])

    def test_a_models_doubt_sends_a_finding_to_the_top_tier(self):
        self.put("a.py", "eval(x)\n")  # not contested by its rule

        def model_fn(_tier, stage, findings):
            return [{"id": f["id"], "note": "n", "confidence": 0.3} for f in findings if stage == "semantic"]
        report = guardian.run_guardian(self.dir, model_fn=model_fn)
        self.assertTrue(report["escalated"])
        self.assertEqual(report["contested_findings"], ["code-eval:a.py:1"])
        self.assertEqual(report["threat_model"][0]["verdict"], "needs a verdict")

    def test_what_counts_as_contested(self):
        rule = {"id": "r", "re": "(x)", "shows": "{}", "stride": "I", "threat": "t"}
        self.put("a.py", "x\n")
        for own, flag, suggested, contested in ((0.9, True, 0.9, True), (0.59, False, 0.9, True),
                                                (0.6, False, 0.6, False), (0.9, False, 0.59, True)):
            with self.subTest(own=own, flag=flag, suggested=suggested), \
                    mock.patch.object(guardian, "RULES", [dict(rule, confidence=own, contested=flag)]):
                report = guardian.run_guardian(self.dir, model_fn=lambda _t, stage, fs: [
                    {"id": f["id"], "note": "n", "confidence": suggested} for f in fs])
                self.assertEqual(report["contested_findings"], ["r:a.py:1"] * contested)
                self.assertEqual(report["_graph_statuses"]["n4"], "done" if contested else "skipped")

    def test_escalated_is_true_only_once_the_top_tier_has_ruled(self):
        self.put("a.py", "hashlib.md5(y)\n")
        report = guardian.run_guardian(self.dir)  # no model
        self.assertEqual((report["escalated"], report["_graph_statuses"]["n4"]), ("needs a verdict", "done"))
        self.assertEqual(self.run_with([], "verdict")["escalated"], "needs a verdict")
        self.assertIs(self.run_with([], "triage")["escalated"], True)

    def test_the_verdict_step_owes_an_answer_only_on_contested_findings(self):
        report = self.run_with([], "verdict")
        self.assertEqual(report["model_steps"][3]["not_reviewed"], ["weak-hash:a.py:2"])
        self.assertEqual(report["not_reviewed"], ["weak-hash:a.py:2"])

    def test_only_the_first_note_for_a_finding_counts(self):
        report = self.run_with(lambda fs: [{"id": f["id"], "note": f"{v} it", "verdict": v, "confidence": c}
                                           for v, c in (("disputed", 0.2), ("confirmed", 0.9)) for f in fs],
                               "verdict")
        threat = report["threat_model"][1]
        self.assertEqual(threat["verdict"], "disputed")
        self.assertEqual(threat["model_notes"][3:], [{"stage": "verdict", "tier": "top", "note": "disputed it",
                                                      "suggested_confidence": 0.2, "verdict": "disputed"}])
        self.assertEqual(report["model_steps"][3]["ignored_replies"], 2)
        self.assertEqual(report["contested_findings"], ["weak-hash:a.py:2"])  # as sent to the top tier

    def test_a_long_note_is_cut_and_says_so(self):
        for size, end in ((2000, "n"), (2001, "n [cut at 2000 characters]")):
            report = self.run_with(lambda fs: [{"id": f["id"], "note": "n" * size} for f in fs], "triage")
            self.assertEqual(report["threat_model"][0]["model_notes"][0]["note"], "n" * 1999 + end)

    def test_a_model_is_sent_the_finding_and_nothing_more(self):
        self.put("a.py", "hashlib.md5(y)\n")
        sent = {}
        guardian.run_guardian(self.dir, model_fn=lambda _t, stage, fs: sent.update({stage: fs}) or [])
        finding = {"id": "weak-hash:a.py:1", "rule": "weak-hash", "file": "a.py", "line": 1, "stride": "I",
                   "threat": "Weak hash for security-sensitive data", "confidence": 0.55, "contested": True,
                   "evidence": "a.py:1: hashlib.md5(...)"}
        self.assertEqual(sent, {"triage": [finding], "stride": [finding], "semantic": [finding],
                                "verdict": [dict(finding, verdict="needs a verdict")]})

    def test_changing_the_list_it_was_sent_changes_nothing(self):
        def wreck(findings):
            for f in findings:
                f.update(confidence=0, threat="none")
            findings.clear()
            return findings
        self.run_with(wreck)

    def test_replies_without_a_known_id_or_a_note_are_only_counted(self):
        bad = [{"note": "a new one"}, {"id": "made-up:z.py:9", "note": "x"}, {"id": ["a"], "note": "x"},
               {"id": self.IDS[0]}, {"id": self.IDS[0], "note": " "}, "text", None]
        report = self.run_with(bad)
        self.assertEqual([s["ignored_replies"] for s in report["model_steps"]], [7] * 4)
        self.assertEqual(report["not_reviewed"], self.IDS)

    def test_odd_confidence_and_verdict_values_are_dropped(self):
        for odd in (float("nan"), -1, 2, True, "0.1", [0.1]):
            with self.subTest(odd=odd):
                report = self.run_with(lambda fs: [{"id": f["id"], "note": "n", "confidence": odd, "verdict": odd}
                                                   for f in fs])
                self.assertEqual(report["threat_model"][1]["verdict"], "needs a verdict")
                self.assertEqual(report["not_reviewed"], [self.IDS[1]])
                self.assertNotIn("suggested_confidence", json.dumps(report))

    def test_a_verdict_comes_only_from_the_verdict_stage(self):
        self.put("a.py", "hashlib.md5(y)\n")
        report = guardian.run_guardian(self.dir)  # no model
        self.assertEqual(report["threat_model"][0]["verdict"], "needs a verdict")
        self.assertEqual(report["threat_model"][0]["confidence"], 0.55)
        self.assertEqual(report["not_reviewed"], ["weak-hash:a.py:1"])
        for verdict in ("confirmed", "disputed"):
            report = self.run_with(lambda fs: [{"id": f["id"], "note": "n", "verdict": verdict} for f in fs])
            self.assertEqual(report["threat_model"][1]["verdict"], verdict)
            self.assertNotIn("verdict", report["threat_model"][0])
            self.assertEqual(report["not_reviewed"], [])

    def test_a_failed_step_says_why_without_the_errors_text(self):
        def fail(_findings):
            try:
                raise OSError(111, "refused for FAKE-hunter2")
            except OSError as e:
                raise RuntimeError("bad header FAKE-hunter2") from e
        report = self.run_with(fail, "stride")
        step = report["model_steps"][1]
        self.assertEqual((step["stage"], step["status"]), ("stride", "failed"))
        self.assertEqual(step["error"], "RuntimeError, caused by ConnectionRefusedError 111")
        self.assertEqual(report["not_reviewed"], self.IDS)
        self.assertNotIn("hunter2", json.dumps(report))

    def test_an_error_shows_its_numbers_and_never_a_code_that_is_text(self):
        def failing(cause=None, **attributes):
            def fail(_findings):
                error = type("ApiError", (Exception,), attributes)()
                if cause is None:
                    raise error
                try:
                    raise cause
                except type(cause):
                    raise error  # noqa: B904 — no `from`, as most code does it
            return fail
        for fail, said in ((failing(code="FAKE-hunter2"), "ApiError"),
                           (failing(code="FAKE-hunter2", status_code=429), "ApiError 429"),
                           (failing(KeyError("FAKE-hunter2"), code=500), "ApiError 500, caused by KeyError")):
            with self.subTest(said=said):
                report = self.run_with(fail, "stride")
                self.assertEqual(report["model_steps"][1]["error"], said)
                self.assertNotIn("hunter2", json.dumps(report))

    def test_an_error_or_a_reply_that_breaks_when_read_fails_only_that_step(self):
        def broken(*_):
            raise RuntimeError("FAKE-hunter2")

        def fail(_findings):
            raise type("OddError", (Exception,), {"code": property(broken)})

        def half_read(findings):
            def entries(_self):
                yield {"id": findings[0]["id"], "note": "half"}
                broken()
            return type("OddList", (list,), {"__iter__": entries})()
        for reply, said in ((fail, "OddError"), (half_read, "RuntimeError")):
            with self.subTest(said=said):
                report = self.run_with(reply, "semantic")
                self.assertEqual([s["status"] for s in report["model_steps"]], ["done", "done", "failed", "done"])
                self.assertEqual(report["model_steps"][2]["error"], said)
                self.assertEqual(report["not_reviewed"], self.IDS)
                self.assertNotIn("half", json.dumps(report))

    def test_each_step_calls_its_model_once_even_if_that_fails(self):
        self.put("a.py", "eval(x)\n")
        for answer in ({"return_value": []}, {"return_value": None}, {"side_effect": TimeoutError}):
            with self.subTest(answer=answer):
                model_fn = mock.Mock(**answer)
                guardian.run_guardian(self.dir, model_fn=model_fn)
                self.assertEqual(model_fn.call_count, 3)  # three stages

    def test_with_no_findings_no_model_is_asked_and_the_steps_say_so(self):
        self.put("a.py", CLEAN)
        model_fn = mock.Mock(return_value=[])
        report = guardian.run_guardian(self.dir, model_fn=model_fn)
        model_fn.assert_not_called()
        self.assertEqual([(s["stage"], s["status"], s["error"]) for s in report["model_steps"]],
                         [(stage, "no findings, so no model was asked", None) for stage in ("triage", "stride", "semantic")])

    def test_a_reply_that_is_not_a_list_is_a_failure(self):
        for reply in (None, {}, "no findings"):
            with self.subTest(reply=reply):
                self.assertEqual(self.run_with(reply)["model_steps"][0]["error"], "the reply was not a list")

    def test_a_stage_of_our_own_that_breaks_says_which(self):
        self.put("a.py", "eval(x)\n")
        with self.assertRaises(guardian.GuardianError) as caught:
            guardian.run_guardian(self.dir, playbooks={"code_injection": {"FAKE-hunter2": 1}})
        self.assertIn("'n5': 'KeyError'", str(caught.exception))


class EndToEndTests(ProjectTestCase):
    def test_no_secret_appears_in_any_output_or_in_what_the_model_is_sent(self):
        self.put("app.py", textwrap.dedent('''
            import hashlib, pickle, subprocess
            API_KEY = "FAKE-S3CRET-01"
            db.password='FAKE-S3CRET-02'; token = "FAKE-S3CRET-03"
            # Authorization: Bearer FAKES3CRET17token='abcdef'
            r = get(url, headers={"Authorization": "Bearer FAKE-S3CRET-04"}, verify=False)
            subprocess.run("mysql -pFAKE-S3CRET-05", shell=True)  # FAKE-S3CRET-06
            h = hashlib.sha1("FAKE-S3CRET-07" + user)
            d = pickle.loads(get("k", "FAKE-S3CRET-16"))
            q = f"select * from t where k = 'FAKE-S3CRET-08' and id = {user}"
            x = eval(fetch("https://u:FAKE-S3CRET-09@example.test/"))
            notes = """
            exec( FAKE-S3CRET-10
            """
        ''') + "secret = 'FAKE-S3CRET-11" + "x" * guardian.MAX_LINE + "'; eval(y)\n")
        self.put("test_app.py", "token = 'FAKE-S3CRET-12'\n")
        self.put(".env", "TOKEN='FAKE-S3CRET-13'\n")
        (self.top / "outside.py").write_text("token = 'FAKE-S3CRET-14'; eval(x)\n", encoding="utf-8")
        self.link("linked.py", self.top / "outside.py")
        sent = []

        def model_fn(tier, stage, findings):
            sent.append(json.dumps([tier, stage, findings]))
            if stage == "semantic":
                raise ValueError("Invalid header value b'FAKE-S3CRET-15'")
            return [{"id": f["id"], "note": "read"} for f in findings[1:]]

        cli = subprocess.run([sys.executable, guardian.__file__, str(self.dir)],
                             capture_output=True, encoding="utf-8")
        with mock.patch("sys.stdout") as out, mock.patch("sys.stderr") as err:
            report = guardian.run_guardian(self.dir, model_fn=model_fn)
        self.assertEqual((out.write.call_count, err.write.call_count), (0, 0))
        self.assertEqual((cli.returncode, cli.stderr), (0, ""))
        self.assertEqual(json.loads(cli.stdout)["finding_count"], report["finding_count"])
        self.assertEqual({t["id"].split(":")[0] for t in report["threat_model"]},
                         {r["id"] for r in guardian.RULES})
        self.assertEqual({s["stage"]: s["status"] for s in report["model_steps"]},
                         {"triage": "done", "stride": "done", "semantic": "failed", "verdict": "done"})
        self.assertEqual(report["scan_coverage"]["skipped"], {
            "files that are not .py": 1, "links leading outside": 1, "test files": 1,
            "ends of lines over 10000 characters": 1})
        for text in (cli.stdout, json.dumps(report), *sent):
            self.assertNotIn("S3CRET", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
