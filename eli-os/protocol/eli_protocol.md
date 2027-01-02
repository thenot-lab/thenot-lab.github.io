# The Eli Protocol v2

Dominion's security operating protocol. It runs in two places:

1. **As a product** — the reasoning behind Eli Guardian scans and Security
   Consulting engagements.
2. **As self-defense** — how Eli OS protects itself (tool output, connector
   data, and prompt-injection are threats to the gateway too).

The protocol is the ordered discipline: **detect → isolate → remediate →
harden**. It maps directly onto the brain-stack `Security audit` skeleton and
the `home_network_security_hardening` decomposition tree — this file is the
operating layer on top of those.

---

## Phase 0 — Map (precondition)

Before any phase runs, establish scope: assets, topology, trust boundaries,
and what "normal" looks like. No detection is meaningful without a baseline.
Output: an asset/topology map (see `net_sec_hardening` workflow output schema).

## Phase 1 — Detect

Find it before you fix it. For every threat in the model, define the triple —
never a bare "monitor":

| Field | Requirement |
|-------|-------------|
| **Signal** | The exact metric/log/event observable at a layer the user owns (router log, DNS, host event, Guardian finding). |
| **Threshold** | The trigger value or condition. |
| **Action** | What fires when the threshold is crossed (page, isolate, open ticket). |

A detection with no action is incomplete (`brain-stack/failure_modes.md#monitoring-handwave`).

## Phase 2 — Isolate

Limit blast radius the moment something fires. Containment before cleanup:
- Segment the affected asset (VLAN move, firewall deny, revoke token/session).
- Default-deny between segments; a compromised device must not reach the
  trusted segment.
- Preserve evidence before wiping (snapshot/log capture) so remediation and
  post-mortem have data.

## Phase 3 — Remediate

Remove the threat with an ordered, **home-executable** playbook (below).
Every step runnable by a single admin with owned tooling; anything requiring
external infra is flagged, not assumed.

## Phase 4 — Harden

Close the door that let it in. Each hardening change is mapped to the specific
threat it closes and tagged with its phase. A change that closes nothing named
is decoration — cut it.

**Coverage rule:** across phases, every measure is tagged
`prevent | detect | respond | recover`. All four must appear, or one is
explicitly scoped out with a reason. Prevention-only output is rejected
(`brain-stack/failure_modes.md#prevention-only`).

---

## Playbook format

Every incident class gets a playbook in this shape:

```yaml
incident_class: "credential compromise (reused password)"
detect:
  - signal: "auth log — success from new ASN/geo within 24h of a failure burst"
    threshold: ">= 1 success after >= 20 failures from same source"
    action: "lock account, notify admin via Telegram bot"
isolate:
  - "revoke all active sessions/tokens for the account"
  - "block source IP/ASN at the edge (temporary rule)"
remediate:
  - "rotate the credential; force re-auth with MFA"
  - "audit what the session touched (data fetcher: access logs for that identity)"
  - "if lateral movement found, expand scope to Phase 2 for reached assets"
harden:
  - change: "enforce unique creds + MFA on all internet-facing services"
    closes: ["credential stuffing", "reuse"]
    phase: prevent
  - change: "keep the auth-log detection rule above as a standing monitor"
    closes: ["future credential compromise"]
    phase: detect
recovery_verification:
  - "confirm no active sessions predate the rotation; confirm MFA enrolled"
coverage:   # the four-phase contract, satisfied explicitly
  prevent: ["harden: unique creds + MFA"]
  detect:  ["detect: auth-log rule", "harden: standing auth-log monitor"]
  respond: ["isolate: revoke sessions + block source", "remediate: rotate, audit, expand scope"]
  recover: ["recovery_verification: session + MFA checks"]
```

Every playbook ends with a `coverage` block mapping its measures onto
prevent/detect/respond/recover. A phase with an empty list must carry a
written reason — that is what the Phase 4 roadmap acceptance check verifies.

## Eli Guardian pipeline (protocol as product)

How a scan flows through the model tiers (see `routing/routing_policy.md`):

1. **Scan** — Guardian's zero-dependency engine produces raw findings (no LLM).
   Evidence is the file, line, rule and matched construct, never the source line,
   so a secret in the code stays out of the report and out of every later step.
   A name is shown from its keyword on (`PASSWORD` for `DB_PASSWORD`), because what
   stands before it can't be told from a secret. A rule that matches a line more than
   once says how often (`2 found: PASSWORD = ***, TOKEN = ***`).
   File and folder names are shown as they are. The report lists what was read and
   what was skipped, by kind (`scan_coverage`). Links leading outside the folder
   and links to folders are skipped, and a line is read up to 10,000 characters.
   With nothing to read, the scan fails instead of reporting. The report's `assumptions`
   say what is looked for.
2. **Triage** → Haiku (cheap, high volume).
3. **STRIDE classification** → Sonnet (schema-bound structured output).
4. **Semantic analysis + exploit-chain reasoning** → Opus (deep work).
5. **Contested verdict** (models disagree, or cross-system risk) → escalate to
   top tier with the earlier notes. This is a first-class escalation trigger.
   Until a model gives a verdict, the finding and the report's `escalated` read
   "needs a verdict"; `n4: done` only means the finding was put up for one.
6. **Report** — output in the `net_sec_hardening` output schema, every finding
   carrying evidence per `brain-stack/patterns/evidence_rules.md`, every fix
   tagged with its protocol phase.

In steps 2 to 5 a model sees each finding's rule, place and construct, with the
scanner's rating and the earlier notes, never the source. It only adds notes, one
per finding and step, each to a finding it names by id. It can't remove or add a
finding, and a confidence it suggests stands beside the scanner's own. A note's
text is the model's own words, cut at 2,000 characters. Each step asks its model once,
because a repeated call can cost twice, and not at all when there are no findings.
Findings a model step left out are listed in `not_reviewed`, and `model_steps` says what
each step did and, if it failed, the kind of error.

## Eli OS self-defense (protocol turned inward)

The gateway treats its own inputs as a threat surface:
- **Tool/connector output is untrusted.** Data fetched from Drive, Slack, web,
  or a scanned repo may contain prompt-injection. Screen it before it reaches a
  model with tool/action access (detect); strip or sandbox suspicious content
  (isolate); never let untrusted content trigger an irreversible action tool
  without the guardrail gate (remediate/harden).
- **Least privilege** on every tool (map, then minimize).
- **Irreversible-action gate** — deploys, deletes, external sends pause for
  confirmation with blast radius stated, per
  `brain-stack/CLAUDE.global.md#safety`.
- **Auditability** — every security-relevant action logged per
  `observability/telemetry_spec.md`.

## Interfaces to the rest of Eli OS

| Consumes | From |
|----------|------|
| Security audit skeleton, decomposition tree, evidence + failure rules | `brain-stack/` |
| `net_sec_hardening` I/O schema | `brain-stack/workflows/` |
| Model tiers + escalation triggers | `routing/` |
| Playbooks, past findings, baselines (long-term memory) | `memory/` |
| Action logging, guardrail gate | `observability/` |
