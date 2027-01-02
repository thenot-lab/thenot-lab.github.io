#!/usr/bin/env python3
"""Eli OS feedback review — Phase 6 (roadmap: eli-os/plans/roadmap.md).

The periodic review from telemetry_spec.md § Feedback loop: read the telemetry
signals and emit concrete, reviewable routing / prompt / budget / permission
change suggestions. It proposes; a human applies them as a versioned PR against
eli-os/ — nothing here auto-edits policy. Stdlib only.
"""

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "gateway"))
sys.path.insert(0, str(HERE.parent / "memory"))
import gateway  # noqa: E402  (call_tokens, so the review counts as the gateway does)
import memory  # noqa: E402

import dashboard  # noqa: E402


def generate_suggestions(records, policy_store=None):
    """Return a list of concrete change suggestions grounded in telemetry."""
    policy = policy_store or memory.PolicyStore()
    signals = dashboard.compute_signals(records)
    calls = [r for r in records if r.get("record") == "model_call"]
    gates = [r for r in records if r.get("record") == "gate"]
    suggestions = []
    target = policy.top_tier_share_target() or 0.10

    # 1. Top-tier share over target -> routing review, naming the driver. Calls with the
    #    trigger "policy" count in the share but never as the driver: a risk flag forced
    #    them up on purpose, and advice to loosen that rule would undo it. Older records
    #    have no trigger for it, only the rule's name.
    if signals["top_tier_share"] is not None and signals["top_tier_share"] > dashboard.TOP_TIER_ALERT:
        top_calls = [r for r in calls if r.get("tier") == "top"]
        top_reasons = Counter(r.get("route_reason") for r in top_calls
                              if r.get("escalation_trigger") != "policy"
                              and not str(r.get("route_reason")).startswith("rule:risk_flags"))
        if top_reasons:
            driver, n = top_reasons.most_common(1)[0]
            change = (f"review the rule/override behind '{driver}' in "
                      f"routing/model_tree.json — it drove {n} top-tier call(s); "
                      f"consider routing that task type to opus with escalation.")
            evidence = {"route_reason": driver, "count": n}
        else:
            change = (f"no rule to loosen: the share comes from flagged work. All "
                      f"{len(top_calls)} top-tier call(s) carried a risk flag, which sends "
                      f"them there on purpose.")
            evidence = {"trigger": "policy", "count": len(top_calls)}
        suggestions.append({
            "type": "routing", "severity": "high",
            "finding": f"top-tier share {signals['top_tier_share']*100:.1f}% "
                       f"exceeds the {dashboard.TOP_TIER_ALERT*100:.0f}% alert "
                       f"(target {target*100:.0f}%)",
            "suggested_change": change,
            "evidence": evidence,
        })

    # 2. Cache-hit rate below floor -> prompt-stability review.
    if signals["cache_hit_rate"] is not None and signals["cache_hit_rate"] < dashboard.CACHE_HIT_FLOOR:
        suggestions.append({
            "type": "prompt", "severity": "medium",
            "finding": f"cache-hit rate {signals['cache_hit_rate']*100:.1f}% "
                       f"is below the {dashboard.CACHE_HIT_FLOOR*100:.0f}% floor",
            "suggested_change": "audit prompt assembly for a silent invalidator "
                                "(volatile content in the stable prefix); verify prefixes "
                                "are byte-stable per cache_key_schema.md.",
            "evidence": {"cache_hit_rate": round(signals["cache_hit_rate"], 3)},
        })

    # 3. A dominant escalation trigger -> targeted routing/prompt fix.
    #    "policy" is left out: a risk flag forced those, so no default tier is at fault.
    stalls = {t: n for t, n in signals["escalation_mix"].items() if t != "policy"}
    if stalls:
        trig, n = Counter(stalls).most_common(1)[0]
        suggestions.append({
            "type": "routing", "severity": "medium",
            "finding": f"escalations dominated by '{trig}' ({n} occurrence(s))",
            "suggested_change": f"if '{trig}' recurs on the same task type, lower that "
                                f"type's default tier or tighten its prompt so Opus "
                                f"converges without escalating.",
            "evidence": {"trigger": trig, "count": n},
        })

    # 4. Project at its daily budget -> suggestion to spread the work, naming its worst
    #    day. Tally tokens per project and UTC day in one pass.
    tokens_by_project = defaultdict(Counter)
    for r in calls:
        tokens_by_project[gateway.project_key(r.get("project"))][(r.get("ts") or "")[:10]] += gateway.call_tokens(r)
    for project, by_day in tokens_by_project.items():
        ceiling = policy.daily_ceiling(project)
        day, most = by_day.most_common(1)[0]
        if ceiling is not None and most >= ceiling:
            days = sum(n >= ceiling for n in by_day.values())
            suggestions.append({
                "type": "budget", "severity": "high",
                "finding": f"project '{project}' reached its {ceiling} daily token ceiling "
                           f"on {days} day(s); the most was {most} on {day}",
                "suggested_change": f"defer or spread out '{project}' bulk/non-interactive "
                                    f"work, or raise the ceiling on purpose: the gateway "
                                    f"refuses the project's calls for the rest of such a day.",
                "evidence": {"project": project, "day": day, "tokens": most,
                             "ceiling": ceiling, "days": days},
            })

    # 5. Repeated RBAC denials for a principal -> permission review.
    denials = Counter(r.get("principal") for r in gates
                      if r.get("kind") == "rbac_denial")
    for principal, n in denials.items():
        if n >= 3:
            suggestions.append({
                "type": "permission", "severity": "low",
                "finding": f"principal '{principal}' hit {n} RBAC denials",
                "suggested_change": f"review whether '{principal}' needs a broader "
                                    f"permission in the policy store, or whether the "
                                    f"denials indicate misrouted work.",
                "evidence": {"principal": principal, "denials": n},
            })

    return suggestions


def main(argv):
    if len(argv) < 2:
        print("usage: review.py <telemetry.jsonl>")
        return 1
    records = dashboard.load_records(argv[1])
    suggestions = generate_suggestions(records)
    print(json.dumps({"suggestion_count": len(suggestions),
                      "suggestions": suggestions}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
