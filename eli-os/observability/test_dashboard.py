#!/usr/bin/env python3
"""Phase 6 acceptance tests (eli-os/plans/roadmap.md):
- the dashboard computes the watched signals and renders self-contained HTML
- the review produces at least one concrete routing/prompt suggestion from
  real telemetry
Offline: synthetic telemetry records; no network.
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
            log.write_text('[]\n7\nnull\n"x"\n{"record":"model_call","project":[]}\n{"broken\n' + json.dumps(model_call("opus", "claude-opus-4-8")),
                           encoding="utf-8")
            self.assertEqual(dashboard.compute_signals(dashboard.load_records(log))["total_calls"], 1)

    def test_one_odd_line_stops_neither_the_page_nor_the_review(self):
        good = {"record": "model_call", "project": "consulting", "ts": "2027-01-01T00:00:00+00:00", "tokens": {"in": 1}}
        odd = [json.dumps({**good, **change}) for change in (
            {"tier": []}, {"tier": {}}, {"ts": 5}, {"project": []}, {"outcome": [1]}, {"route_reason": {}},
            {"model": [], "escalated": True}, {"escalation_trigger": [], "escalated": True},
            {"tokens": {"in": 0.5, "out": 10 ** 309}}, {"tokens": {"in": 10 ** 4000}}, {"tokens": {"in": -1}},
            {"tokens": "abc"}, {"tokens": {"in": "9"}}, {"tokens": {"in": float("nan")}}, {"tokens": [1]},
            {"tokens": {"in": True}}, {"tokens": {"cached": -1}}, {"tokens": {"cache_written": "1"}},
            {"record": "gate", "principal": {}}, {"tokens": []}, {"tokens": ""}, {"other_attempts": {}}, {"dry_run": "false"}, {"cache_hit": 1},
            {"escalated": "no"}, {"cost_unknown": []}, {"other_attempts": {"a": 1}}, {"other_attempts": [3]}, {"other_attempts": [{"model": [], "out": 1}]},
            {"unknown_tokens": "many"}, {"record": "gate", "decision": []}, {"record": "gate", "kind": {}},
            {"record": "gate", "kind": "rbac_denial", "principal": []})]
        for line in (*odd, "[" * 200_000, "[" * 200_000 + "]" * 200_000):
            with self.subTest(line=line[:150]), tempfile.TemporaryDirectory() as tmp:
                log, said = Path(tmp) / "t.jsonl", io.StringIO()
                log.write_text(json.dumps(good) + "\n" + line + "\n", encoding="utf-8")
                with contextlib.redirect_stderr(said):
                    records = dashboard.load_records(log)
                    dashboard.render_html(dashboard.compute_signals(records))
                    review.generate_suggestions(records)
                self.assertEqual(records, [good])
                self.assertIn("1 line(s)", said.getvalue())

    def test_a_note_that_cannot_be_written_stops_nothing(self):
        broken = mock.Mock()
        broken.write.side_effect = OSError(28, "No space left on device")
        with tempfile.TemporaryDirectory() as tmp, mock.patch("sys.stderr", broken):
            log = Path(tmp) / "t.jsonl"
            log.write_text("[]\n" + json.dumps(model_call("haiku", "claude-haiku-4-5")) + "\n", encoding="utf-8")
            self.assertEqual(len(dashboard.load_records(log)), 1)
            broken.write.assert_called()
            with mock.patch("sys.stderr", None):  # a program without a console
                self.assertEqual(len(dashboard.load_records(log)), 1)

    def test_a_service_known_by_a_number_is_still_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "t.jsonl"
            log.write_text((json.dumps(gate("rbac_denial", principal=1001)) + "\n") * 3
                           + json.dumps(model_call("haiku", "claude-haiku-4-5", tokens={"in": 2e8, "out": 1.0})) + "\n", encoding="utf-8")
            self.assertEqual(len(dashboard.load_records(log)), 4)
            self.assertIn("permission", [s["type"] for s in review.generate_suggestions(dashboard.load_records(log))])

    def test_a_broken_byte_or_a_byte_order_mark_loses_no_record(self):  # the gateway counts both too
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "telemetry.jsonl"
            line = json.dumps(model_call("opus", "claude-opus-4-8", "?")).encode()
            log.write_bytes(b"\xef\xbb\xbf" + line + b"\n" + line.replace(b"?", b"\xff") + b"\n")
            self.assertEqual(dashboard.compute_signals(dashboard.load_records(log))["by_project"], {"?": 1, "\ufffd": 1})

    def test_counts_that_are_missing_do_not_stop_the_page_or_the_review(self):
        nulls = dict.fromkeys(("in", "out", "cached", "cache_written"))
        recs = [dict(model_call("opus", "claude-opus-4-8", "consulting"), tokens=tokens, other_attempts=others)
                for tokens, others in ((None, None), (nulls, []), ({}, [nulls]))]
        self.assertIn("$0.0000</strong>.", dashboard.render_html(dashboard.compute_signals(recs)))
        review.generate_suggestions(recs)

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


class PriceTests(unittest.TestCase):
    """What a call cost, and whether the total is whole."""

    def cost(self, **more):
        rec = {**model_call("top", "claude-fable-5", tokens={"in": 1_000_000, "out": 0, "cached": 0}), **more}
        return dashboard.estimate_cost(rec)

    def test_a_call_is_charged_at_the_rate_of_the_model_that_answered(self):
        self.assertEqual(self.cost(model_answered="claude-opus-4-8"), 5)
        self.assertEqual(self.cost(model_answered="claude-opus-4-8-20260115"), 5)  # a dated id is the same model
        for unknown in ({}, {"model_answered": None}):  # older records, failed calls
            self.assertEqual(self.cost(**unknown), 10)

    def test_a_model_without_a_price_makes_the_total_partial_and_is_named(self):
        recs = [model_call("opus", "claude-opus-4-8"), dict(model_call("opus", "claude-opus-4-8"), model_answered="new<1>"),
                model_call("haiku", None), model_call("haiku", ["odd"])]
        signals = dashboard.compute_signals(recs)
        self.assertEqual(signals["unpriced_models"], {"new<1>": 1, "(no model named)": 1, "['odd']": 1})
        page = dashboard.render_html(signals)
        self.assertIn("$0.0175</strong> (partial: no price is listed for (no model named), [&#x27;odd&#x27;], new&lt;1&gt;)", page)
        for place in ("estimated spend (partial)", "cost by project (partial)", "cost by day (partial)"):
            self.assertIn(place, page)
        self.assertNotIn("partial", dashboard.render_html(dashboard.compute_signals(recs[:1])))


    def test_the_rates_are_those_on_anthropics_pricing_page(self):  # as of January 1, 2027
        self.assertEqual(dashboard.MODEL_RATES, {
            "claude-haiku-4-5": (1, 5), "claude-sonnet-5": (2, 10), "claude-opus-4-8": (5, 25), "claude-fable-5": (10, 50)})

    def test_an_attempt_that_declined_is_priced_if_it_was_surely_charged(self):
        answered = dict(model_call("top", "claude-fable-5", tokens={"in": 1_000_000, "out": 0}), model_answered="claude-opus-4-8")
        for attempt, cost, note in (
                ({"model": "claude-fable-5", "in": 1_000_000, "out": 100_000}, 20, ""),
                ({"model": "claude-fable-5", "in": 1_000_000, "out": 0}, 5,
                 " (partial: 1 declined attempt(s) may have been charged too)"),
                ({"model": "new", "in": 1_000_000, "out": 100_000}, 5, " (partial: no price is listed for new)")):
            with self.subTest(attempt=attempt):
                signals = dashboard.compute_signals([dict(answered, other_attempts=[attempt])])
                self.assertEqual((signals["est_cost_total_usd"], dashboard.cost_note(signals)), (cost, note))
        both = dashboard.compute_signals([dict(answered, model_answered="x", other_attempts=[{"model": "x", "in": 1, "out": 0}])])
        self.assertEqual(dashboard.cost_note(both), " (partial: no price is listed for x; 1 declined attempt(s) may have been charged too)")

    def test_a_failed_call_without_tokens_cost_nothing_and_leaves_the_total_whole(self):
        failed = dict(model_call("opus", "new", outcome="failed"), tokens={"in": 0, "out": 0, "cached": 0})
        self.assertEqual(dashboard.cost_note(dashboard.compute_signals([failed, dict(failed, tokens=None)])), "")
        for paid in (dict(failed, outcome="ok"), dict(failed, tokens={"in": 1})):
            self.assertIn("no price is listed for new", dashboard.cost_note(dashboard.compute_signals([paid])))

    def test_a_call_that_may_have_been_charged_makes_the_total_partial(self):
        for outcome in ("failed", "ok"):
            lost = dict(model_call("opus", "claude-opus-4-8", outcome=outcome, tokens={"in": 0, "out": 0}), cost_unknown=True)
            signals = dashboard.compute_signals([lost, lost, dict(lost, cost_unknown=False), dict(lost, dry_run=True)])
            self.assertIn("$0.0000</strong> (partial: 2 call(s) may have been charged, cost unknown).", dashboard.render_html(signals))


class DemoTests(unittest.TestCase):
    def test_the_demo_says_its_calls_are_practice_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "out.html"
            env = {k: v for k, v in os.environ.items() if k != "PYTHONUTF8"}
            env.update(LC_ALL="C", PYTHONCOERCECLOCALE="0", TMPDIR=tmp, TEMP=tmp)
            run = subprocess.run([sys.executable, "-X", "utf8=0", str(Path(dashboard.__file__).parents[1] / "demo.py"),
                                  "--html", str(page)], env=env, capture_output=True, encoding="utf-8", timeout=60)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("=== Eli OS end-to-end (practice runs, shown as if real) ===", run.stdout)
            self.assertIn("4 model call(s), practice runs, shown as if real. Estimated", page.read_text(encoding="utf-8"))


class PracticeRunTests(unittest.TestCase):
    def test_practice_runs_change_no_figure_and_are_only_counted_as_left_out(self):
        real = [model_call("haiku", "claude-haiku-4-5", cache_hit=True), gate("confirmation_pause", "paused")]
        practice = [dict(r, dry_run=True) for r in (
            *[model_call("top", "no-price", "practice", escalated=True, trigger="policy", outcome="failed")] * 9,
            gate("content_filter"))]
        signals = dashboard.compute_signals(real + practice)
        self.assertEqual(signals, {**dashboard.compute_signals(real), "practice_runs": 9})
        self.assertIn("1 model call(s), 9 practice run(s) left out", dashboard.render_html(signals))

    def test_practice_runs_alone_give_no_shares_and_no_alerts(self):
        signals = dashboard.compute_signals([dict(model_call("top", "claude-fable-5"), dry_run=True)])
        self.assertEqual((signals["top_tier_share"], signals["cache_hit_rate"]), (None, None))
        self.assertFalse(signals["top_tier_alert"] or signals["cache_alert"])

    def test_the_review_leaves_them_out(self):
        recs = [dict(model_call("top", "claude-fable-5", "site_devtools", escalated=True, trigger="x",
                                tokens={"in": 300_000, "out": 0, "cached": 0}), dry_run=True)] * 5
        recs += [dict(gate("rbac_denial"), dry_run=True)] * 3
        self.assertEqual(review.generate_suggestions(recs), [])
        recs += [model_call("top", "claude-fable-5", cache_hit=True)]
        [only] = review.generate_suggestions(recs)
        self.assertEqual(only["evidence"], {"route_reason": "rule:top", "count": 1})

    def test_an_older_record_has_no_mark_and_counts(self):
        recs = [model_call("haiku", "claude-haiku-4-5"), dict(model_call("haiku", "claude-haiku-4-5"), dry_run=False)]
        self.assertEqual(dashboard.compute_signals(recs)["total_calls"], 2)


class EncodingTests(unittest.TestCase):
    def test_the_page_is_the_same_whatever_the_machines_own_encoding(self):
        with tempfile.TemporaryDirectory() as tmp:
            log, page = Path(tmp) / "telemetry.jsonl", Path(tmp) / "out.html"
            lines = [json.dumps(model_call("opus", "mod\u00e8le", "caf\u00e9"), ensure_ascii=False),
                     json.dumps(model_call("opus", "claude-opus-4-8", "\ud800")), "\u00ff"]
            log.write_bytes("\n".join(lines).encode() + b"\xff\n")
            env = {k: v for k, v in os.environ.items() if k != "PYTHONUTF8"}
            env.update(LC_ALL="C", PYTHONIOENCODING="ascii", PYTHONCOERCECLOCALE="0")
            run = subprocess.run([sys.executable, "-X", "utf8=0", dashboard.__file__, str(log), str(page)],
                                 env=env, capture_output=True, encoding="utf-8", timeout=60)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("(2 calls, top-tier 0.0%, est $0.0175 (partial: no price is listed for mod\\xe8le))", run.stdout)
            text = page.read_bytes().decode("utf-8")
            for part in ("<h1>Eli OS \u2014 Telemetry", "<td>caf\u00e9</td>", "for mod\u00e8le)", "<td>&#55296;</td>"):
                self.assertIn(part, text)


class HtmlTests(unittest.TestCase):
    def test_a_rate_under_its_floor_is_below_target_and_no_calls_are_no_data(self):
        def labels(*records):
            page = dashboard.render_html(dashboard.compute_signals(records))
            return [re.sub("<.*?>", "", re.search(f"{what} (.*?)</div>", page)[1]) for what in ("top-tier share", "cache-hit rate")]
        self.assertEqual(labels(model_call("top", "claude-fable-5")), ["over target", "below target"])
        self.assertEqual(labels(model_call("haiku", "claude-haiku-4-5", cache_hit=True)), ["within target"] * 2)
        self.assertEqual(labels(dict(model_call("top", "claude-fable-5"), dry_run=True)), ["no data"] * 2)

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
