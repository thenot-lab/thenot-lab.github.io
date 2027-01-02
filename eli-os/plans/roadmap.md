# Eli OS v2 — Build Roadmap

Phased plan from the current specs to a running system. Each phase has a
concrete deliverable and an acceptance check. Home-executable throughout:
single admin, one box, zero/low dependency.

## Phase 0 — Specs (this PR) ✅

- **Deliverable:** the `eli-os/` specification set + the `brain-stack/`
  substrate it builds on.
- **Acceptance:** every layer (gateway, routing, protocol, memory,
  orchestration, observability) has a spec with schemas; JSON validates;
  cross-references resolve.

## Phase 1 — Gateway skeleton + routing ✅ (`gateway/`)

- **Deliverable:** a stateless gateway service (FastAPI or similar) that
  accepts a request, runs the classifier, applies `routing/model_tree.json`,
  calls the chosen model endpoint, and returns the result. Load routing from
  the JSON so policy changes are config, not code.
- **Acceptance:** a request with each task type routes to the tier the policy
  predicts; every call writes a telemetry record
  (`observability/telemetry_spec.md` schema).

## Phase 2 — Memory + caching ✅ (`memory/`)

- **Deliverable:** SQLite-backed short-term store; SQLite+vec long-term store
  with write-back of decisions/playbooks; the profile/policy store seeded from
  versioned YAML. Prompt assembly uses the brain-stack cache order.
- **Acceptance:** escalation handoff carries full short-term context (not a
  summary); cache-hit rate on a repeated workflow ≥70%.

## Phase 3 — Orchestration (task graph) ✅ (`orchestration/`)

- **Deliverable:** the DAG engine (`orchestration/task_graph_spec.md`): plan → execute →
  aggregate → review, with concurrency, retries, and node escalation.
- **Acceptance:** the Guardian worked example runs end to end; the top-tier
  node (n4) is *skipped* when its escalation condition isn't met, and *runs*
  when it is.

## Phase 4 — Eli Protocol wired into Guardian ✅ (`protocol/guardian.py`)

- **Deliverable:** Guardian findings flow triage → STRIDE → semantic → verdict
  → report through the tiers; output in the `net_sec_hardening` schema with
  evidence per finding and a protocol-phase tag per fix; playbooks in
  `protocol/` are loadable.
- **Acceptance:** a scan produces a report where every finding carries
  evidence and every remediation is tagged prevent/detect/respond/recover;
  a contested finding escalates to the top tier and is logged.

## Phase 5 — Guardrails + self-defense ✅ (`observability/guardrails.py`)

- **Deliverable:** RBAC, content filter, prompt-injection screen on
  tool/connector output, and the irreversible-action gate; guardrail outcomes
  in telemetry.
- **Where it runs:** the gateway's `complete()` runs the content filter and the
  injection screen before and after every model call, and refuses a project that
  has reached its daily token ceiling. RBAC and the action gate are
  `check_action()`, which a program with tools calls before it uses one. The
  gateway gives models no tools, so today only the demo and the tests call it.
- **Not built:** the Batch API (batch jobs go out as ordinary full-price calls and
  are logged that way), the confirmation step that follows a pause, and the
  high-impact review pass.
- **Acceptance:** an injected instruction in fetched content cannot trigger an
  action tool without the gate; an irreversible action pauses for confirmation
  with blast radius stated.

## Phase 6 — Feedback loop + dashboard ✅ (`observability/dashboard.py` + `review.py`)

- **Deliverable:** the observability dashboard (cost/day, top-tier share,
  cache-hit, escalation mix, guardrail flags) + the weekly top-tier review that
  proposes routing/prompt changes as PRs.
- **Acceptance:** the review produces at least one concrete, reviewed routing/
  prompt PR from real telemetry; top-tier share stays within target.

## Phase 7 — Deployment (home box / VPS) ✅ (`deploy/`)

- **Deliverable:** the ARCHITECTURE §8 deployment view as artifacts: a
  BRA.Y.AI service registration for the Dominion home box (launcher +
  config entry + health check on `GET /healthz`, port 8484) and a hardened
  systemd unit for a small VPS. Secrets stay in env files outside the repo.
- **Acceptance:** the gateway starts and restarts under the service manager
  (not by hand); `/healthz` returns the loaded policy version; telemetry
  accumulates at the configured `ELI_TELEMETRY` path and the dashboard
  renders from it unchanged. Runs on the box — see `deploy/README.md`.

## Phase 8 — Survivable instance (OneDrive core) ✅ (`instance/`)

- **Deliverable:** the instance split into a OneDrive-resident **durable
  core** (atomic, host+timestamp-stamped state snapshots via `VACUUM INTO`,
  telemetry copies, a git bundle of the repo, session handoffs) and a
  disposable **local runtime**; `snapshot.py` does every core write,
  `bootstrap.ps1` rebuilds a working gateway on a fresh machine from the
  synced folder alone. Cloud sessions (which cannot mount OneDrive)
  read handoffs from a private repo; never push one to this public one.
- **Acceptance:** wipe test (fresh machine → bootstrap → `/healthz` + last
  snapshot's data present); conflict test (two hosts, same minute → two
  files, no `-conflict` copies); handoff round-trip byte-identical.
  Verified offline: snapshot → wipe → restore, bundle re-clone, handoff
  read-back.

## Dependency order

```text
Phase 0 ─▶ 1 ─▶ 2 ─▶ 3 ─▶ 4
               └────────▶ 5 ─▶ 6 ─▶ 7 ─▶ 8
```

Phase 5 (guardrails) can start once the gateway (1) exists; everything else is
linear. Ship Phase 1–2 before wiring Guardian (4) so routing, memory, and
caching are proven before the first real product rides on them.

## Status — all phases implemented

Every phase now has a runnable, stdlib-only implementation with an offline
test suite encoding its acceptance criteria; CI runs them all. `eli-os/demo.py`
runs the whole stack end to end without an API key: gateway routing →
memory + escalation handoff → Guardian scan through the task graph →
guardrails gate → dashboard + feedback review over the shared telemetry log.

| Phase | Module(s) | Tests |
|-------|-----------|-------|
| 1 | `gateway/gateway.py` | 134 |
| 2 | `memory/memory.py`, `memory/prompt_assembly.py` | 23 |
| 3 | `orchestration/task_graph.py` | 16 |
| 4 | `protocol/guardian.py` + `playbooks/` | 53 |
| 5 | `observability/guardrails.py` | 29 |
| 6 | `observability/dashboard.py`, `observability/review.py` | 36 |
| 7 | `deploy/` (launcher, BRA.Y.AI entry, systemd unit) | — (smoke: serve → `/healthz` → telemetry) |
| 8 | `instance/` (snapshot.py, bootstrap.ps1) | 107 (and smoke: snapshot → wipe → restore → handoff) |

The models are called through the Anthropic Messages API (`gateway.call_model`);
everything else — routing, memory, orchestration, scanning, guardrails,
telemetry, dashboard — runs locally with no third-party dependencies.

## Out of scope for v2

- Multi-box / autoscaling deployment (home-scale is the target).
- Fine-tuning or self-hosting model weights.
- Any mechanism claiming to change billing tier — it does not exist.
