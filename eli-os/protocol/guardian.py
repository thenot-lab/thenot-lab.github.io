#!/usr/bin/env python3
"""Eli Guardian pipeline — Phase 4 (roadmap: eli-os/plans/roadmap.md).

Wires the Eli Protocol (eli-os/protocol/eli_protocol.md) into the Guardian scan
flow over the Phase 3 task graph:

    scan (no LLM) -> triage+dedup (haiku) -> STRIDE (sonnet)
                  -> semantic analysis (opus) -> contested verdict (top, cond.)
                  -> assemble report (sonnet)

Output is the brain-stack `net_sec_hardening` schema, less the fields a scan can't fill
(attacker_profile, home_executable, control_tradeoffs). Every finding carries
evidence (file:line + rule); every remediation is tagged with its protocol
phase and the report's coverage spans prevent/detect/respond/recover. The
structural pipeline runs fully offline (stdlib only); pass a gateway-backed
`model_fn` to have the tier models add notes at each stage (see _ask_model).
"""

import copy
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "orchestration"))
import task_graph  # noqa: E402
from task_graph import guardian_graph  # noqa: E402

PLAYBOOK_DIR = HERE / "playbooks"

# Zero-dependency scanner rules. Each: id, regex, stride, threat, base confidence.
# `contested` marks patterns the scanner can't resolve alone (often a false
# positive) — these drive the top-tier escalation.
# `shows` is the evidence text, filled with the regex's first group. The line
# itself is never copied: any line can hold a secret, whichever rule it matches.
# So a name is shown from its keyword on: what stands before it can be a secret too.
# Each regex must stay linear on a hostile line: no unbounded run may cross a
# place where the same regex could start again. `then` is looked for after it.
RULES = [
    {"id": "code-eval", "re": r"\b(eval|exec)\s*\(", "shows": "{}(...)", "stride": "E",
     "threat": "Arbitrary code execution via eval/exec", "confidence": 0.85},
    {"id": "shell-true",
     "re": r"(subprocess)\.[a-z_]+\((?:(?!subprocess\.[a-z_]+\()[^)])*shell\s*=\s*True",
     "shows": "{}.*(... shell=True)", "stride": "E",
     "threat": "Command injection via shell=True", "confidence": 0.8},
    {"id": "pickle-loads", "re": r"(pickle\.loads?)\s*\(", "shows": "{}(...)", "stride": "T",
     "threat": "Untrusted deserialization (pickle)", "confidence": 0.75},
    {"id": "weak-hash", "re": r"(hashlib\.(?:md5|sha1))\s*\(", "shows": "{}(...)", "stride": "I",
     "threat": "Weak hash for security-sensitive data", "confidence": 0.55,
     "contested": True},
    {"id": "hardcoded-secret",
     "re": r"(?i)(password|secret|api_key|token)(?=\s*=\s*['\"][^'\"]{6,}['\"])",
     "shows": "{} = ***", "stride": "I",
     "threat": "Hardcoded credential", "confidence": 0.7},
    {"id": "sql-fstring", "re": r"(?i)(select|insert|update|delete)\b",
     "then": r"(?i)\{[a-z_]+\}", "shows": "{} ... {{name}}", "stride": "T",
     "threat": "SQL injection via string interpolation", "confidence": 0.65},
    {"id": "tls-verify-off", "re": r"(verify)\s*=\s*False", "shows": "{}=False", "stride": "S",
     "threat": "TLS verification disabled (MITM)", "confidence": 0.7},
]


class GuardianError(Exception):
    """No report could be made. Its text is our own, so it is safe to print."""


# --------------------------------------------------------------------------- #
# Phase 0 — scan (no LLM)
# --------------------------------------------------------------------------- #
# Directories that never hold reviewable project source, and would only add
# noise (vendored deps, VCS internals, caches) if scanned.
SKIP_DIRS = {".git", "__pycache__", "venv", ".venv", "env", "node_modules"}


# A longer line is cut here, and the cut is counted as skipped.
MAX_LINE = 10_000


def _python_files(target, skipped):
    """The .py files under target, sorted; what is passed over goes in `skipped`."""
    root, paths = os.path.realpath(target), []

    def unreadable(_error):
        skipped["folders that can't be read"] += 1

    def leads_outside(path):
        return not Path(os.path.realpath(path)).is_relative_to(root)

    for folder, dirs, files in os.walk(target, onerror=unreadable):
        for name in list(dirs):
            if name in SKIP_DIRS:
                kind = "folders never scanned (.git, venv, ...)"
            elif leads_outside(Path(folder, name)):
                kind = "links leading outside"
            elif os.path.islink(Path(folder, name)):
                kind = "links to folders, not followed"
            else:
                continue
            skipped[kind] += 1
            dirs.remove(name)
        for name in files:
            path = Path(folder, name)
            if leads_outside(path):
                skipped["links leading outside"] += 1
            elif not name.lower().endswith(".py"):
                skipped["files that are not .py"] += 1
            elif name.startswith("test_"):
                skipped["test files"] += 1
            elif not os.path.isfile(path):  # a pipe would hang the read
                skipped["files that can't be read"] += 1
            else:
                paths.append(path)
    return sorted(paths)


def scan(target_dir):
    """Walk .py files, apply rules, emit raw findings with file:line evidence.
    Returns (findings, coverage): coverage says how much was read and what was
    skipped, by kind. Raises GuardianError when there was nothing to read, so
    that never passes for a clean scan.
    Skips noise directories and `test_*.py` fixtures — the latter plant
    deliberate vulnerabilities the line scanner can't tell from live code, so
    scanning them (e.g. the no-arg default target) self-reports false hits."""
    if not os.path.isdir(target_dir):
        raise GuardianError(f"{str(target_dir)!r} is not a folder, so nothing was scanned")
    target = Path(target_dir)
    findings, skipped, files_read, lines_read = [], Counter(), 0, 0
    for path in _python_files(target, skipped):
        try:
            text = path.read_bytes().decode("utf-8", "replace")
        except OSError:
            skipped["files that can't be read"] += 1
            continue
        if "\0" in text:  # UTF-16 or binary: no rule could match, so it would look clean
            skipped["files that are not plain text"] += 1
            continue
        # Only "\n" ends a line, as in grep and git: a form feed or a U+2028 shifts no number.
        lines = [line.removesuffix("\r") for line in text.split("\n")]
        if not lines[-1]:
            lines.pop()  # the end of the last line, not a line of its own
        files_read += 1
        lines_read += len(lines)
        rel = path.relative_to(target)
        for lineno, line in enumerate(lines, 1):
            if len(line) > MAX_LINE:
                skipped[f"ends of lines over {MAX_LINE} characters"] += 1
                line = line[:MAX_LINE]
            for rule in RULES:
                found = list(re.finditer(rule["re"], line))
                if "then" in rule:
                    found = [m for m in found[:1] if re.search(rule["then"], line[m.end():])]
                if not found:
                    continue
                shown = ", ".join(dict.fromkeys(rule["shows"].format(m.group(1)) for m in found))
                if len(found) > 1:
                    shown = f"{len(found)} found: {shown}"
                findings.append({
                    "id": f"{rule['id']}:{rel}:{lineno}",
                    "rule": rule["id"],
                    "file": str(rel),
                    "line": lineno,
                    "stride": rule["stride"],
                    "threat": rule["threat"],
                    "confidence": rule["confidence"],
                    "contested": rule.get("contested", False),
                    "evidence": f"{rel}:{lineno}: {shown}",
                })
    coverage = {"files_read": files_read, "lines_read": lines_read, "skipped": dict(skipped)}
    if not lines_read:
        raise GuardianError(f"nothing to scan in {str(target_dir)!r}: {_coverage_text(coverage)}")
    return findings, coverage


def _coverage_text(coverage):
    skipped = ", ".join(f"{kind}: {n}" for kind, n in coverage["skipped"].items())
    return (f"read {coverage['files_read']} file(s), {coverage['lines_read']} line(s); "
            f"skipped {skipped or 'nothing'}")


# --------------------------------------------------------------------------- #
# Playbooks — protocol/playbooks/*.json (JSON to stay stdlib; eli_protocol.md
# illustrates them as YAML). Keyed by incident_class; each carries a four-phase
# coverage block.
# --------------------------------------------------------------------------- #
def load_playbooks(directory=PLAYBOOK_DIR):
    books = {}
    for p in sorted(Path(directory).glob("*.json")):
        pb = json.loads(p.read_text(encoding="utf-8"))
        books[pb["incident_class"]] = pb
    return books


# Rule -> incident_class mapping (which playbook a finding remediates through).
RULE_INCIDENT = {
    "code-eval": "code_injection", "shell-true": "code_injection",
    "sql-fstring": "code_injection", "pickle-loads": "code_injection",
    "hardcoded-secret": "credential_exposure", "weak-hash": "credential_exposure",
    "tls-verify-off": "insecure_transport",
}


# --------------------------------------------------------------------------- #
# Pipeline stages (task-graph executors). Each stage passes on a copy of the
# findings; a model_fn, if supplied, adds its notes to them.
# --------------------------------------------------------------------------- #
MAX_NOTE = 2_000  # characters; a longer note is cut, and says so
NEEDS_VERDICT = "needs a verdict"


def _stage(tier, name, source, model_fn, steps):
    def run(results):
        findings = [dict(f) for f in source(results)]
        if model_fn is not None:
            steps.append(_ask_model(model_fn, tier, name, findings))
        return {"findings": findings, "tier": tier,
                "confidence": _min_conf(findings)}
    return run


def _ask_model(model_fn, tier, name, findings):
    """Call model_fn(tier, stage, findings) once and add its notes to the findings. A call can
    cost money, so it isn't repeated here, and with no findings none is made.

    It gets a copy, and replies with a list of
    {"id": a finding's id, "note": text, "confidence": 0 to 1, "verdict":
    "confirmed" or "disputed"}. The last two are optional, and a verdict counts
    only at the verdict stage. Notes stand beside what the scanner found: no
    reply removes a finding, adds one or changes its confidence. Returns what
    the step did, with the findings it left out."""
    notes, ignored, error, status = {}, 0, None, "done"
    if not findings:
        status = "no findings, so no model was asked"
    else:
        try:
            reply = model_fn(tier, name, copy.deepcopy(findings))
            if isinstance(reply, list):
                notes, ignored = _read_notes(reply, findings)
            else:
                status, error = "failed", "the reply was not a list"
        except Exception as e:  # noqa: BLE001 — the scanner's findings stand without the model
            status, error = "failed", _reason(e)
    for f in findings:
        if f["id"] in notes:
            note = {"stage": name, "tier": tier, **notes[f["id"]]}
            f["model_notes"] = f.get("model_notes", []) + [note]
            if "verdict" in note:
                f["verdict"] = note["verdict"]
    # The verdict stage owes an answer only on the findings that wait for one.
    due = [f for f in findings if "verdict" in f] or findings
    return {"stage": name, "tier": tier, "status": status,
            "error": error, "ignored_replies": ignored,
            "not_reviewed": [f["id"] for f in due
                             if f["id"] not in notes or f.get("verdict") == NEEDS_VERDICT]}


def _read_notes(reply, findings):
    """The notes in a reply, by finding id, and how many entries were ignored.
    A finding's first note counts; a later one is ignored, so it overwrites nothing."""
    by_id, notes, ignored = {f["id"]: f for f in findings}, {}, 0
    for entry in reply:
        entry = entry if isinstance(entry, dict) else {}
        fid, text, confidence = (entry.get(k) for k in ("id", "note", "confidence"))
        if not (isinstance(fid, str) and fid in by_id and fid not in notes
                and isinstance(text, str) and text.strip()):
            ignored += 1
            continue
        if len(text) > MAX_NOTE:
            text = f"{text[:MAX_NOTE]} [cut at {MAX_NOTE} characters]"
        note = notes[fid] = {"note": text}
        if type(confidence) in (int, float) and 0 <= confidence <= 1:
            note["suggested_confidence"] = confidence
        if "verdict" in by_id[fid] and entry.get("verdict") in ("confirmed", "disputed"):
            note["verdict"] = entry["verdict"]
    return notes, ignored


def _reason(error):
    """Why a call failed: each error's type and number, back to the first cause.
    Never its text, which can hold a key or the prompt."""
    parts = []
    try:
        while error is not None and len(parts) < 5:
            parts.append(type(error).__name__)
            codes = [getattr(error, a, None) for a in ("code", "status_code", "errno")]
            parts[-1] += "".join([f" {c}" for c in codes if type(c) is int][:1])
            error = error.__cause__ or error.__context__
    except Exception:  # noqa: BLE001 — reading an attribute can fail too
        pass
    return ", caused by ".join(parts)


def _min_conf(findings):
    return min((f["confidence"] for f in findings), default=1.0)


def _contested(f):
    """Needs a top-tier verdict: flagged by its rule, or anyone's confidence is low."""
    suggested = [n.get("suggested_confidence", 1.0) for n in f.get("model_notes", [])]
    return f["contested"] or min([f["confidence"], *suggested]) < 0.6


def _verdict(results):
    # Contested / low-confidence findings wait for the top tier's word: nothing
    # here confirms them by itself.
    return [dict(f, verdict=NEEDS_VERDICT) if _contested(f) else f
            for f in results["n3"]["findings"]]


def escalation_condition(results):
    """n4 runs only when the semantic stage left a contested / low-confidence
    finding — the ~10% top-tier reservation in practice."""
    return any(_contested(f) for f in results["n3"]["findings"])


# --------------------------------------------------------------------------- #
# Phase 4 — assemble the net_sec_hardening report
# --------------------------------------------------------------------------- #
def _assemble(coverage_read, playbooks, steps):
    def run(results):
        # Prefer the verdict stage's findings if it ran; else the semantic stage.
        findings = (results.get("n4") or results["n3"])["findings"]
        left_out = {fid for s in steps for fid in s["not_reviewed"]}
        files = sorted({f["file"] for f in findings})
        threat_model, detection, hardening, playbook_refs = [], [], [], []
        coverage = {"prevent": [], "detect": [], "respond": [], "recover": []}
        for f in findings:
            incident = RULE_INCIDENT.get(f["rule"], "generic")
            pb = playbooks.get(incident) or _generic_playbook(incident, f)
            threat_model.append({
                "asset": f["file"], "stride": f["stride"],
                "threat": f["threat"],
                "evidence": f["evidence"], "confidence": f["confidence"],
                "id": f["id"], **{k: f[k] for k in ("verdict", "model_notes") if k in f},
            })
            for d in pb["detect"]:
                detection.append(dict(d, threat=f["threat"]))
                coverage["detect"].append(f"{f['id']}: {d['signal']}")
            for step in pb["respond"]:
                coverage["respond"].append(f"{f['id']}: {step}")
            for h in pb["harden"]:
                hardening.append({
                    "change": h["change"], "closes": [f["threat"]],
                    "phase": h["phase"],
                    "evidence": f["evidence"],
                })
                coverage[h["phase"]].append(f"{f['id']}: {h['change']}")
            for rec in pb["recover"]:
                coverage["recover"].append(f"{f['id']}: {rec}")
            playbook_refs.append({"incident_class": incident,
                                  "finding": f["id"], "steps": pb["respond"]})
        # Four-phase contract: any empty phase is scoped out with a reason.
        for phase in ("prevent", "detect", "respond", "recover"):
            if not coverage[phase]:
                coverage[phase].append(f"scoped-out: no finding required {phase}")
        return {
            "asset_topology_map": f"{_coverage_text(coverage_read)}. "
                                  f"Findings in: {', '.join(files) or 'none'}",
            "scan_coverage": coverage_read,
            "threat_model": threat_model,
            "detection": detection,
            "isolation": [{"measure": "segment affected host on confirmed RCE",
                          "segments": "quarantine VLAN", "default_policy": "deny"}]
                         if any(f["stride"] == "E" for f in findings) else [],
            "remediation_playbooks": playbook_refs,
            "hardening_baseline": hardening,
            "coverage": coverage,
            "assumptions": ["static scan only; no runtime reachability proof",
                            "looked for, by fixed patterns on single lines only: "
                            f"{'; '.join(r['threat'] for r in RULES)}. Anything else is not reported"],
            "open_questions": [] if findings else [
                f"no findings — confirm scan scope: {_coverage_text(coverage_read)}"],
            # True only once the top tier has ruled on every finding sent to it.
            "escalated": "n4" in results and (
                NEEDS_VERDICT if any(f.get("verdict") == NEEDS_VERDICT for f in findings) else True),
            "contested_findings": [f["id"] for f in results["n3"]["findings"] if _contested(f)],
            # Left out by at least one model step; every finding when no model ran.
            "not_reviewed": [f["id"] for f in findings if not steps or f["id"] in left_out],
            "model_steps": steps,
            "finding_count": len(findings),
        }
    return run


def _generic_playbook(incident, finding):
    """Fallback four-phase coverage when no JSON playbook matches the rule."""
    return {
        "incident_class": incident,
        "detect": [{"signal": f"static scan rule {finding['rule']}",
                    "threshold": ">=1 match", "action": "open ticket"}],
        "respond": [f"review {finding['evidence']} and remove/replace the pattern"],
        "harden": [{"change": f"fix {finding['rule']} at {finding['file']}",
                    "phase": "prevent"},
                   {"change": f"add a lint/CI rule for {finding['rule']}",
                    "phase": "detect"}],
        "recover": [f"verify {finding['file']} no longer matches {finding['rule']}"],
    }


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def run_guardian(target_dir, model_fn=None, playbooks=None):
    """Run the full pipeline; return the net_sec_hardening report + graph log.
    Raises GuardianError when nothing could be scanned or no report was made."""
    raw, coverage = scan(target_dir)
    playbooks = playbooks if playbooks is not None else load_playbooks()
    steps = []  # what each model step did, in order
    execs = {
        "n1": _stage("haiku", "triage", lambda _: raw, model_fn, steps),
        "n2": _stage("sonnet", "stride", lambda r: r["n1"]["findings"], model_fn, steps),
        "n3": _stage("opus", "semantic", lambda r: r["n2"]["findings"], model_fn, steps),
        "n4": _stage("top", "verdict", _verdict, model_fn, steps),
        "n5": _assemble(coverage, playbooks, steps),
    }
    graph = guardian_graph(execs, escalation_condition)
    agg = graph.execute()
    if "n5" not in agg["results"]:
        # The error's type only: its text could hold what the code worked on.
        failed = {nid: re.match(r"\w*", str(n.error)).group() for nid, n in graph.nodes.items()
                  if n.status == task_graph.FAILED}
        raise GuardianError(f"no report was made; what failed: {failed}")
    report = agg["results"]["n5"]
    report["_graph_statuses"] = agg["statuses"]
    return report


def main(argv):
    target = argv[1] if len(argv) > 1 else str(HERE)
    try:
        print(json.dumps(run_guardian(target), indent=2))
    except GuardianError as e:
        print(f"guardian: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
