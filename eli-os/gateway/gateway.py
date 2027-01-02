#!/usr/bin/env python3
"""Eli OS gateway — Phase 1 (roadmap: eli-os/plans/roadmap.md).

Stateless gateway: accepts a request, classifies it, routes it with
routing/model_tree.json (config, not code), calls the chosen Claude model
endpoint, and writes a telemetry record per observability/telemetry_spec.md.

Zero-dependency by design (Dominion ethos): Python stdlib only, raw HTTP
against api.anthropic.com. Swapping in the official `anthropic` SDK later is
a drop-in upgrade confined to `call_model()`.

Usage:
    python3 gateway.py route '<request-json>'          # routing decision only
    python3 gateway.py complete '<request-json>'       # route + model call
    python3 gateway.py serve [--port 8484]             # HTTP: /route /complete /healthz

Request JSON shape (the variable suffix; see brain-stack/prompts/prompt_reasoner.md):
    {
      "project": "eli_guardian",            # optional; enables project overrides
      "task_type": "finding_triage_dedup",  # optional; inferred if missing
      "risk_flags": [],                     # optional; a known flag forces the top tier
      "interactive": true,                  # optional; batch guard signal
      "system": "...", "prompt": "...",     # the actual content
      "max_tokens": 16000,                  # optional; cut to the tier's max_tokens_cap
      "signals": {"confidence": 0.4},       # optional; escalation signals, see check_escalation
      "dry_run": true                       # optional; skip the API call
    }

Env: ANTHROPIC_API_KEY (required for live calls; dry_run works without),
     ELI_GATEWAY_TOKEN (required by HTTP /complete: callers send it as a Bearer token),
     ELI_TELEMETRY (JSONL path, default ./telemetry.jsonl; make it a full path),
     ELI_MODEL_TREE (policy path, default ../routing/model_tree.json),
     ELI_POLICY_SEED (budgets and content filter, default ../memory/policy_seed.json).

complete() checks the input with observability/guardrails.py and the project's daily
token ceiling before it spends anything, and checks the answer before handing it over.
"""

import contextlib
import hmac
import io
import json
import math
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
# Fable 5 safety classifiers can decline benign-adjacent security work; the
# server-side fallback re-serves the request on Opus 4.8 in the same call.
FALLBACK_BETA = "server-side-fallback-2026-06-01"
DEFAULT_MAX_TOKENS = 16000
RETRY_AFTER_MAX = 60.0  # seconds: the longest wait the API can ask of us
RETRY_SECONDS = 180  # no try starts later than this after the first one

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "observability"))  # for _guardrails()
POLICY_PATH = Path(os.environ.get("ELI_MODEL_TREE", HERE.parent / "routing" / "model_tree.json"))
TELEMETRY_PATH = Path(os.environ.get("ELI_TELEMETRY", "telemetry.jsonl"))
MAX_BODY_BYTES = 1_048_576  # 1 MiB cap on POST bodies
READ_SECONDS = 30  # for a caller to send a whole request, and again to take the reply

# Serializes JSONL appends so concurrent ThreadingHTTPServer requests can't
# interleave partial lines (which would then break top_tier_share parsing).
_TELEMETRY_LOCK = threading.Lock()
# top_tier_share() is called on every top-tier route and every /healthz probe;
# cache the scan keyed by (mtime, size) so unchanged files aren't re-read.
_SHARE_CACHE = {}
# Today's tokens per project, and how far into the log they were counted: see tokens_used_today().
_USE_CACHE = {}
# Tokens of calls the log couldn't take, by (UTC day, project): they count all the same.
_UNLOGGED = Counter()
# One Guardrails for the whole process: it remembers which requests it flagged.
_GUARD = None
_GUARD_LOCK = threading.Lock()

# Crude content classifier: only consulted when the caller sends no task_type.
# Explicit metadata always wins — this is a fallback, not the router.
KEYWORD_TASK_TYPES = [
    (("architecture", "strategy", "tradeoff"), "architecture_decision"),
    (("plan", "design", "build", "implement", "refactor"), "multi_step_plan"),
    (("summarize", "format", "rewrite", "translate"), "summarize"),
    (("classify", "triage", "dedup"), "triage"),
]


def load_policy(path=POLICY_PATH):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def project_key(name):
    """A project's name as our tables write it: lower case. Older log lines may differ."""
    return name.strip().lower() if isinstance(name, str) else name


def classify(request, policy):
    """Derive routing features. Explicit fields win; content heuristics fill gaps."""
    if not isinstance(request, dict):
        raise CallerError("the request must be a JSON object")
    for field in ("project", "task_type"):
        if not isinstance(request.get(field), (str, type(None))):
            raise CallerError(f"{field} must be text")
    for field in ("request_id", "session_id", "task_id", "node_id"):  # all four go into the log
        if not isinstance(request.get(field), (str, int, float, type(None))):
            raise CallerError(f"{field} must be text or a number")
    flags = request.get("risk_flags") or []
    if isinstance(flags, dict):  # {"flag": true}: one that is false is not raised
        flags = [f for f, on in flags.items() if on]
    elif isinstance(flags, str) or not hasattr(flags, "__iter__"):  # one bare flag
        flags = [flags]
    aliases = policy.get("risk_flag_aliases", {})
    known = {f for r in policy["rules"] for f in r.get("match", {}).get("risk_flags") or []}

    def flag_name(flag):  # as the rules spell it; one they don't know stays as it was sent
        name = str(flag).strip().lower().replace("-", "_")
        name = aliases.get(name, name)
        return name if name in known else str(flag)

    project, prompt = request.get("project"), request.get("prompt")
    text = prompt if isinstance(prompt, str) else _block_text(prompt)
    features = {  # project names are lower case in our tables
        "project": project_key(project),
        "task_type": request.get("task_type"),
        "risk_flags": [flag_name(f) for f in flags],
        "interactive": bool(request.get("interactive", True)),
        "input_length": len(text),
    }
    if not features["task_type"]:
        text = text.lower()
        for keywords, task_type in KEYWORD_TASK_TYPES:
            if any(k in text for k in keywords):
                features["task_type"] = task_type
                break
        else:
            features["task_type"] = "chat" if features["input_length"] < 500 else "doc_operation"
    return features


def _resolve_override(value):
    """Overrides are either a tier string or {tier, batch?, workflow?}."""
    if isinstance(value, str):
        return {"tier": value, "batch": False, "workflow": None}
    return {"tier": value.get("tier"), "batch": value.get("batch", False),
            "workflow": value.get("workflow")}


def _listed(project, policy):
    """Is the project in the routing tables or the policy store's ceilings?"""
    if project in policy.get("project_overrides", {}):
        return True
    try:
        return _guardrails().policy.daily_ceiling(project) is not None
    except Exception:  # noqa: BLE001 — a policy store we can't read; complete() refuses and says why
        return True


def route(request, policy):
    """Apply routing/model_tree.json: risk flags, then project overrides, then rules top-down."""
    features = classify(request, policy)
    tiers = policy["tiers"]
    decision = {
        "request_id": request.get("request_id") or f"req_{uuid.uuid4().hex[:12]}",
        "features": features,
        "batch": False,
        "workflow": None,
        "alerts": [],
    }

    overrides = policy.get("project_overrides", {}).get(features["project"] or "", {})
    if features["project"] and not _listed(features["project"], policy):
        decision["alerts"].append(f"unknown_project:{features['project']!r}")
        _log_private(decision, f"no table lists the project {features['project']!r}: give it a "
                               "daily ceiling in memory/policy_seed.json")
    if not features["project"]:
        decision["alerts"].append("no_project")  # so no daily ceiling holds for it
    resolved = None
    if features["task_type"] in overrides:
        resolved = _resolve_override(overrides[features["task_type"]])
        decision.update(batch=resolved["batch"], workflow=resolved["workflow"])

    # 1. Risk flags, before any project rule. They raise the tier and leave the project's
    #    batch and workflow alone. A project limited to escalation_only is not an exception:
    #    being forced up by policy is an escalation, and is logged as one.
    flag_rules = [(r["match"]["risk_flags"], r) for r in policy["rules"]
                  if r.get("match", {}).get("risk_flags") is not None]
    known = {f for flags, _ in flag_rules for f in flags}
    unknown = [f for f in features["risk_flags"] if f not in known]
    if unknown:
        decision["alerts"].append(f"unknown_risk_flags:{unknown}")
        _log_private(decision, f"risk flags no rule knows, so they changed nothing: {unknown}")
    for flags, rule in flag_rules:
        if any(f in features["risk_flags"] for f in flags):
            decision.update(tier=rule["route"], escalation_trigger="policy",
                            route_reason=f"rule:risk_flags:{flags}")
            return _finish(decision, policy, request)

    # 2. Project overrides. escalation_only entries gate top-tier access; they are not routes.
    if resolved and resolved["tier"] in tiers:
        decision.update(tier=resolved["tier"],
                        route_reason=f"project_override:{features['project']}/{features['task_type']}")
        return _finish(decision, policy, request)

    # 3. The other rules, top-down; first match wins.
    for rule in policy["rules"]:
        match = rule.get("match", {})
        if match.get("risk_flags") is not None:
            continue
        types = match.get("task_type")
        if types is not None:
            if features["task_type"] in types:
                req_files = match.get("requires_files")
                if req_files is not None and request.get("requires_files", False) != req_files:
                    continue
                decision.update(tier=rule["route"], route_reason=f"rule:task_type:{features['task_type']}")
                return _finish(decision, policy, request)
            continue
        decision.update(tier=rule["route"], route_reason="rule:default")
        return _finish(decision, policy, request)

    decision.update(tier="sonnet", route_reason="fallback:hardcoded_default")
    return _finish(decision, policy, request)


def _finish(decision, policy, request):
    features = decision["features"]
    overrides = policy.get("project_overrides", {}).get(features["project"] or "", {})
    if (decision["tier"] == "top" and overrides.get("top_tier_access") == "escalation_only"
            and "escalation_trigger" not in decision):
        fired = check_escalation(request.get("signals"), policy)
        if fired:
            decision["escalation_trigger"] = fired[0]
        else:  # one tier down: the tier that escalation starts from (escalation.from_opus_to_top)
            decision.update(tier="opus", route_reason=f"escalation_only:{decision['route_reason']}")
            decision["alerts"].append("escalation_only:top_tier_not_allowed,used_opus")
    tier = policy["tiers"][decision["tier"]]
    decision["model"] = tier["model"]
    decision["max_tokens_cap"] = tier.get("max_tokens_cap", DEFAULT_MAX_TOKENS)
    if decision["tier"] == "top":
        share = top_tier_share()
        if share is not None and share > 0.15:
            decision["alerts"].append(f"budget_guard:top_tier_share={share:.2f}>0.15")
    if not features["interactive"] and not decision["batch"]:
        decision["alerts"].append("budget_guard:non_interactive_consider_batch")
    return decision


def check_escalation(signals, policy):
    """Opus→top escalation triggers per routing/model_tree.json#escalation.

    signals: {confidence?, iterations?, conflicting_runs?, constraint_conflict?}
    Returns the list of canonical trigger names that fired. Signals we can't read fire none.
    """
    fired = []
    signals = signals if isinstance(signals, dict) else {}
    numbers = {k: v for k, v in signals.items() if isinstance(v, (int, float))}
    if numbers.get("confidence", 1) < 0.6:
        fired.append("self_reported_confidence")
    if numbers.get("iterations", 0) >= 3:
        fired.append("iterations_without_convergence")
    if numbers.get("conflicting_runs", 0) >= 2:
        fired.append("conflicting_outputs_across_runs")
    if signals.get("constraint_conflict"):
        fired.append("constraint_conflict_detected")
    return fired


def build_payload(decision, request):
    """Assemble the Messages API body with per-tier thinking/effort config."""
    asked, cap = int(request.get("max_tokens") or 0), decision["max_tokens_cap"]
    if asked > cap:
        decision["alerts"].append(f"max_tokens_cut:{asked}->{cap},to_allow_more_raise_max_tokens_cap"
                                  f"_of_{decision['tier']}_in_model_tree.json")
    payload = {
        "model": decision["model"],
        "max_tokens": min(asked or DEFAULT_MAX_TOKENS, cap),
        "messages": [{"role": "user", "content": request.get("prompt", "")}],
    }
    if request.get("system"):
        # Cache-friendly: the stable prefix goes in system with a cache marker
        # (brain-stack/cache/cache_key_schema.md). Callers pass the assembled
        # prefix; the variable suffix is the user message.
        payload["system"] = [{"type": "text", "text": request["system"],
                              "cache_control": {"type": "ephemeral"}}]
    tier = decision["tier"]
    if tier in ("opus", "sonnet"):
        payload["thinking"] = {"type": "adaptive"}
        payload["output_config"] = {"effort": "high"}
    elif tier == "top":
        # Fable 5: thinking always on — omit the param; effort controls depth.
        payload["output_config"] = {"effort": "high"}
        payload["fallbacks"] = [{"model": "claude-opus-4-8"}]
    return payload


class CallerError(RuntimeError):
    """A failure whose text we wrote ourselves, so it is safe to show the caller."""
    own_text = True  # orchestration/task_graph.py shows the text of such an error only


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """urllib would repeat the headers, the API key among them, to wherever a redirect points."""

    def redirect_request(self, *args, **kwargs):
        return None  # the redirect then comes back as an HTTPError


_open = urllib.request.build_opener(_NoRedirects).open


def _retryable(error):
    """Whether an HTTPError is worth another try, by the rules on Anthropic's error page."""
    advice = error.headers.get("x-should-retry")
    return advice == "true" if advice in ("true", "false") else error.code in (408, 409, 429) or error.code >= 500


def call_model(decision, request, api_key=None, max_retries=2):
    """POST /v1/messages via stdlib urllib, with retry: see _retryable().

    Leaves in the decision how many `tries` it took, and as `unknown_tokens` the max_tokens of
    every try that was sent, may have been charged and came back without saying what it cost.
    """
    if request.get("dry_run"):
        return {"dry_run": True, "payload": build_payload(decision, request)}
    api_key = (api_key or os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if not api_key:
        raise CallerError("ANTHROPIC_API_KEY not set (use dry_run for offline routing)")
    if not (api_key.isascii() and api_key.isprintable()):
        raise CallerError("ANTHROPIC_API_KEY holds a character that can't be in a key")
    payload = build_payload(decision, request)
    headers = {"Content-Type": "application/json", "x-api-key": api_key,
               "anthropic-version": API_VERSION}
    if decision["tier"] == "top":
        headers["anthropic-beta"] = FALLBACK_BETA
    body = json.dumps(payload).encode()
    ends, unknown = time.monotonic() + RETRY_SECONDS, 0
    for attempt in range(max_retries + 1):
        # This try counts as charged until something shows that it wasn't, or what it cost.
        decision.update(tries=attempt + 1, unknown_tokens=unknown + payload["max_tokens"])
        req = urllib.request.Request(API_URL, data=body, headers=headers, method="POST")
        try:
            with _open(req, timeout=600) as resp:
                response = json.loads(resp.read())
            if _says_cost(response):
                decision["unknown_tokens"] = unknown
            return response
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 or e.code == 529:  # the API refused it, or was too busy to start
                decision["unknown_tokens"] = unknown
            _log_private(decision, f"HTTP {e.code}: {e.read().decode(errors='replace')}")
            cause, error = e, CallerError(f"the model API answered HTTP {e.code}" + (
                ", a redirect; the gateway follows none, because it would pass the API key on"
                if 300 <= e.code < 400 else ""))
            wait = _retry_after(e.headers.get("retry-after"), attempt) if _retryable(e) else math.inf
        except urllib.error.URLError as e:  # it never went out whole; what fails later is no URLError
            decision["unknown_tokens"] = unknown
            cause, error, wait = e, RuntimeError(f"connection error: {e.reason}"), 2 ** (attempt + 1)
        if attempt == max_retries or time.monotonic() + wait > ends:
            raise error from cause
        unknown = decision["unknown_tokens"]
        time.sleep(wait)
        if time.monotonic() > ends:  # the machine slept, or was too busy to wake us in time
            raise error from cause


def _retry_after(header, attempt):
    """Seconds to wait. Retry-After is delta-seconds or an HTTP-date, and counts up to
    RETRY_AFTER_MAX. One that is missing, in the past or no real number gives our own backoff."""
    backoff = 2 ** (attempt + 1)
    if not header:
        return backoff
    try:
        wait = float(header)
    except ValueError:
        try:
            wait = (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return backoff
    return min(wait, RETRY_AFTER_MAX) if 0 <= wait < math.inf else backoff  # NaN fails this too


def _block_text(content):
    """The text in a list of content blocks. Whatever isn't a text block is skipped."""
    return "".join(b["text"] for b in (content if isinstance(content, list) else [])
                   if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))


def extract_text(response):
    """Read the answer defensively: check stop_reason before content. None for an error."""
    if not isinstance(response, dict):
        return ""
    if "error" in response:
        return None
    if response.get("stop_reason") == "refusal":
        details = response.get("stop_details")
        return f"[refused: category={details.get('category') if isinstance(details, dict) else None}]"
    return _block_text(response.get("content"))


def write_telemetry(record, path=None):
    path = Path(path or TELEMETRY_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, separators=(",", ":")) + "\n"
    # Lock + a single write() keeps concurrent appends from interleaving.
    with _TELEMETRY_LOCK:
        # A new log is for its owner alone; one that is there keeps the mode it has.
        with open(path, "ab+", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
            if f.tell():  # a full disk can cut a line short: don't write onto the end of it
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    line = "\n" + line
            f.write(line.encode())


def _is_count(n):
    """Whether n can be a number of tokens. One past a trillion is a broken line or answer, and adding
    it up would spoil the day's total or raise. NaN is none either."""
    return type(n) in (int, float) and 0 <= n <= 10 ** 12


def _count(usage, name):
    """One token count from the API's usage, where 100.0 is one too; None if it isn't a count."""
    n = usage.get(name) if isinstance(usage, dict) else None
    return int(n) if _is_count(n) and n % 1 == 0 else None


def _tokens(usage):
    """The four token counts of one attempt, 0 for one the API didn't give. Its input_tokens leaves
    out the input it wrote to or read from the cache."""
    return {"in": _count(usage, "input_tokens") or 0, "out": _count(usage, "output_tokens") or 0,
            "cached": _count(usage, "cache_read_input_tokens") or 0,
            "cache_written": _count(usage, "cache_creation_input_tokens") or 0}


def _earlier(usage):
    """The attempts before the one that answered: a model that declined, before its fallback. The
    API lists every attempt in usage.iterations, in order; its own counts are the last one's."""
    attempts = usage.get("iterations") if isinstance(usage, dict) else None
    return attempts[:-1] if isinstance(attempts, list) else []


def _other_attempts(usage):
    return [{"model": a["model"] if isinstance(a.get("model"), str) else None, **_tokens(a)}
            for a in _earlier(usage) if isinstance(a, dict)]


def _says_cost(response):
    """Whether the answer gives the input and output of every attempt. The cache counts may be missing."""
    usage = response.get("usage") if isinstance(response, dict) else None
    return all(isinstance(u, dict) and any(_tokens(u).values()) and None not in (
        _count(u, "input_tokens"), _count(u, "output_tokens"),
        *(_count(u, name) for name in ("cache_read_input_tokens", "cache_creation_input_tokens")
          if u.get(name) is not None)) for u in [usage, *_earlier(usage)])


def model_call_record(decision, request, response, latency_ms, outcome="ok",
                      escalation_trigger=None, guardrail_flags=("not_checked",)):
    """One record per model call — observability/telemetry_spec.md schema."""
    usage = response.get("usage") if isinstance(response, dict) else None
    tokens = _tokens(usage)
    answered = response.get("model") if isinstance(response, dict) else None
    tries, unknown = decision.get("tries", 1), decision.get("unknown_tokens", 0)
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "record": "model_call",
        "request_id": decision["request_id"],
        "session_id": request.get("session_id"),
        "task_id": request.get("task_id"),
        "node_id": request.get("node_id"),
        "project": decision["features"]["project"],
        "tier": decision["tier"],
        "model": decision["model"],  # the one asked for; a fallback can answer in its place
        "model_answered": answered if isinstance(answered, str) else None,
        "route_reason": decision["route_reason"],
        "escalated": escalation_trigger is not None,
        "escalation_trigger": escalation_trigger,
        "tools_used": [],
        "tokens": tokens,
        "other_attempts": _other_attempts(usage),
        "cache_hit": tokens["cached"] > 0,
        "batch": False,  # how it was sent: call_model() has no Batch API path yet
        "batch_requested": decision["batch"],
        "latency_ms": latency_ms,
        **({"tries": tries} if tries > 1 else {}),
        "cost_unknown": unknown > 0,
        "unknown_tokens": unknown,
        # null until later phases compute them (spec: telemetry_spec.md).
        "cost_usd": None,
        "confidence": None,
        "guardrail_flags": list(guardrail_flags),
        "outcome": outcome,
        "dry_run": bool(request.get("dry_run")),  # a practice run: no count or alert includes it
    }


def gate_record(request_id, principal, kind, action, decision_str,
                reversibility="n/a", result="n/a", dry_run=False):
    """Gate/action event — the audit-trail record for non-model-call moments."""
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "record": "gate",
        "request_id": request_id,
        "session_id": None,
        "principal": principal,
        "kind": kind,
        "action": action,
        "reversibility": reversibility,
        "decision": decision_str,
        "result": result,
        "dry_run": dry_run,
    }


def _log_line(line):
    """One line of the log, as observability/dashboard.py reads it too: a broken byte spoils its own
    character and not the record, and a byte order mark is skipped. ValueError if it isn't JSON, or
    is nested too deep to read."""
    try:
        return json.loads(line.decode("utf-8-sig", "replace"))
    except RecursionError:
        raise ValueError("nested too deep") from None


def top_tier_share(path=None):
    """Fraction of logged model calls routed to the top tier, dry runs left out; None if there are none.

    Cached by (mtime, size): a health-probe storm or a burst of top-tier
    routes re-reads the JSONL only when it has actually changed since the last
    scan, keeping this O(1) between writes instead of O(n) per call.
    """
    path = Path(path or TELEMETRY_PATH)
    try:
        f = open(path, "rb")
    except OSError:  # only an alert hangs on this, so a log that can't be read stops no work here
        return None
    with f:
        stat = os.fstat(f.fileno())
        key = str(path)
        cached = _SHARE_CACHE.get(key)
        signature = (stat.st_mtime_ns, stat.st_size)
        if cached and cached[0] == signature:
            return cached[1]
        total = top = 0
        for line in f:
            try:
                rec = _log_line(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("record") != "model_call" or rec.get("dry_run"):
                continue
            total += 1
            top += rec.get("tier") == "top"
    share = (top / total) if total else None
    _SHARE_CACHE[key] = (signature, share)
    return share


def call_tokens(rec):
    """Tokens one model_call record counts toward a daily ceiling: all input, cached or not, and
    output, of every attempt, and the max_tokens of a try whose cost is unknown. ValueError if one
    of them isn't a count."""
    counts = [rec.get("unknown_tokens") or 0] + [
        tokens.get(kind) or 0 for tokens in (rec.get("tokens") or {}, *(rec.get("other_attempts") or ()))
        for kind in ("in", "out", "cached", "cache_written")]
    if not all(map(_is_count, counts)):
        raise ValueError("a token count that is none")
    return sum(counts)


def tokens_used_today(project, path=None):
    """Tokens the log shows for the project since 00:00 UTC. OSError if it can't be read.

    The first call of a day or a process reads the whole log, every later one only what was
    added. A log that was replaced or cut is counted afresh.
    """
    path = Path(path or TELEMETRY_PATH)
    day = datetime.now(timezone.utc).date().isoformat()
    with _TELEMETRY_LOCK:
        try:
            log = open(path, "rb")
        except FileNotFoundError:
            return 0  # nothing logged yet
        with log:
            stat = os.fstat(log.fileno())
            version = (day, stat.st_dev, stat.st_ino)
            seen, offset, used = _USE_CACHE.get(str(path), (None, 0, None))
            if seen != version or stat.st_size < offset:
                offset, used = 0, Counter()
            log.seek(offset)
            for line in log:
                if not line.endswith(b"\n"):
                    break  # another program is still writing it
                offset += len(line)
                try:
                    rec = _log_line(line)
                    if rec["record"] == "model_call" and rec["ts"][:10] == day and not rec.get("dry_run"):
                        used[project_key(rec["project"])] += call_tokens(rec)
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue  # a broken line, or one that isn't a record
            _USE_CACHE[str(path)] = (version, offset, used)
    return used[project_key(project)]


def _log_private(decision, text):
    """Details for whoever runs the gateway (stderr). Never sent to a caller.

    The caller chooses the request id, and /route needs no token, so it is cut and repr'd:
    it can't start a new line, steer a terminal or fill the log.
    """
    request_id = str(decision["request_id"])
    key = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if key:  # before any cut, which could leave half a key
        request_id, text = request_id.replace(key, "[key]"), text.replace(key, "[key]")
    line = f"gateway: {repr(request_id[:80])[:100]}: {text}"  # repr can make one character ten
    try:
        if sys.stderr:
            print(line[:500], file=sys.stderr)
    except OSError:
        pass  # a full log must not lose the answer or its telemetry


def _log_gate(record):
    """Write a gate record for anything but a clean content check; that is the call's "none" flag."""
    if record["kind"] in ("content_filter", "injection_screen") and record["decision"] in ("clean", "allowed"):
        return
    try:
        write_telemetry(record)
    except Exception as e:  # noqa: BLE001 — the decision stands, logged or not
        _log_private(record, f"{record['kind']} {record['decision']}, but the log can't be written: {str(e)!r}")


def _guardrails():
    """The process's one Guardrails. Loaded on first use, because that module imports this one."""
    global _GUARD
    with _GUARD_LOCK:
        if _GUARD is None:
            import guardrails
            _GUARD = guardrails.Guardrails(sink=_log_gate)
        return _GUARD


def _texts(value):
    """Every string in a prompt or an answer, which may be text or a list of blocks."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = value.values()
    return [t for v in value for t in _texts(v)] if hasattr(value, "__iter__") else []


def _check(decision, where, *content):
    """Run the content filter and the injection screen. Returns the call's guardrail_flags."""
    request_id, dry_run = decision["request_id"], decision["dry_run"]
    flags = []
    try:
        # Blocks are also read joined, as extract_text() joins them for the caller.
        text = "\n".join(_texts(content) + [_block_text(c) for c in content])
        guard = _guardrails()
        if not guard.content_filter(request_id, text, dry_run=dry_run)["allowed"]:
            flags.append("content_filter")
        if not guard.screen_tool_output(request_id, text, source=where, dry_run=dry_run)["clean"]:
            flags.append("injection_suspected")
            decision["alerts"].append(f"injection_suspected:{where}")
    except Exception as e:  # noqa: BLE001 — whatever broke, the check did not run
        _log_private(decision, f"the guardrails could not check the {where}: {type(e).__name__} {str(e)!r}")
        decision["alerts"].append(f"guardrails_not_run:{where}")
        flags.append("not_checked")  # what was found before it broke still counts
    return flags


def _over_ceiling(decision):
    """Why this project may not spend more today, or None if it may."""
    project = decision["features"]["project"]
    if not project:
        return None
    try:
        ceiling = _guardrails().policy.daily_ceiling(project)
        if ceiling is None:
            return None
        used = (tokens_used_today(project)
                + _UNLOGGED[datetime.now(timezone.utc).date().isoformat(), project])
    except ValueError as e:
        _log_private(decision, str(e))
        why = ("its daily token ceiling can't be read from the policy store; "
               "the gateway's own log has the details")
    except OSError as e:
        _log_private(decision, f"the telemetry log can't be read: {type(e).__name__} {str(e)!r}")
        why = ("its daily token ceiling can't be checked, because the telemetry log "
               "can't be read; the gateway's own log has the details")
    else:
        if used < ceiling:
            return None
        why = (f"it has used {used} tokens today and its daily ceiling is {ceiling}; "
               f"the count starts again at 00:00 UTC")
    return f"nothing was sent for project {project!r}: {why}"


def _refuse(decision, kind, why):
    """Log a request that is not sent, and answer it."""
    _log_gate(gate_record(decision["request_id"], "gateway", kind,
                          f"model_call:{decision['features']['project']}", "denied",
                          dry_run=decision["dry_run"]))
    return decision, {"error": why}


def complete(request, policy):
    """Route → check → call model → check → write telemetry. Returns (decision, response).

    Writes one `model_call` record for every call it makes or tries (a dry_run logs one too,
    marked `dry_run` and left out of every count). A request the checks refuse is never sent: it
    gets a `gate` record instead, and {"error": ...} as its response.
    Route-only callers use `route()` directly and write nothing, so
    exploration traffic doesn't pollute top_tier_share / budget metrics.
    """
    decision = route(request, policy)
    decision["dry_run"] = bool(request.get("dry_run"))
    flags = _check(decision, "input", request.get("system"), request.get("prompt"))
    if "not_checked" in flags:
        return _refuse(decision, "guardrails_not_run", "the guardrails could not run, so nothing was "
                                                       "sent; the gateway's own log has the details")
    if "content_filter" in flags:
        return decision, {"error": "the content filter refused this input, so nothing was sent"}
    over = None if request.get("dry_run") else _over_ceiling(decision)
    if over:
        return _refuse(decision, "budget_ceiling", over)
    asked = request.get("max_tokens")  # 16000.0 is a whole number too
    if asked is not None and (type(asked) not in (int, float) or asked < 1 or asked % 1):
        return _refuse(decision, "max_tokens", "max_tokens must be a whole number above 0; nothing was sent")
    if decision["batch"]:
        decision["alerts"].append("budget_guard:batch_not_built,goes_as_a_full_price_call")
    start = time.monotonic()
    outcome = "ok"
    try:
        response = call_model(decision, request)
    except Exception as e:  # noqa: BLE001 — any failure is logged as outcome=failed
        outcome = "failed"
        if isinstance(e, CallerError):
            response = {"error": str(e)}
        else:  # library errors can quote what they were given, the API key included
            _log_private(decision, repr(e))
            response = {"error": "model call failed; the gateway's own log has the details"}
    latency_ms = int((time.monotonic() - start) * 1000)
    unknown = decision.get("unknown_tokens")
    if unknown:
        decision["alerts"].append("cost_unknown:may_have_been_charged,asking_again_can_cost_twice")
        _log_private(decision, f"the API didn't say what this call cost; {unknown} tokens count toward "
                               "the daily ceiling for it")
        if outcome == "failed":
            response["error"] += "; it may have been paid for, and asking again can cost twice"
    record = model_call_record(decision, request, response, latency_ms, outcome,
                               decision.get("escalation_trigger"))
    if outcome == "ok" and not request.get("dry_run"):
        found = _check(decision, "output",
                       response.get("content") if isinstance(response, dict) else response)
        if "content_filter" in found:
            response = {"error": "the content filter withheld the answer; the call was made and paid for"}
        flags += [f for f in found if f not in flags]
    record["guardrail_flags"] = flags or ["none"]
    try:
        write_telemetry(record)
    except Exception as e:  # noqa: BLE001 — whatever broke, the answer may be paid for
        with _TELEMETRY_LOCK:
            _UNLOGGED[record["ts"][:10], record["project"]] += call_tokens(record)
        _log_private(decision, f"the call is not in the telemetry log ({call_tokens(record)} tokens): "
                               f"{type(e).__name__} {str(e)!r}")
    return decision, response


LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1)(?::\d+)?", re.I)
LOCAL_ORIGIN = re.compile(r"https?://(?:localhost|127\.0\.0\.1)(?::\d+)?", re.I)


class _RequestReader(io.RawIOBase):
    """A caller's socket, read for READ_SECONDS in all: a byte now and then buys no more time."""

    def __init__(self, sock):
        self.sock, self.ends = sock, time.monotonic() + READ_SECONDS

    def readable(self):
        return True

    def readinto(self, buffer):
        left = self.ends - time.monotonic()
        if left <= 0:
            raise socket.timeout("the request took too long")
        self.sock.settimeout(left)
        return self.sock.recv_into(buffer)


class Handler(BaseHTTPRequestHandler):
    policy = None

    def setup(self):  # one connection is one request here: the server speaks HTTP/1.0
        super().setup()
        self.rfile = io.BufferedReader(_RequestReader(self.connection))

    def _reply(self, code, obj):
        try:
            body = json.dumps(obj, indent=2).encode()
        except RecursionError:  # the API's answer is nested too deep to write; its text is not
            body = json.dumps({**obj, "response": {"error": "nested too deep to pass on"}}, indent=2).encode()
        self.connection.settimeout(READ_SECONDS)  # the reply's own, however long the model took
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError as e:  # the caller hung up or stopped reading, so there is no one to tell
            if obj.get("text") is not None and not obj["decision"]["dry_run"]:
                _log_private(obj["decision"], f"the answer was paid for but not delivered: {type(e).__name__} {str(e)!r}")

    def _refused(self, needs_token=False):
        """Answer and return True if this request may not go on.

        Loopback keeps other machines out, not web pages or other programs here. A page
        always sends Origin on a POST, and Host names the site it was loaded from.
        """
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        if host is not None and not LOCAL_HOST.fullmatch(host):
            self._reply(403, {"error": "unknown Host"})
        elif origin is not None and not LOCAL_ORIGIN.fullmatch(origin):
            self._reply(403, {"error": "requests from other sites are refused"})
        elif needs_token:
            token = (os.environ.get("ELI_GATEWAY_TOKEN") or "").strip()
            sent = self.headers.get("Authorization", "")
            if not token:
                self._reply(503, {"error": "set ELI_GATEWAY_TOKEN to turn /complete on"})
            elif not hmac.compare_digest(sent.encode(), f"Bearer {token}".encode()):
                self._reply(401, {"error": "missing or wrong token"})
            else:
                return False
        else:
            return False
        return True

    def do_GET(self):
        if self._refused():
            return
        if self.path == "/healthz":
            self._reply(200, {"ok": True, "policy_version": self.policy.get("version"),
                              "top_tier_share": top_tier_share()})
        else:
            self._reply(404, {"error": "unknown path"})

    def do_POST(self):
        if self.headers.get("Transfer-Encoding") is not None:
            self._reply(411, {"error": "send the body whole, with a Content-Length and no Transfer-Encoding"})
            with contextlib.suppress(OSError):  # a caller that is still sending may miss a reply that ends in a reset
                self.connection.shutdown(socket.SHUT_WR)
                while self.rfile.read(65536):
                    pass
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length < 0:
                raise ValueError("negative")
        except ValueError:
            self._reply(400, {"error": "invalid Content-Length"})
            return
        if length > MAX_BODY_BYTES:
            self._reply(413, {"error": f"request body exceeds {MAX_BODY_BYTES} bytes"})
            return
        try:
            body = self.rfile.read(length)  # read first, or the client may miss the refusal
        except socket.timeout:
            self._reply(408, {"error": f"the request did not arrive in {READ_SECONDS} seconds"})
            return
        except ConnectionError:
            body = b""
        if len(body) < length:  # the caller hung up: what came may be valid JSON all the same
            self._reply(400, {"error": "the body ended before its Content-Length"})
            return
        if self._refused(needs_token=self.path == "/complete"):
            return
        try:
            self._reply(*self._answer(body))
        except CallerError as e:
            self._reply(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001 — whatever broke, the caller gets an answer
            _log_private({"request_id": None}, f"{self.path[:80]!r} failed: {type(e).__name__} {str(e)!r}")
            self._reply(500, {"error": "the gateway could not handle this request; "
                                       "its own log has the details"})

    def _answer(self, body):
        """The status and the JSON for a POST that may go on."""
        try:
            request = json.loads(body or b"{}")
        except (ValueError, RecursionError):
            raise CallerError("invalid JSON") from None
        if self.path == "/route":
            decision = route(request, self.policy)  # route-only: no telemetry
            if request.get("signals"):
                decision["escalation_triggers"] = check_escalation(request["signals"], self.policy)
            return 200, decision
        if self.path == "/complete":
            decision, response = complete(request, self.policy)
            return 200, {"decision": decision, "response": response, "text": extract_text(response)}
        return 404, {"error": "unknown path"}

    def log_message(self, fmt, *args):
        pass  # telemetry JSONL is the log of record


class Server(ThreadingHTTPServer):
    request_queue_size = 128  # callers that may wait to be let in; the default is 5


def main(argv):
    policy = load_policy()
    if len(argv) >= 2 and argv[1] == "serve":
        port = 8484
        if "--port" in argv:
            idx = argv.index("--port")
            if idx + 1 >= len(argv):
                print("error: --port requires a value")
                return 1
            port = int(argv[idx + 1])
        Handler.policy = policy
        server = Server(("127.0.0.1", port), Handler)
        print(f"eli-os gateway on http://127.0.0.1:{port}  (policy v{policy.get('version')})")
        server.serve_forever()
    elif len(argv) >= 3 and argv[1] == "route":
        # Routing decision only — no model call, no telemetry.
        request = json.loads(argv[2])
        decision = route(request, policy)
        if request.get("signals"):
            decision["escalation_triggers"] = check_escalation(request["signals"], policy)
        print(json.dumps({"decision": decision}, indent=2))
    elif len(argv) >= 3 and argv[1] == "complete":
        request = json.loads(argv[2])
        decision, response = complete(request, policy)
        print(json.dumps({"decision": decision, "response": response,
                          "text": extract_text(response)},
                         indent=2))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    if sys.stdout:
        sys.stdout.reconfigure(errors="backslashreplace")  # a console without the character shows its code
    sys.exit(main(sys.argv))
