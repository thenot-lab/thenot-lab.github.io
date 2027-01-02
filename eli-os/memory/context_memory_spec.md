# context_memory_spec.md — Context & Memory Layer

Three stores. Shared across tiers so escalation carries full history. Sized for
single-admin / home-scale (SQLite-first; upgrade only when a limit is real).

The database is `eli_memory.db` in the local runtime folder (`ELI_RUNTIME`), the
folder `instance/snapshot.py` backs up. `ELI_MEMORY_DB` overrides it. Both must be
full paths (`~` is allowed). On systems with file modes a new database, and a folder
made for it, can be opened by its owner only.

## 1. Short-term context store

Conversation state + the current task's working set. Lives for the task's
lifetime; evicted or archived after.

```json
{
  "session_id": "string",
  "project": "companionbot | eli_guardian | consulting | site_devtools",
  "task_id": "string",
  "current_node": "task-graph node id (see orchestration/task_graph_spec.md)",
  "messages": ["ordered conversation turns"],
  "intermediate_outputs": [{ "node": "id", "tier": "haiku|sonnet|opus|top", "output": "…", "confidence": 0.0 }],
  "active_constraints": ["hard constraints carried across the whole task"],
  "cache_key": "the brain-stack cache key for the stable prefix in use"
}
```

A session needs a `project`. An id that is taken is refused, so a session is never
overwritten: `evict()` it first, or use another id. Several programs can add to one
session at the same time.

Backing store: Redis if already running, else a SQLite table. Single admin does
not need Redis; don't add it for its own sake.

## 2. Long-term memory / vector store

Durable knowledge, retrieved by semantic search at task start.

- **Contents:** architecture specs (this repo), prior decisions + their
  rationale, playbooks (`protocol/`), past Guardian findings, engagement
  reports, brand/tone docs.
- **Schema per record:** `{ id, project, type, title, text, embedding, source,
  created_at, supersedes? }`.
- **Retrieval:** top-k by cosine similarity, filtered by `project`; injected as
  the `[CONTEXT_BLOB]` slot of the prompt skeleton. A project is required. Code that
  means every project says so: `search(query, project=memory.ALL_PROJECTS)`, which
  also finds old records saved without one.
- **Heavy user:** the top tier, for tradeoff analysis and approach
  recommendation — it reads prior decisions so it doesn't re-litigate settled
  ones.
- **Backing store:** SQLite + sqlite-vec, or pgvector if Postgres already runs.
- **Write policy:** decisions and playbooks are written back after a task
  completes (with `supersedes` linking the record they replace) so the store
  is the living memory, not a stale dump. `supersedes` must name a record of the
  same project, or an old one saved without a project; otherwise nothing is saved.

## 3. Profile & policy store

Governs *who* gets *what* and *when the top tier is mandatory*.

```yaml
users:
  admin:
    role: owner
    permissions: [all_tools, irreversible_actions_with_gate]
    preauthorized_actions: []   # exact actions that skip the pause, e.g. deploy_hook:trigger
    tone: direct
    risk_threshold: high        # tolerates the model acting without asking on reversible work
policies:
  force_top_tier_review_when:
    - output_is_security_critical
    - decision_is_high_impact         # architecture, spend, external commitment
    - action_is_irreversible_and_external
  budgets:
    per_project_daily_token_ceiling:
      eli_guardian: 2_000_000
      consulting: 1_000_000
      companionbot: 500_000
      site_devtools: 250_000
  top_tier_share_target: 0.10
  content_denylist: []          # patterns refused in what goes to a model and what comes back
```

Project names are in lower case here; a request's is made so. A ceiling is a number, 0 or
more.

`deploy_hook` and `deploy_hook:trigger` are two different entries in
`preauthorized_actions`: neither covers the other. The gate sees only the name, not
what the action is aimed at.

These conditions come first in routing: a request that carries one in `risk_flags`
goes to the top tier regardless of task size, before any project rule is looked at.
The gateway takes the names from `routing/model_tree.json`, where `risk_flag_aliases`
maps the two it spells differently; a gateway test fails if a name here has no match
there. A project that has reached its daily token ceiling (UTC day) is refused by the
gateway until the next day; nothing is moved to batch for it.

## Escalation handoff (why the stores matter)

When Opus stalls and the router escalates (`routing/model_tree.json#escalation`),
the top-tier call receives, assembled in cache-friendly order:

1. Stable prefix (brain-stack: global + project + patterns + workflow) — cached.
2. **Full short-term context** — every intermediate output *and its confidence*,
   not a summary. The contradictions are the signal.
3. **Relevant long-term memory** — prior decisions on this surface.
4. The escalation reason (which trigger fired).

Rule: **never hand up a summary.** Summarizing before escalation discards the
conflicting outputs that triggered the escalation in the first place.
