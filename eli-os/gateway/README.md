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
Error details go to the gateway's own stderr, never to the caller.

## Tests (offline, no key required)

```sh
cd eli-os/gateway && python3 -m unittest discover -p 'test_*.py'
```

The tests are the Phase 1 acceptance criteria: every project-override and rule
in `model_tree.json` routes to the tier the policy predicts, and every call
writes a schema-shaped telemetry record.

## What it implements

| Spec | Where |
|------|-------|
| Classifier (explicit metadata wins, keyword fallback) | `classify()` |
| Router: risk flags → project overrides → rules top-down → default | `route()` |
| Escalation triggers with canonical names | `check_escalation()` |
| Budget guard: top-tier share alert at >15% | `top_tier_share()` + `_finish()` |
| Per-tier model config (thinking / effort / fallbacks) | `build_payload()` |
| Model call with retry on 429/5xx, `retry-after` honored | `call_model()` |
| Telemetry: `model_call` + `gate` JSONL records | `model_call_record()` / `gate_record()` |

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
  call. `stop_reason: "refusal"` is still checked before reading content.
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
(`../protocol/guardian.py`, Phase 4), the guardrails that consume this file's
`gate` telemetry record type (`../observability/guardrails.py`, Phase 5), and
the dashboard + feedback review (`../observability/`, Phase 6). `../demo.py`
runs all of it together offline.
