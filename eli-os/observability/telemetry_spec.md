# telemetry_spec.md — Observability, Safety, Governance

What every request records, the guardrails that gate it, and the feedback loop
that keeps routing honest. Home-scale: structured JSONL + one dashboard.

## Log record schema

One record per model call (node), appended to a JSONL log.

```json
{
  "ts": "iso8601",
  "request_id": "string",
  "session_id": "string",
  "task_id": "string",
  "node_id": "string",
  "project": "companionbot | eli_guardian | consulting | site_devtools",
  "tier": "haiku | sonnet | opus | top",
  "model": "resolved model id, the one asked for",
  "model_answered": "the model the API says wrote the answer | null",
  "route_reason": "which rule/override/escalation selected the tier",
  "escalated": false,
  "escalation_trigger": "null | self_reported_confidence | iterations_without_convergence | conflicting_outputs_across_runs | constraint_conflict_detected | policy",
  "tools_used": ["web_search", "drive", "data_fetcher:access_logs", "..."],
  "tokens": { "in": 0, "out": 0, "cached": 0, "cache_written": 0 },
  "other_attempts": [{ "model": "a model that declined", "in": 0, "out": 0, "cached": 0, "cache_written": 0 }],
  "cache_hit": true,
  "batch": false,
  "batch_requested": false,
  "latency_ms": 0,
  "tries": 2,
  "cost_unknown": false,
  "unknown_tokens": 0,
  "cost_usd": 0.0,
  "confidence": 0.0,
  "guardrail_flags": ["none | not_checked | injection_suspected | content_filter"],
  "outcome": "ok | failed",
  "dry_run": false
}
```

A line that isn't such a record is left out: it can't be read, a token count isn't a
number from 0 to a trillion, or a field the dashboard uses isn't the text or the yes or no
shown here (a missing one is fine). The dashboard and the
review say how many they left out. For a daily ceiling the gateway adds up every count
it can use, and leaves out only practice runs marked `true`, so an odd field never lowers the total.

`cost_usd` and `confidence` are `number | null`. `null` means **not yet
computed** — cost pricing lands with the utilization work, and `confidence` is
populated only when a model self-reports it. Producers emit a number once it's
available and `null` until then; aggregators must **skip nulls, not coerce
them to 0.0** (a coerced zero would understate cost and drag confidence
averages down).

`tokens.in` is the input that had nothing to do with the cache, as the API counts it.
Input read from the cache is `cached`, and input written to it is `cache_written`
(older records don't have it). The dashboard prices them at 1, 0.1 and 1.25 times the
model's input rate. A count the API didn't give is 0.

`cost_unknown: true` marks a call that may have been charged without the API saying how
much: at least one try was sent and then timed out, lost its connection, or came back with
anything but a refusal (a 4xx, or 529 "overloaded") or an answer with whole token counts. `unknown_tokens` is the
call's `max_tokens` for each such try, and counts toward the daily ceiling. The usage page
of the Claude Console shows what was really charged. Older records have neither field, so the
dashboard says nothing of theirs. `tries` is there only when a call took more than one.

`model_answered` differs from `model` when a fallback answered (`../gateway/README.md`), or
when the API adds a date to the name. It is null for a failed call and a practice run. The
dashboard charges a call at the rate of the model that answered, and where a record doesn't
say, at the rate of the one asked for. A model with no rate in `dashboard.py` adds nothing to
the cost, so the page then calls its totals partial and names the models. A call marked
`cost_unknown` makes them partial too, and the page says how many there are. Any other
failed call without tokens adds nothing.

`other_attempts` holds the attempts before the one that answered, from the API's
`usage.iterations`; `tokens` is the answering attempt alone. It is empty when the first model
answered, and older records don't have it. Anthropic charges each attempt at the rate of the
model that ran it. One that declined partway (`out` above 0) is always charged, so the dashboard
prices it. One that declined before it wrote anything is charged for some reasons and not for
others, so the dashboard leaves it out and calls its totals partial.

A byte that isn't UTF-8 spoils only its own character: the gateway and the dashboard both keep
the record if the line is still JSON, so its tokens count. Both skip a byte order mark.

`dry_run: true` marks a practice run, which sent nothing. Gate records carry the mark too.
Marked records are left out of every count, share, rate, cost, ceiling, alert and suggestion;
the dashboard only says how many runs it left out. Records from before the mark existed don't
have it. Nothing in them tells a practice run for certain, so they all count as real, as
they did before.

`guardrail_flags` says what was really checked. `none` means the content filter and
the injection screen ran and found nothing; `not_checked` means they didn't run. The
filter looks for the patterns you set in the policy store's `content_denylist`, a list
of strings. `batch` is how the call was sent and `batch_requested`
what routing asked for. Until the Batch API path is built, `batch` is always false.

`escalation_trigger` values are the **canonical signal names from
`routing/model_tree.json#escalation`** — telemetry producers and dashboards
must use them verbatim (plus `null` for "not escalated" and `policy` for
policy-store-forced routing) so the two files never disagree.

## Gate & action event schema

Model calls aren't the only auditable moments: RBAC denials, confirmation
pauses, and action-tool executions can all happen outside any model call. They
get their own record type in the same JSONL stream:

```json
{
  "ts": "iso8601",
  "record": "gate",
  "request_id": "string",
  "session_id": "string",
  "principal": "user/service identity from the profile store",
  "kind": "rbac_denial | content_filter | injection_screen | injection_flag | guardrails_not_run | budget_ceiling | max_tokens | confirmation_pause | confirmation_result | action_execution",
  "action": "tool + operation (e.g. deploy_hook:trigger, drive:delete), screen:<where>, or model_call:<project>",
  "reversibility": "reversible | irreversible | n/a",
  "decision": "allowed | denied | paused | confirmed | aborted | clean | flagged",
  "result": "ok | failed | n/a",
  "dry_run": false
}
```

Every gate outcome and every action-tool execution writes one — including
denials and pauses where no model was ever called. One exception keeps the log
short: a clean check around a model call is that call's `none` flag and gets no
gate record of its own. A request that is refused before the call has a gate record
and no `model_call` record, because no call was made.

## Dashboards / signals to watch

| Signal | Why | Alert |
|--------|-----|-------|
| Top-tier request share | Keep the expensive tier for the ~10% that need it | `> 15%` (budget guard) |
| Cache-hit rate on workflow runs | Caching is a primary cost lever; misses = wasted input spend | `< 70%` on stable-prefix workflows |
| Cost per project / day | Budget ceilings from the policy store | approaching daily ceiling |
| Escalation rate + trigger mix | Rising escalations = a routing rule or prompt needs work | trend up week-over-week |
| Guardrail flags | Security posture of the gateway itself | any `injection_suspected` acting on an action tool |
| Failed calls (`outcome`) and repeated ones (`tries`) | Reliability | spike |

## Guardrails (the safety gate)

Every request passes these before and after the model call:

1. **RBAC** — the profile/policy store authorizes the user for the tools/actions
   requested; deny → an `rbac_denial` gate record. A tool that isn't in the gate's own table
   (`TOOL_CONFIG`) is denied for everyone. An operation (`read:delete`) that has no
   line of its own there counts as irreversible, whatever the tool does without it.
2. **Content filter** — input and output screened per policy (`content_denylist`).
   A denied input is not sent. A denied answer is withheld, and its cost is logged.
3. **Prompt-injection screen** — tool/connector/web output is untrusted
   (Eli Protocol self-defense); suspicious content is flagged and may not
   trigger an action tool without the gate below. The gate pauses every action of a
   request it remembers flagging. Don't rely on that memory alone: keep the flag with the
   request (from `screen_tool_output()`, or the gateway's `injection_suspected`) and pass it
   on as `triggered_by_flagged` in each of its actions. The gateway screens the whole
   input and the answer. It still sends flagged text, because no tool goes with the
   call, and says so in the decision's `alerts`. The screen is a hint; RBAC and the
   action gate are the control, whether or not it flagged anything.
4. **Irreversible-action gate** — any tool tagged `irreversible` (deploy,
   delete, external send, credential use) pauses for confirmation with the
   blast radius stated (`brain-stack/CLAUDE.global.md#safety`). No exceptions
   for automated flows unless the policy store pre-authorizes that exact action
   (tool and operation) for that user, in `preauthorized_actions`. What the action
   says about itself (`reversibility`, `preauthorized`) never removes a pause. A
   `reversibility` other than `reversible` adds one.
5. **High-impact review** — policy-flagged outputs get a top-tier review pass
   before reaching the user. *(Not built. A risk flag sends the work itself to the
   top tier.)*

The gateway's `complete()` runs 2 and 3. 1 and 4 are `check_action()` in
`guardrails.py`, for the program that holds the tools. If the checks can't run
before a call (a missing policy store, say), nothing is sent and the caller is told.

**Daily token ceiling.** Before a paid call the gateway adds up the project's tokens
(`in` + `out` + `cached` + `cache_written`, of `other_attempts` too, + `unknown_tokens`) in this
log since 00:00 UTC, and refuses once the ceiling is reached. Cached input counts in full,
whatever its price. The call that crosses it goes through, and so do calls already under way,
so leave room (`../gateway/README.md`). If the log can't be read, a project with a ceiling is
refused with an error that says why. Give every project a ceiling and name the project in
every request. A project whose ceiling is not a number is refused too, and so is every named
project if the budgets can't be read. No log yet counts as zero.

If a record can't be written after a call, the caller still gets the answer, the
gateway says so on stderr, and the call's tokens count toward the ceiling until the
gateway restarts.

Gate outcomes tied to a model call also land in that call's `guardrail_flags`;
outcomes outside a model call (denied requests, standalone action executions)
are captured as `gate` records. The two record types together are the audit
trail — neither alone is complete.

## Feedback loop

- **Capture:** user ratings, explicit corrections, and "this went wrong"
  signals attach to the `request_id` that produced the output.
- **Review:** a periodic (weekly) top-tier pass reads the telemetry +
  corrections and asks: which routes misfired? which prompts underperformed?
  where did escalation trigger too late or never?
- **Act:** it proposes concrete changes — a routing rule, a prompt pattern, an
  escalation threshold — as a **PR against this directory**. Routing policy
  evolves through reviewed diffs, not silent drift. Every change is versioned;
  `routing/model_tree.json` and `routing/routing_policy.md` move together.

## What is deliberately NOT claimed

Telemetry measures real tokens, real latency, real cost against the real model
that ran. It does not — and cannot — reattribute a tier's usage to a cheaper
one. The cost levers it helps you tune are the honest three: **tier-fit
routing, cache-hit rate, and batch coverage.**
