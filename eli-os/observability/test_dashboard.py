#!/usr/bin/env python3
"""Phase 6 acceptance tests (eli-os/plans/roadmap.md):
- the dashboard computes the watched signals and renders self-contained HTML
- the review produces at least one concrete routing/prompt suggestion from
  real telemetry
Offline: synthetic telemetry records; no network.
"""

import json
import tempfile
import unittest
from pathlib import Path

import dashboard
import review


def model_call(tier, model, project="eli_guardian", cache_hit=False,
               escalated=False, trigger=None, tokens=None, outcome="ok", ts="2026-07-11T00:00:00"):
    return {"record": "model_call", "ts": ts, "tier": tier, "model": model,
            "project": project, "cache_hit": cache_hit, "escalated": escalated,
            "escalation_trigger": trigger, "outcome": outcome,
            "route_reason": f"rule:{tier}",
            "tokens": tokens or {"in": 1000, "out": 500, "cached": 0}}


def gate(kind, decision="denied", principal="service_guardian"):
    return {"record": "gate", "ts": "2026-07-11T00:00:00", "principal": principal,
            "kind": kind, "action": "x", "reversibility": "n/a",
            "decision": decision, "result": "n/a"}


class SignalTests(unittest.TestCase):
    def test_top_tier_share_and_alert(self):
        recs = [model_call("top", "claude-fable-5") for _ in range(9)]
        recs.append(model_call("haiku", "claude-haiku-4-5"))
        s = dashboard.compute_signals(recs)
        self.assertAlmostEqual(s["top_tier_share"], 0.9)
        self.assertTrue(s["top_tier_alert"])

    def test_cache_hit_rate_and_alert(self):
        recs = [model_call("opus", "claude-opus-4-8", cache_hit=(i < 3)) for i in range(10)]
        s = dashboard.compute_signals(recs)
        self.assertAlmostEqual(s["cache_hit_rate"], 0.3)
        self.assertTrue(s["cache_alert"])  # 30% < 70% floor

    def test_estimated_cost_uses_rate_table(self):
        # 1000 in + 500 out on opus (5/25 per 1M) = 0.005 + 0.0125 = 0.0175
        s = dashboard.compute_signals([model_call("opus", "claude-opus-4-8")])
        self.assertAlmostEqual(s["est_cost_total_usd"], 0.0175, places=4)

    def test_cached_tokens_priced_lower(self):
        full = dashboard.estimate_cost(model_call("opus", "claude-opus-4-8",
                                                  tokens={"in": 1000, "out": 0, "cached": 0}))
        cached = dashboard.estimate_cost(model_call("opus", "claude-opus-4-8",
                                                    tokens={"in": 0, "out": 0, "cached": 1000}))
        self.assertLess(cached, full)  # cache read ~0.1x

    def test_each_kind_of_input_is_priced_once(self):
        # opus: $5 per 1M in, a tenth of that read from the cache, 1.25 times that written to it
        for tokens, cost in (({"in": 1000, "out": 0, "cached": 1000}, 0.0055),
                             ({"in": 0, "out": 0, "cached": 0, "cache_written": 1000}, 0.00625),
                             ({"in": 100, "out": 200, "cached": 4000, "cache_written": 300}, 0.009375)):
            self.assertAlmostEqual(dashboard.estimate_cost(model_call("opus", "claude-opus-4-8", tokens=tokens)), cost)

    def test_a_line_that_is_no_record_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "telemetry.jsonl"
            log.write_text('[]\n7\nnull\n"x"\n{"record":"model_call","project":[]}\n{"broken\n' + json.dumps(model_call("opus", "claude-opus-4-8")))
            self.assertEqual(dashboard.compute_signals(dashboard.load_records(log))["total_calls"], 1)

    def test_escalation_mix_counts_triggers(self):
        recs = [model_call("top", "claude-fable-5", escalated=True,
                           trigger="conflicting_outputs_across_runs") for _ in range(2)]
        s = dashboard.compute_signals(recs)
        self.assertEqual(s["escalation_mix"]["conflicting_outputs_across_runs"], 2)

    def test_gate_decisions_counted(self):
        s = dashboard.compute_signals([gate("rbac_denial", "denied"),
                                       gate("confirmation_pause", "paused")])
        self.assertEqual(s["gate_decisions"]["denied"], 1)
        self.assertEqual(s["gate_decisions"]["paused"], 1)


class HtmlTests(unittest.TestCase):
    def test_html_is_self_contained(self):
        s = dashboard.compute_signals([model_call("opus", "claude-opus-4-8")])
        out = dashboard.render_html(s)
        self.assertIn("<!doctype html>", out)
        self.assertIn("<style>", out)          # inline CSS, no external asset
        self.assertNotIn("http://", out)
        self.assertNotIn("https://", out)      # no external fetches
        self.assertIn("Eli OS", out)

    def test_html_escapes_values(self):
        recs = [dict(model_call("opus", "claude-opus-4-8"), route_reason="<script>x</script>")]
        out = dashboard.render_html(dashboard.compute_signals(recs))
        self.assertNotIn("<script>x</script>", out)


class ReviewTests(unittest.TestCase):
    def test_high_top_tier_share_yields_routing_suggestion(self):
        recs = [model_call("top", "claude-fable-5") for _ in range(9)]
        recs.append(model_call("haiku", "claude-haiku-4-5"))
        sugg = review.generate_suggestions(recs)
        self.assertTrue(sugg)  # at least one concrete suggestion
        routing = [s for s in sugg if s["type"] == "routing"]
        self.assertTrue(routing)
        self.assertIn("model_tree.json", routing[0]["suggested_change"])
        self.assertIn("count", routing[0]["evidence"])

    def test_low_cache_hit_yields_prompt_suggestion(self):
        recs = [model_call("opus", "claude-opus-4-8", cache_hit=False) for _ in range(10)]
        sugg = review.generate_suggestions(recs)
        self.assertTrue(any(s["type"] == "prompt" for s in sugg))

    def test_repeated_rbac_denials_yield_permission_suggestion(self):
        recs = [model_call("haiku", "claude-haiku-4-5")]
        recs += [gate("rbac_denial", "denied", "service_guardian") for _ in range(3)]
        sugg = review.generate_suggestions(recs)
        perm = [s for s in sugg if s["type"] == "permission"]
        self.assertTrue(perm)
        self.assertEqual(perm[0]["evidence"]["denials"], 3)

    def test_work_forced_up_by_a_flag_is_not_blamed_on_a_default_tier(self):
        recs = [model_call("haiku", "claude-haiku-4-5", cache_hit=True) for _ in range(20)]
        recs += [model_call("top", "claude-fable-5", cache_hit=True, escalated=True, trigger="policy")
                 for _ in range(2)]
        self.assertEqual(review.generate_suggestions(recs), [])
        recs.append(model_call("top", "claude-fable-5", cache_hit=True, escalated=True,
                               trigger="self_reported_confidence"))
        self.assertEqual([s["evidence"]["trigger"] for s in review.generate_suggestions(recs)],
                         ["self_reported_confidence"])

    def test_a_high_share_is_never_blamed_on_the_flag_rule(self):
        recs = [model_call("haiku", "claude-haiku-4-5", cache_hit=True) for _ in range(2)]
        recs += [dict(model_call("top", "claude-fable-5", cache_hit=True, escalated=True, trigger="policy"),
                      route_reason="rule:risk_flags:x") for _ in range(5)]
        [only] = review.generate_suggestions(recs)
        self.assertIn("exceeds", only["finding"])  # the alert itself stays
        self.assertIn("comes from flagged work", only["suggested_change"])
        older = [{**r, "escalated": False, "escalation_trigger": None} for r in recs]
        [only] = review.generate_suggestions(older)  # as logged before the trigger existed
        self.assertIn("comes from flagged work", only["suggested_change"])
        self.assertNotIn("risk_flags", only["suggested_change"])
        self.assertEqual(only["evidence"], {"trigger": "policy", "count": 5})
        recs.append(model_call("top", "claude-fable-5", cache_hit=True))
        [only] = review.generate_suggestions(recs)
        self.assertEqual(only["evidence"], {"route_reason": "rule:top", "count": 1})

    def test_the_daily_ceiling_is_compared_with_one_day_at_a_time(self):
        def used(tokens, day, project="site_devtools"):
            return model_call("haiku", "claude-haiku-4-5", project, cache_hit=True, ts=f"2026-07-{day}T00:00:00",
                              tokens={"in": tokens, "out": 0, "cached": 0})
        recs = [used(100_000, day) for day in range(10, 20)]  # a million in ten days, never 250,000 in one
        self.assertEqual(review.generate_suggestions(recs), [])
        recs += [used(150_000, 12), used(200_000, 14, "Site_DevTools"), used(900_000, 14, "consulting")]
        [only] = review.generate_suggestions(recs)
        self.assertEqual(only["evidence"], {"project": "site_devtools", "day": "2026-07-14", "tokens": 300_000,
                                            "ceiling": 250_000, "days": 2})

    def test_a_day_that_ends_on_the_ceiling_exactly_has_reached_it(self):
        recs = [model_call("haiku", "claude-haiku-4-5", "site_devtools", cache_hit=True, ts=f"2026-07-{day}T00:00:00",
                           tokens={"in": 100_000, "out": 50_000, "cached": 60_000, "cache_written": 40_000})
                for day in (10, 11)]
        [only] = review.generate_suggestions(recs)
        self.assertEqual((only["evidence"]["tokens"], only["evidence"]["days"]), (250_000, 2))

    def test_healthy_telemetry_yields_no_alarms(self):
        # Mostly cheap tiers, all cache hits -> no routing/prompt suggestions.
        recs = [model_call("haiku", "claude-haiku-4-5", cache_hit=True) for _ in range(20)]
        sugg = review.generate_suggestions(recs)
        self.assertFalse([s for s in sugg if s["type"] in ("routing", "prompt")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
