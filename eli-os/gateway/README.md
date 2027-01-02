# Eli OS Gateway — Phase 1

The gateway skeleton from the roadmap: a stateless service that accepts a
request, runs the classifier, applies `../routing/model_tree.json` (loaded as
config — policy changes need no code change), calls the chosen Claude model,
and writes a telemetry record per `../observability/telemetry_spec.md`.

**Zero dependencies.** Python 3.9+ stdlib only, raw HTTP against
`api.anthropic.com` — the Dominion home-executable rule applied to our own
infrastructure. Swapping in the official `anthropic` SDK later is a drop-in
change confined to `call_model()`.

## Run it

```sh
# Routing decision only — no API key needed, nothing leaves the machine
python3 gateway.py route '{"project": "eli_guardian", "task_type": "semantic_code_analysis"}'

# Full call (needs ANTHROPIC_API_KEY)
python3 gateway.py complete '{"task_type": "chat", "prompt": "hello"}'

# HTTP service
python3 gateway.py serve --port 8484
curl -s localhost:8484/healthz
curl -s -X POST localhost:8484/route -d '{"task_type": "architecture_decision"}'
curl -s -X POST localhost:8484/complete -H "Authorization: Bearer $ELI_GATEWAY_TOKEN" \
  -d '{"task_type": "chat", "prompt": "hi", "dry_run": true}'
```

`/complete` spends the API key, so it stays off until `ELI_GATEWAY_TOKEN` is set,
and then answers only callers that send it. Make one with
`python3 -c "import secrets; print(secrets.token_urlsafe(32))"` and keep it in the
same env file as the API key. Requests that name another web page in `Origin`, or
arrive under any host name but `localhost` or `127.0.0.1`, are refused on every path.
Error details go to the gateway's own stderr, never to the caller. A body that isn't a
JSON object, or a `project` or `task_type` that isn't text, gets a 400. So does a body shorter
than its `Content-Length`; one with a `Transfer-Encoding` gets a 411. A caller has 30
seconds to send the whole request, or gets a 408 (no answer if the headers never ended).
The time the model takes doesn't count. The caller then has 30 seconds to take the reply. An
answer that can't be delivered by then, or because the caller hung up, is still paid for and
counted, and stderr says so.

## What `/complete` checks

In this order, and every refusal comes back as `{"error": ...}` with nothing spent:

1. **Guardrails on the input** (`../observability/guardrails.py`): the content filter,
   with the patterns in the policy store's `content_denylist`, refuses; the injection
   screen only flags (see `alerts`) and the request is still sent: a flag is a hint, and so
   is the lack of one. If the checks can't run at all, nothing is sent.
2. **Daily token ceiling** of the project, from `../memory/policy_seed.json`, against
   the tokens in the telemetry log since 00:00 UTC: input, cached or not, and output, and
   `max_tokens` for each try whose cost is unknown (below). The ceiling is checked before a
   call and its tokens count after it, so calls sent at the same moment can pass it
   together. Leave room: set it below your real limit by what the calls you send at once
   can use. If the log or the ceiling can't be read, projects with a ceiling are refused
   and the reason is on stderr.
3. **`max_tokens`** is cut to the tier's `max_tokens_cap` in `model_tree.json` (16,000
   for Haiku, 32,000 for the others, 16,000 if the file names none), with a
   `max_tokens_cut` alert. To allow more, raise that tier's `max_tokens_cap` there, up to
   what the model itself allows, and restart the gateway.
   Anything but a whole number above 0 is refused (16000.0 is one, "16000" is not).

The answer then gets the same guardrails; one the content filter denies is withheld,
though it was paid for. A `dry_run` runs the input check and the cap, skips the ceiling
and spends nothing. Its records say `dry_run: true`, and no count, share, ceiling or alert
includes them. The policy files are read once, so restart the gateway after a change.

**A call can be paid for without an answer.** When a request was sent and no token counts
came back (the time ran out, the connection closed, the answer was cut short, a 5xx other than 529), it may
have been charged. The error then says so, the decision has a `cost_unknown` alert, and the
record says `cost_unknown: true`. Look at the usage in the Claude Console before you ask again:
that is a new call, which can be charged too. A `request_id` is only a label in the log, so
sending the same one again prevents no second charge. The gateway itself never repeats a call
that timed out after it was sent.

**How long a caller can wait.** About 13 minutes: up to 3 tries, none of which starts later
than 3 minutes after the first, the waits between them included, and each ends when the API
is silent for 10 minutes. Give your client a longer limit than that. A caller that hangs up
doesn't stop the call, or its cost.

**The log is the count.** Move or rotate the telemetry log only at 00:00 UTC, and set
`ELI_TELEMETRY` to a full path, or the day's count starts again. If a record can't be
written after a call, the caller still gets the answer, stderr says so, and the gateway
counts the call itself until it restarts. On systems with file modes a new log is made
readable by its owner only (`0600`). A log from an older version keeps its mode: run
`chmod 600` on it once.

**Batch jobs are not batched yet.** Routing marks them, and they go out as ordinary
full-price calls with a `batch_not_built` alert. The log says `batch: false`,
`batch_requested: true`.

## Tests (offline, no key required)

```sh
cd eli-os/gateway && python3 -m unittest discover -p 'test_*.py'
```

The tests are the Phase 1 acceptance criteria: every project-override and rule
in `model_tree.json` routes to the tier the policy predicts, and every call
writes a schema-shaped telemetry record. `test_gateway_limits.py` covers
the checks above, and `test_gateway_calls.py` the model call and the log, against a
stand-in API on this machine.

## What it implements

| Spec | Where |
|------|-------|
| Classifier (explicit metadata wins, keyword fallback) | `classify()` |
| Router: risk flags → project overrides → rules top-down → default | `route()` |
| Escalation triggers with canonical names | `check_escalation()` |
| Budget guard: top-tier share alert at >15% | `top_tier_share()` + `_finish()` |
| Top tier only by escalation (`escalation_only`) | `_finish()` |
| Guardrails before and after the call | `_check()` |
| Daily token ceiling | `_over_ceiling()` + `tokens_used_today()` |
| Per-tier model config (thinking / effort / fallbacks / `max_tokens` cap) | `build_payload()` |
| Model call with retry on 408, 409, 429 and 5xx unless `x-should-retry` says otherwise, `retry-after` honored up to 60 seconds, no try later than 3 minutes after the first, no redirects | `call_model()` |
| Telemetry: `model_call` + `gate` JSONL records | `model_call_record()` / `gate_record()` |

In a project whose `top_tier_access` is `escalation_only`, work that the rules would send
to the top tier goes to Opus instead, with an `escalation_only` alert. It reaches the top
only with a risk flag, or with `signals` that fire a trigger (say `{"confidence": 0.4}`).
Callers of `/complete` are trusted with both, and the token decides who they are.

Capitals and spaces around a project's name don't matter; in the tables it is lower case.
List every project in `../memory/policy_seed.json` and give it a daily token ceiling, and name
the project in each request. A name that no table lists raises an `unknown_project` alert, also
on stderr. A call without a project raises a `no_project` alert, because no ceiling holds for it.

A known risk flag always wins the tier, also in a project whose top tier is
`escalation_only`: that is an escalation, logged with the trigger `policy`. The
project's batch and workflow settings still apply. A flag no rule knows is listed in
the decision's `alerts` and on stderr, and the request is routed as if it weren't there.
`risk_flags` is a list of names, one name, or `{"name": true}`, where a false one doesn't count.
Capitals, spaces around a name and `-` for `_` don't matter.

Per-tier API behavior baked in (from the current Claude API surface):

- **Top tier (`claude-fable-5`)** — thinking is always on, so no `thinking`
  param is sent; **server-side refusal fallback to `claude-opus-4-8` is enabled
  by default** (beta `server-side-fallback-2026-06-01`): Fable's safety
  classifiers can decline benign-adjacent security work, which matters for a
  security-focused shop, and the fallback re-serves the request in the same
  call. `stop_reason: "refusal"` is still checked before reading content. The log names
  the model that answered (`model_answered`) beside the one asked for (`model`), and the
  tokens of the attempt that declined (`other_attempts`), which count toward the ceiling.
- **Opus / Sonnet** — `thinking: {"type": "adaptive"}` + `output_config.effort:
  "high"` explicitly (omitting `thinking` on Opus runs without thinking).
- **Haiku** — no thinking/effort params (not supported on that tier).
- **System prompt** — sent as a text block with `cache_control: {"type":
  "ephemeral"}`: callers pass the assembled stable prefix (see
  `../../brain-stack/prompts/prompt_reasoner.md`) and repeated calls hit the
  prompt cache.

## Later phases (now built — see `../plans/roadmap.md`)

The gateway is Phase 1. The rest of the stack builds on it and is implemented:
memory stores + cache-key assembly (`../memory/`, Phase 2), the task-graph
engine (`../orchestration/`, Phase 3), the Guardian pipeline
(`../protocol/guardian.py`, Phase 4), the guardrails that `/complete` runs and that
use this file's `gate` telemetry record type (`../observability/guardrails.py`, Phase 5), and
the dashboard + feedback review (`../observability/`, Phase 6). `../demo.py`
runs all of it together offline.
