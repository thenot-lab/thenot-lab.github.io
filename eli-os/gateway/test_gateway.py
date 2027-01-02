#!/usr/bin/env python3
"""Phase 1 acceptance tests (eli-os/plans/roadmap.md):
- a request with each task type routes to the tier the policy predicts
- every call writes a telemetry record in the telemetry_spec schema
Offline by design — no API key, no network (dry_run everywhere).
"""

import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gateway


class RoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = gateway.load_policy()

    def test_every_project_override_routes_as_policy_predicts(self):
        tiers = set(self.policy["tiers"])
        for project, overrides in self.policy["project_overrides"].items():
            for task_type, value in overrides.items():
                expected = gateway._resolve_override(value)
                if expected["tier"] not in tiers:  # e.g. top_tier_access: escalation_only
                    continue
                decision = gateway.route({"project": project, "task_type": task_type}, self.policy)
                self.assertEqual(decision["tier"], expected["tier"],
                                 f"{project}/{task_type} routed to {decision['tier']}")
                self.assertEqual(decision["batch"], expected["batch"])
                self.assertEqual(decision["model"],
                                 self.policy["tiers"][expected["tier"]]["model"])
                self.assertIn("project_override", decision["route_reason"])

    def test_rule_routing_per_task_type(self):
        cases = {
            "architecture_decision": "top",
            "strategy": "top",
            "multi_step_plan": "opus",
            "deep_research": "opus",
            "doc_operation": "sonnet",
            "summarize": "sonnet",
            "chat": "haiku",
            "triage": "haiku",
        }
        for task_type, expected_tier in cases.items():
            decision = gateway.route({"task_type": task_type}, self.policy)
            self.assertEqual(decision["tier"], expected_tier,
                             f"{task_type} routed to {decision['tier']}")

    def test_risk_flag_forces_top_tier(self):
        decision = gateway.route(
            {"task_type": "chat", "risk_flags": ["high_impact_decision"]}, self.policy)
        self.assertEqual(decision["tier"], "top")
        self.assertIn("risk_flags", decision["route_reason"])

    @mock.patch("sys.stderr", new=io.StringIO())  # "typo" is logged every time
    def test_every_known_flag_beats_every_project_rule(self):
        seed = json.loads((Path(gateway.HERE).parent / "memory" / "policy_seed.json").read_text(encoding="utf-8"))
        names = {"high_impact_decision", "security_critical_output",
                 *seed["policies"]["force_top_tier_review_when"]}
        self.assertEqual(len(names), 5)
        for project, overrides in self.policy["project_overrides"].items():
            for task_type, value in overrides.items():
                for flag in names:
                    with self.subTest(project=project, task_type=task_type, flag=flag):
                        decision = gateway.route({"project": project, "task_type": task_type,
                                                  "risk_flags": ["typo", flag]}, self.policy)
                        self.assertEqual(decision["tier"], "top")
                        self.assertIn("rule:risk_flags", decision["route_reason"])
                        rule = gateway._resolve_override(value)  # only the tier is overruled
                        self.assertEqual(decision["batch"], rule["batch"])
                        self.assertEqual(decision["workflow"], rule["workflow"])

    def test_the_flag_rule_says_where_flagged_work_goes(self):
        policy = copy.deepcopy(self.policy)
        rule = next(r for r in policy["rules"] if r["match"].get("risk_flags"))
        rule["route"] = "opus"
        decision = gateway.route({"task_type": "chat", "risk_flags": ["high_impact_decision"]}, policy)
        self.assertEqual(decision["tier"], "opus")

    def test_an_override_that_names_no_tier_is_not_a_route(self):
        decision = gateway.route({"project": "companionbot", "task_type": "top_tier_access"}, self.policy)
        self.assertEqual((decision["tier"], decision["route_reason"]), ("sonnet", "rule:default"))

    def test_every_alias_leads_to_a_flag_a_rule_knows(self):
        known = {f for r in self.policy["rules"] for f in r["match"].get("risk_flags", [])}
        self.assertLessEqual(set(self.policy["risk_flag_aliases"].values()), known)

    def test_an_unknown_flag_is_reported_and_changes_nothing_else(self):
        request = {"project": "companionbot", "task_type": "persona_chat", "request_id": "r"}
        with mock.patch("sys.stderr", new=io.StringIO()) as log:
            flagged = gateway.route({**request, "risk_flags": ["security_critcal"]}, self.policy)
        self.assertEqual(flagged["alerts"], ["unknown_risk_flags:['security_critcal']"])
        self.assertIn("security_critcal", log.getvalue())
        plain = gateway.route(request, self.policy)
        self.assertEqual((flagged["tier"], flagged["route_reason"]),
                         (plain["tier"], plain["route_reason"]))
        self.assertEqual(plain["alerts"], [])

    def test_an_easy_misspelling_of_a_flag_still_counts(self):
        request = {"project": "companionbot", "task_type": "persona_chat"}
        for flag in ("High-Impact-Decision", " high_impact_decision\n", "DECISION_IS_HIGH_IMPACT",
                     "output-is-security-critical", "action-is_irreversible-and-external"):
            with self.subTest(flag=flag):
                decision = gateway.route({**request, "risk_flags": [flag]}, self.policy)
                self.assertEqual((decision["tier"], decision["alerts"]), ("top", []))
        with mock.patch("sys.stderr", new=io.StringIO()):
            decision = gateway.route({**request, "risk_flags": ["High-Impct "]}, self.policy)
        self.assertEqual(decision["alerts"], ["unknown_risk_flags:['High-Impct ']"])  # as it was sent

    def test_an_odd_risk_flags_value_does_not_crash_or_hide_a_known_flag(self):
        request = {"project": "companionbot", "task_type": "persona_chat"}
        flag = "output_is_security_critical"
        for odd, tier in ((None, "haiku"), (7, "haiku"), ([{"a": 1}, None], "haiku"),
                          (flag, "top"), ((flag,), "top"), ({flag}, "top"), (frozenset([flag]), "top"),
                          ({flag: 1}.keys(), "top"), ({flag: True}, "top"), ({flag: False}, "haiku"),
                          ({flag: None, "decision_is_high_impact": True}, "top")):
            with self.subTest(odd=odd), mock.patch("sys.stderr", new=io.StringIO()):
                self.assertEqual(
                    gateway.route({**request, "risk_flags": odd}, self.policy)["tier"], tier)

    def test_a_project_name_in_another_case_keeps_its_rules(self):
        for project in ("CompanionBot", " companionbot\n", "COMPANIONBOT"):
            with self.subTest(project=project):
                decision = gateway.route({"project": project, "task_type": "strategy"}, self.policy)
                self.assertEqual(decision["features"]["project"], "companionbot")
                self.assertEqual((decision["tier"], decision["alerts"]),
                                 ("opus", ["escalation_only:top_tier_not_allowed,used_opus"]))
        seed = json.loads((Path(gateway.HERE).parent / "memory" / "policy_seed.json").read_text(encoding="utf-8"))
        for name in (*self.policy["project_overrides"],
                     *seed["policies"]["budgets"]["per_project_daily_token_ceiling"]):
            self.assertEqual(name, name.strip().lower())  # or no request would find it

    def test_a_project_no_table_lists_is_reported(self):
        for project, alerts in (("companion_bot", ["unknown_project:'companion_bot'"]),
                                ("consulting", []), (None, ["no_project"]), ("", ["no_project"]), ("  ", ["no_project"])):
            with self.subTest(project=project), mock.patch("sys.stderr", new=io.StringIO()) as log:
                decision = gateway.route({"project": project, "task_type": "chat"}, self.policy)
                self.assertEqual((decision["tier"], decision["alerts"]), ("haiku", alerts))
                self.assertEqual(log.getvalue().count("no table lists the project"), project == "companion_bot")

    def test_a_project_with_only_a_ceiling_is_not_unknown(self):
        policy = {**self.policy, "project_overrides": {}}
        self.assertEqual(gateway.route({"project": "consulting", "task_type": "chat"}, policy)["alerts"], [])

    def test_unmatched_task_type_hits_default_rule(self):
        decision = gateway.route({"task_type": "something_novel"}, self.policy)
        self.assertEqual(decision["tier"], "sonnet")
        self.assertEqual(decision["route_reason"], "rule:default")

    def test_classifier_infers_task_type_when_missing(self):
        decision = gateway.route({"prompt": "Please summarize this document"}, self.policy)
        self.assertEqual(decision["features"]["task_type"], "summarize")
        short = gateway.route({"prompt": "hi there"}, self.policy)
        self.assertEqual(short["features"]["task_type"], "chat")
        self.assertEqual(short["tier"], "haiku")


class EscalationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = gateway.load_policy()

    def test_triggers_use_canonical_names(self):
        fired = gateway.check_escalation(
            {"confidence": 0.4, "iterations": 3, "conflicting_runs": 2,
             "constraint_conflict": True}, self.policy)
        self.assertEqual(fired, ["self_reported_confidence",
                                 "iterations_without_convergence",
                                 "conflicting_outputs_across_runs",
                                 "constraint_conflict_detected"])

    def test_no_triggers_when_signals_healthy(self):
        fired = gateway.check_escalation(
            {"confidence": 0.9, "iterations": 1, "conflicting_runs": 0}, self.policy)
        self.assertEqual(fired, [])


class PayloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = gateway.load_policy()

    def _payload_for(self, task_type):
        return gateway.build_payload(
            gateway.route({"task_type": task_type}, self.policy),
            {"prompt": "x", "system": "s"})

    def test_top_tier_gets_fallbacks_and_no_thinking_param(self):
        payload = self._payload_for("architecture_decision")
        self.assertEqual(payload["fallbacks"], [{"model": "claude-opus-4-8"}])
        self.assertNotIn("thinking", payload)  # Fable 5: always on, param rejected

    def test_opus_gets_adaptive_thinking_and_effort(self):
        payload = self._payload_for("multi_step_plan")
        self.assertEqual(payload["thinking"], {"type": "adaptive"})
        self.assertEqual(payload["output_config"], {"effort": "high"})

    def test_haiku_gets_no_thinking_or_effort(self):
        payload = self._payload_for("chat")
        self.assertNotIn("thinking", payload)
        self.assertNotIn("output_config", payload)

    def test_system_prefix_carries_cache_control(self):
        payload = self._payload_for("chat")
        self.assertEqual(payload["system"][0]["cache_control"], {"type": "ephemeral"})


class RetryAfterTests(unittest.TestCase):
    def test_delta_seconds(self):
        self.assertEqual(gateway._retry_after("5", 0), 5.0)

    def test_http_date_does_not_raise(self):
        # An HTTP-date must not blow up float(); it clamps to <= 60s.
        wait = gateway._retry_after("Wed, 21 Oct 2035 07:28:00 GMT", 0)
        self.assertLessEqual(wait, 60.0)
        self.assertGreaterEqual(wait, 0.0)

    def test_garbage_falls_back_to_backoff(self):
        self.assertEqual(gateway._retry_after("not-a-date", 1), 4)  # 2**(1+1)

    def test_missing_header_uses_backoff(self):
        self.assertEqual(gateway._retry_after(None, 2), 8)  # 2**(2+1)


class TelemetryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = gateway.load_policy()

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False)
        self.tmp.close()
        os.unlink(self.tmp.name)
        self._orig = gateway.TELEMETRY_PATH
        gateway.TELEMETRY_PATH = Path(self.tmp.name)

    def tearDown(self):
        gateway.TELEMETRY_PATH = self._orig
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def test_every_completion_writes_a_schema_shaped_record(self):
        gateway.complete({"project": "eli_guardian",
                          "task_type": "finding_triage_dedup",
                          "dry_run": True}, self.policy)
        lines = Path(self.tmp.name).read_text(encoding="utf-8").strip().split("\n")
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        for field in ("ts", "record", "request_id", "project", "tier", "model",
                      "route_reason", "escalated", "escalation_trigger", "tokens",
                      "cache_hit", "batch", "latency_ms", "cost_usd", "confidence",
                      "guardrail_flags", "outcome"):
            self.assertIn(field, rec, f"telemetry record missing {field}")
        self.assertEqual(rec["record"], "model_call")
        self.assertEqual(rec["tier"], "haiku")
        self.assertEqual(rec["outcome"], "ok")
        self.assertEqual(rec["tokens"], {"in": 0, "out": 0, "cached": 0, "cache_written": 0})

    def test_a_flag_in_an_escalation_only_project_is_logged_as_an_escalation(self):
        for flags in (["output_is_security_critical"], []):
            gateway.complete({"project": "companionbot", "task_type": "persona_chat",
                              "risk_flags": flags, "dry_run": True}, self.policy)
        flagged, plain = map(json.loads, Path(self.tmp.name).read_text(encoding="utf-8").splitlines())
        self.assertEqual((flagged["tier"], flagged["escalated"], flagged["escalation_trigger"]),
                         ("top", True, "policy"))
        self.assertEqual((plain["tier"], plain["escalated"], plain["escalation_trigger"]),
                         ("haiku", False, None))

    def test_route_only_writes_no_telemetry(self):
        # Exploration traffic must not pollute top_tier_share / budget metrics.
        gateway.route({"task_type": "architecture_decision"}, self.policy)
        self.assertFalse(Path(self.tmp.name).exists())
        self.assertIsNone(gateway.top_tier_share())

    def test_top_tier_share_and_budget_alert(self):
        for tier in ["top"] * 9 + ["haiku"]:
            gateway.write_telemetry({"record": "model_call", "tier": tier})
        share = gateway.top_tier_share()
        self.assertAlmostEqual(share, 0.9)
        decision = gateway.route({"task_type": "architecture_decision"}, self.policy)
        self.assertTrue(any(a.startswith("budget_guard:top_tier_share") for a in decision["alerts"]),
                        f"expected budget alert, got {decision['alerts']}")

    def test_gate_record_shape(self):
        rec = gateway.gate_record("req_x", "admin", "rbac_denial",
                                  "deploy_hook:trigger", "denied", "irreversible")
        for field in ("ts", "record", "request_id", "principal", "kind", "action",
                      "reversibility", "decision", "result"):
            self.assertIn(field, rec)
        self.assertEqual(rec["record"], "gate")


if __name__ == "__main__":
    unittest.main(verbosity=2)
