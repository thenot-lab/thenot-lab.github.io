#!/usr/bin/env python3
"""Eli OS observability dashboard — Phase 6 (roadmap: eli-os/plans/roadmap.md).

Reads the telemetry JSONL (Phase 1 model_call records + Phase 5 gate records),
computes the signals telemetry_spec.md says to watch, and renders a
self-contained HTML report. Estimated cost is computed here from a rate table —
this is the "cost pricing lands with the utilization work" that lets the
telemetry cost_usd field move from null to a number. Stdlib only.
"""

import contextlib
import html
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

# $ per 1M tokens (input, output).
MODEL_RATES = {
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-fable-5": (10.00, 50.00),
}
# Times the input rate: input read from the cache, and input written to it. The write rate
# is the one for the 5-minute cache, which is what the gateway asks for.
CACHE_READ_RATE, CACHE_WRITE_RATE = 0.1, 1.25
TOP_TIER_ALERT = 0.15
CACHE_HIT_FLOOR = 0.70


TEXT_FIELDS = ("ts", "record", "project", "tier", "model", "model_answered", "route_reason",
               "escalation_trigger", "outcome", "kind", "decision")
YES_NO_FIELDS = ("dry_run", "cache_hit", "escalated", "cost_unknown")
TOKEN_FIELDS = ("in", "out", "cached", "cache_written")


def _count_or_none(value):  # the gateway's _is_count(), so both leave out the same counts
    return value is None or (type(value) in (int, float) and 0 <= value <= 10 ** 12)


def is_record(record):
    """Whether every field this page and the review read is of the kind telemetry_spec.md gives it.
    One that isn't would stop the whole page, so the line is left out and counted."""
    if not isinstance(record, dict) or not all(
            isinstance(record.get(field), (str, type(None))) for field in TEXT_FIELDS) or isinstance(
            record.get("principal"), (list, dict)) or not all(
            isinstance(record.get(field), (bool, type(None))) for field in YES_NO_FIELDS):
        return False
    tokens = {} if record.get("tokens") is None else record["tokens"]
    others = [] if record.get("other_attempts") is None else record["other_attempts"]
    return (isinstance(others, list) and _count_or_none(record.get("unknown_tokens"))
            and all(isinstance(attempt, dict) and isinstance(attempt.get("model"), (str, type(None)))
                    and all(_count_or_none(attempt.get(field)) for field in TOKEN_FIELDS)
                    for attempt in (tokens, *others)))


def load_records(path):
    records, unusable = [], 0
    for line in Path(path).read_bytes().split(b"\n"):
        try:  # as the gateway reads it: a broken byte spoils its own character, not the record
            record = json.loads(line.decode("utf-8-sig", "replace"))
        except (ValueError, RecursionError):  # RecursionError: nested too deep to read
            record = None
        if is_record(record):
            records.append(record)
        elif line.strip():
            unusable += 1
    if unusable and sys.stderr:
        with contextlib.suppress(OSError):  # the page matters more than this note
            print(f"{unusable} line(s) of the log can't be read as records and aren't counted", file=sys.stderr)
    return records


def real_calls(records):
    """The model calls, practice runs (dry_run) left out. Older records don't say, so they count."""
    return [r for r in records if r.get("record") == "model_call" and not r.get("dry_run")]


def charged(rec):
    """(model, tokens) of every attempt with a price, each at the rate of the model that ran it.
    Older records and failed calls name only the model asked for. An id with a date at its end is
    the same model."""
    attempts = [(rec.get("model_answered") or rec.get("model"), rec.get("tokens") or {})]
    if rec.get("outcome") == "failed" and not any(attempts[0][1].values()):
        attempts = []  # nothing to price, whatever the model
    attempts += [(a.get("model"), a) for a in rec.get("other_attempts") or () if a.get("out")]
    return [(re.sub(r"-\d{8}$", "", str(model or "(no model named)")), tokens) for model, tokens in attempts]


def maybe_charged(rec):
    """How many attempts declined before they wrote anything. Whether that costs depends on the
    reason, by a list Anthropic can change, so they have no price here."""
    return sum(bool(not a.get("out") and (a.get("in") or a.get("cached") or a.get("cache_written")))
               for a in rec.get("other_attempts") or ())


def estimate_cost(rec):
    cost = 0.0
    for model, tokens in charged(rec):
        in_rate, out_rate = MODEL_RATES.get(model, (0, 0))
        # "in" already leaves out the input that was read from or written to the cache.
        units_in = ((tokens.get("in") or 0) + (tokens.get("cached") or 0) * CACHE_READ_RATE
                    + (tokens.get("cache_written") or 0) * CACHE_WRITE_RATE)
        cost += (units_in * in_rate + (tokens.get("out") or 0) * out_rate) / 1_000_000
    return cost


def compute_signals(records):
    calls = real_calls(records)
    gates = [r for r in records if r.get("record") == "gate" and not r.get("dry_run")]
    total = len(calls)
    top = sum(r.get("tier") == "top" for r in calls)
    cache_hits = sum(bool(r.get("cache_hit")) for r in calls)
    escalated = sum(bool(r.get("escalated")) for r in calls)

    cost_by_day = defaultdict(float)
    cost_by_project = defaultdict(float)
    for r in calls:
        c = estimate_cost(r)
        cost_by_day[(r.get("ts") or "")[:10]] += c
        cost_by_project[r.get("project")] += c

    return {
        "total_calls": total,
        "practice_runs": sum(r.get("record") == "model_call" for r in records) - total,
        "top_tier_share": (top / total) if total else None,
        "top_tier_alert": bool(total and top / total > TOP_TIER_ALERT),
        "cache_hit_rate": (cache_hits / total) if total else None,
        "cache_alert": bool(total and cache_hits / total < CACHE_HIT_FLOOR),
        "escalation_rate": (escalated / total) if total else None,
        "escalation_mix": dict(Counter(
            r.get("escalation_trigger") for r in calls if r.get("escalated"))),
        "tier_mix": dict(Counter(r.get("tier") for r in calls)),
        "outcome_mix": dict(Counter(r.get("outcome") for r in calls)),
        "by_project": dict(Counter(r.get("project") for r in calls)),
        "est_cost_total_usd": round(sum(cost_by_day.values()), 4),
        "est_cost_by_day": {k: round(v, 4) for k, v in sorted(cost_by_day.items())},
        "est_cost_by_project": {k: round(v, 4) for k, v in cost_by_project.items()},
        # Models with no MODEL_RATES entry contribute $0 to the cost estimate;
        # cost_note() names them, so a blank rate reads as "unpriced", not "free".
        "unpriced_models": dict(Counter(
            model for r in calls for model, _ in charged(r) if model not in MODEL_RATES)),
        "maybe_charged": sum(map(maybe_charged, calls)),
        "cost_unknown": sum(bool(r.get("cost_unknown")) for r in calls),
        "route_reasons": dict(Counter(r.get("route_reason") for r in calls)),
        "gate_kinds": dict(Counter(r.get("kind") for r in gates)),
        "gate_decisions": dict(Counter(r.get("decision") for r in gates)),
    }


def pct(x):
    """Format a 0-1 ratio as a percentage (public: reused by the demo/CLI)."""
    return "n/a" if x is None else f"{x * 100:.1f}%"


def cost_note(signals):
    """What to say beside a cost: nothing, or that it is partial and why."""
    unpriced, declined, unknown = (signals[k] for k in ("unpriced_models", "maybe_charged", "cost_unknown"))
    why = ([f"no price is listed for {', '.join(sorted(unpriced))}"] if unpriced else []) + (
        [f"{declined} declined attempt(s) may have been charged too"] if declined else []) + (
        [f"{unknown} call(s) may have been charged, cost unknown"] if unknown else [])
    return f" (partial: {'; '.join(why)})" if why else ""


def render_html(signals, runs=None):
    """The page. `runs` is for the demo: what it says of its calls in place of the practice runs left out."""
    runs = html.escape(runs or f"{signals['practice_runs']} practice run(s) left out")
    note = html.escape(cost_note(signals))
    partial = " (partial)" if note else ""

    def rows(d):
        return "".join(
            f"<tr><td>{html.escape(str(k))}</td><td>{html.escape(str(v))}</td></tr>"
            for k, v in d.items()) or "<tr><td colspan=2>none</td></tr>"

    def badge(alert, missed):
        if not signals["total_calls"]:
            return "no data"
        return f'<span class="alert">{missed} target</span>' if alert else '<span class="ok">within target</span>'

    return f"""<!doctype html>
<meta charset="utf-8"><title>Eli OS — Telemetry Dashboard</title>
<style>
  body{{font:14px/1.5 -apple-system,Segoe UI,Inter,sans-serif;max-width:900px;
    margin:2rem auto;padding:0 1rem;color:#1a1a1f;background:#fafafa}}
  h1{{color:#7c3aed}} h2{{margin-top:2rem;border-bottom:1px solid #e5e5ea;padding-bottom:.3rem}}
  .kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:1rem}}
  .kpi{{background:#fff;border:1px solid #e5e5ea;border-radius:.6rem;padding:1rem}}
  .kpi .v{{font-size:1.6rem;font-weight:700}} .kpi .l{{color:#6b7280;font-size:.8rem}}
  table{{border-collapse:collapse;width:100%;background:#fff;border:1px solid #e5e5ea;border-radius:.4rem}}
  td{{padding:.4rem .7rem;border-bottom:1px solid #f0f0f3}}
  .ok{{color:#15803d}} .alert{{color:#b91c1c;font-weight:700}}
</style>
<h1>Eli OS — Telemetry Dashboard</h1>
<p>{signals['total_calls']} model call(s), {runs}. Estimated spend
   <strong>${signals['est_cost_total_usd']:.4f}</strong>{note}.</p>
<div class="kpis">
  <div class="kpi"><div class="v">{pct(signals['top_tier_share'])}</div>
    <div class="l">top-tier share {badge(signals['top_tier_alert'], 'over')}</div></div>
  <div class="kpi"><div class="v">{pct(signals['cache_hit_rate'])}</div>
    <div class="l">cache-hit rate {badge(signals['cache_alert'], 'below')}</div></div>
  <div class="kpi"><div class="v">{pct(signals['escalation_rate'])}</div>
    <div class="l">escalation rate</div></div>
  <div class="kpi"><div class="v">${signals['est_cost_total_usd']:.2f}</div>
    <div class="l">estimated spend{partial}</div></div>
</div>
<h2>Tier mix</h2><table>{rows(signals['tier_mix'])}</table>
<h2>Escalation triggers</h2><table>{rows(signals['escalation_mix'])}</table>
<h2>Outcomes</h2><table>{rows(signals['outcome_mix'])}</table>
<h2>Estimated cost by project{partial}</h2><table>{rows(signals['est_cost_by_project'])}</table>
<h2>Estimated cost by day{partial}</h2><table>{rows(signals['est_cost_by_day'])}</table>
<h2>Guardrail gate decisions</h2><table>{rows(signals['gate_decisions'])}</table>
<h2>Guardrail gate kinds</h2><table>{rows(signals['gate_kinds'])}</table>
"""


def main(argv):
    if len(argv) < 2:
        print("usage: dashboard.py <telemetry.jsonl> [out.html]")
        return 1
    signals = compute_signals(load_records(argv[1]))
    out = argv[2] if len(argv) > 2 else "eli_dashboard.html"
    # Half a surrogate pair in a project's name can't be written as UTF-8; as a character reference it can.
    Path(out).write_text(render_html(signals), encoding="utf-8", errors="xmlcharrefreplace")
    print(f"wrote {out}  ({signals['total_calls']} calls, "
          f"top-tier {pct(signals['top_tier_share'])}, "
          f"est ${signals['est_cost_total_usd']:.4f}{cost_note(signals)})")
    return 0


if __name__ == "__main__":
    if sys.stdout:
        sys.stdout.reconfigure(errors="backslashreplace")  # a console without the character shows its code
    sys.exit(main(sys.argv))
