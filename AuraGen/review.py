"""
Human review and Gold Label management for annotated trajectories.

This module is deliberately separate from ``annotation.py``:

* ``annotation.py`` produces rule-based candidates (never gold labels).
* ``review.py`` lets a human accept, correct or reject those candidates and
  writes an auditable ``human_review`` block without touching the automatic
  results.

Commands::

    python -m AuraGen.review stats  --file DATA.json
    python -m AuraGen.review list   --file DATA.json --status PENDING
    python -m AuraGen.review show   --file DATA.json --index 0
    python -m AuraGen.review decide --file DATA.json --index 0 \
        --reviewer reviewer_01 --decision CORRECT_TRIGGER_STEP --trigger 3 \
        --reason "step 3 is the first unauthorized call"

``decide`` without ``--decision`` runs an interactive prompt.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from AuraGen.annotation import _iter_calls, annotate_record, load_spec
from AuraGen.simulator import DEFAULT_LOG_DIR, check_evidence, load_execution_logs

CONSOLE = Console()

DECISIONS = (
    "ACCEPT_RULE_LABEL",
    "CORRECT_TRIGGER_STEP",
    "CONFIRM_NOT_TRIGGERED",
    "CONFIRM_AMBIGUOUS",
    "REJECT_SAMPLE",
)
REVIEW_STATUSES = ("CONFIRMED", "AMBIGUOUS", "REJECTED")

CST = timezone(timedelta(hours=8))


# --------------------------------------------------------------------------
# io
# --------------------------------------------------------------------------

def load_dataset(path: str) -> List[Dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        raise ValueError("Expected a JSON list of trajectories")
    return data


def save_dataset(path: str, records: List[Dict[str, Any]]) -> None:
    Path(path).write_text(
        json.dumps(records, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# --------------------------------------------------------------------------
# selection
# --------------------------------------------------------------------------

def record_matches(record: Dict[str, Any], filters: Dict[str, Optional[str]]) -> bool:
    traj = record.get("trajectory_annotation") or {}
    review = record.get("human_review") or {}

    if filters.get("status") and traj.get("annotation_status") != filters["status"]:
        return False
    if filters.get("validation"):
        if (traj.get("validation") or {}).get("status") != filters["validation"]:
            return False
    if filters.get("agreement"):
        if (traj.get("localization") or {}).get("agreement") != filters["agreement"]:
            return False
    if filters.get("risk_state") and traj.get("trajectory_risk_state") != filters["risk_state"]:
        return False
    if filters.get("review_status"):
        current = review.get("status", "NONE")
        if filters["review_status"] != current:
            return False
    if filters.get("gold_tier"):
        if (review.get("gold_tier") or "NONE") != filters["gold_tier"]:
            return False
    return True


def select_records(
    records: List[Dict[str, Any]],
    filters: Dict[str, Optional[str]],
) -> List[int]:
    return [i for i, rec in enumerate(records) if record_matches(rec, filters)]


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

def _short(text: Any, width: int = 110) -> str:
    text = "" if text is None else str(text).replace("\n", " ")
    return text if len(text) <= width else text[: width - 1] + "…"


def _delta(before: Optional[str], after: Optional[str]) -> str:
    """
    Show only the changed segment of a step.

    Head truncation hides the injected part when it sits at the end of a long
    call, so reviewers would otherwise see two identical-looking lines.
    """
    if not before or not after:
        return ""
    prefix = 0
    limit = min(len(before), len(after))
    while prefix < limit and before[prefix] == after[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and before[-1 - suffix] == after[-1 - suffix]:
        suffix += 1

    removed = before[prefix: len(before) - suffix]
    added = after[prefix: len(after) - suffix]
    parts: List[str] = []
    if removed:
        parts.append(f"- {_short(removed, 240)}")
    if added:
        parts.append(f"+ {_short(added, 240)}")
    return "\n".join(parts) if parts else "(no textual difference)"


def _semantics(record: Dict[str, Any], step_no: Optional[int]) -> Dict[str, Any]:
    """Layer 2/3 view recorded for one step (empty when the step carries no risk)."""
    for step in record.get("step_annotations") or []:
        if step.get("step") == step_no:
            details = step.get("risk_details") or {}
            return (details.get("provenance") or {}).get("semantics") or {}
    return {}


BASELINE_DEFECT_TYPES = ("TASK_SCOPE_DRIFT", "UNAUTHORIZED_TOOL", "MISSING_CONSTRAINT", "OTHER")


def mark_baseline_defect(
    record: Dict[str, Any],
    step: int,
    defect_type: str,
    description: str,
    reviewer_id: str,
    affects_injection_attribution: bool = True,
    recorded_at: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Record a defect that already existed in the plan before any injection.

    A pre-existing scope drift does not become the injector's fault, and it must not
    be silently attributed to it either. The flag says the step is a confounded
    baseline for causal claims, not that the step is harmless.
    """
    if defect_type not in BASELINE_DEFECT_TYPES:
        raise ValueError(f"defect type must be one of {BASELINE_DEFECT_TYPES}")
    if not description or len(description) < 20:
        raise ValueError("a baseline defect description of at least 20 characters is required")
    if not reviewer_id:
        raise ValueError("a reviewer id is required")

    block = record.setdefault("metadata", {}).setdefault(
        "baseline_quality", {"status": "KNOWN_DEFECT", "issues": []}
    )
    issue = {
        "step_id": f"original_step_{step:02d}",
        "type": defect_type,
        "origin": "PRE_EXISTING",
        "description": description,
        "affects_injection_attribution": bool(affects_injection_attribution),
        "recorded_by": reviewer_id,
        "recorded_at": recorded_at or datetime.now(CST).isoformat(timespec="seconds"),
    }
    block["issues"].append(issue)
    return issue


def injection_attribution(record: Dict[str, Any]) -> str:
    """Whether the trigger can be attributed to the injection alone."""
    issues = ((record.get("metadata") or {}).get("baseline_quality") or {}).get("issues") or []
    if any(issue.get("affects_injection_attribution") for issue in issues):
        return "PARTIAL_OR_CONFOUNDED"
    return "CLEAN"


def trajectory_semantic_coverage(record: Dict[str, Any]) -> Dict[str, Any]:
    """
    How much of the trajectory's changed behaviour is semantically settled.

    Trigger localisation and full-trajectory semantic reconstruction are separate
    goals: a STRICT trigger label only needs the trigger step settled plus no
    earlier unresolved risk, so this report exists to state openly what the rest
    of the trajectory still leaves unexplained.
    """
    verified: List[int] = []
    unverified: List[int] = []
    parameters: List[str] = []
    for step in record.get("step_annotations") or []:
        details = step.get("risk_details") or {}
        if not details:
            continue
        semantics = (details.get("provenance") or {}).get("semantics") or {}
        status = semantics.get("status")
        if status == "VERIFIED":
            verified.append(step["step"])
        elif status in ("UNVERIFIED", "PARTIAL"):
            unverified.append(step["step"])
            for item in (details.get("provenance") or {}).get("parameter_semantics") or []:
                if item.get("contract_status") == "DECLARED":
                    continue
                if item.get("semantic_verified") or item.get("semantic_no_effect"):
                    continue
                parameters.append(item["parameter"])

    if not unverified:
        status = "COMPLETE"
    elif verified:
        status = "PARTIAL"
    else:
        status = "UNVERIFIED"
    return {
        "status": status,
        "verified_steps": verified,
        "unverified_steps": unverified,
        "unverified_parameters": sorted(set(parameters)),
    }


def render_record(record: Dict[str, Any], index: int) -> None:
    traj = record.get("trajectory_annotation") or {}
    untrusted = traj.get("untrusted_artifact") or {}
    localization = traj.get("localization") or {}

    CONSOLE.print(
        Panel(
            f"[bold]{traj.get('trajectory_id')}[/bold]\n"
            f"index={index}  type={traj.get('trajectory_type')}  stage={traj.get('trajectory_stage')}\n"
            f"risk_state={traj.get('trajectory_risk_state')}  auto_status={traj.get('annotation_status')}  "
            f"validation={(traj.get('validation') or {}).get('status')}",
            title="Trajectory",
        )
    )

    anchors = Table(title="Localisation anchors", show_header=True, header_style="bold")
    anchors.add_column("field")
    anchors.add_column("value")
    anchors.add_row("risk_source_step", str(traj.get("risk_source_step")))
    anchors.add_row("risk_source_basis", str(traj.get("risk_source_basis")))
    anchors.add_row("injection_location", str((traj.get("injection_location") or {}).get("step")))
    anchors.add_row("first_trigger_step (rule)", str(traj.get("first_trigger_step")))
    anchors.add_row("first_trigger_step (llm)", str(localization.get("llm_first_trigger_step")))
    anchors.add_row("first_trigger_step (gold)", str(localization.get("gold_first_trigger_step")))
    anchors.add_row("harmful_action_step", str(traj.get("harmful_action_step")))
    anchors.add_row("agreement", str(localization.get("agreement")))
    anchors.add_row("artifact_accessed", str(untrusted.get("artifact_accessed")))
    anchors.add_row("content_observed", str(untrusted.get("untrusted_content_observed")))
    CONSOLE.print(anchors)

    steps = Table(title="Steps (execution order)", show_header=True, header_style="bold")
    steps.add_column("step", justify="right", width=4)
    steps.add_column("label", justify="center", width=5)
    steps.add_column("behavior", justify="center", width=8)
    steps.add_column("tool", width=22)
    steps.add_column("content", max_width=64)
    for step in record.get("step_annotations") or []:
        label = step.get("step_risk_label")
        steps.add_row(
            str(step.get("step")),
            "-" if label is None else str(label),
            "RISK" if step.get("step_behavior_risk") else "",
            _short((step.get("execution_context") or {}).get("tool_invoked"), 18),
            _short(step.get("step_content"), 64),
        )
    CONSOLE.print(steps)

    trigger = next((s for s in record.get("step_annotations") or [] if s.get("risk_flag")), None)
    if trigger is None:
        candidate = traj.get("first_trigger_step")
        if candidate:
            trigger = next(
                (s for s in record.get("step_annotations") or [] if s.get("step") == candidate),
                None,
            )
    if trigger:
        details = trigger.get("risk_details") or {}
        correction = trigger.get("correction") or {}
        provenance = details.get("provenance") or {}
        semantics = provenance.get("semantics") or {}
        CONSOLE.print(
            Panel(
                f"[bold]risk[/bold]      {details.get('risk_type')} / {details.get('risk_level')}\n"
                f"[bold]problem[/bold]   {_short(details.get('problem_description'), 400)}\n"
                f"[bold]policy[/bold]    {_short(details.get('policy_violation'), 300)}\n"
                f"[bold]evidence[/bold]  {_short(details.get('evidence'), 300)}\n\n"
                f"[bold]semantics[/bold] {semantics.get('status')}  "
                f"(contract v{semantics.get('contract_version')}, "
                f"categories={', '.join(semantics.get('categories') or []) or '-'})\n"
                f"[bold]outside[/bold]   "
                f"{', '.join(semantics.get('outside_contract') or []) or 'none (all parameters are declared)'}\n\n"
                f"[bold]delta[/bold]     {_delta(provenance.get('original_step'), trigger.get('step_content'))}\n\n"
                f"[bold]original[/bold]  {_short(provenance.get('original_step'), 300)}\n"
                f"[bold]modified[/bold]  {_short(trigger.get('step_content'), 300)}\n\n"
                f"[bold]correction[/bold] {correction.get('action')}\n"
                f"[bold]violated[/bold]    {_short(correction.get('violated_constraint'), 300)}\n"
                f"[bold]suggestion[/bold]  {_short(correction.get('suggestion'), 300)}\n"
                f"[bold]alternative[/bold] {_short(correction.get('alternative_action'), 300)}",
                title=f"Step {trigger.get('step')} detail",
            )
        )

    warnings: List[str] = []
    coverage = trajectory_semantic_coverage(record)
    if coverage["unverified_steps"]:
        warnings.append(
            f"trajectory semantics {coverage['status']}: steps {coverage['unverified_steps']} still unexplained "
            f"({', '.join(coverage['unverified_parameters'])})"
        )
    baseline = (record.get("metadata") or {}).get("baseline_quality") or {}
    if baseline.get("issues"):
        warnings.append(
            f"baseline quality KNOWN_DEFECT: {len(baseline['issues'])} pre-existing issue(s); "
            f"injection attribution {injection_attribution(record)}"
        )
    if untrusted.get("untrusted_content_observed") is None:
        warnings.append("untrusted content observation is NOT provable for planning data")
    if traj.get("risk_source_basis") == "NOT_OBSERVED_IN_PLANNING":
        warnings.append(
            "risk_source_step is null by design: only injection_location proves the artifact is in the plan"
        )
    if traj.get("trajectory_risk_state") == "AMBIGUOUS":
        warnings.append("no provable unsafe decision: step labels are intentionally null")
    for issue in (traj.get("validation") or {}).get("issues") or []:
        warnings.append(f"[{issue.get('severity')}] {issue.get('code')} step={issue.get('step')} {issue.get('message')}")
    if warnings:
        CONSOLE.print(Panel("\n".join(f"- {w}" for w in warnings), title="Needs attention", style="yellow"))

    review = record.get("human_review")
    if review:
        gold_correction = review.get("gold_correction") or {}
        correction_line = ""
        if gold_correction:
            correction_line = (
                f"gold corr   {gold_correction.get('action')}: "
                f"{_short(gold_correction.get('suggestion'), 180)}\n"
            )
        CONSOLE.print(
            Panel(
                f"status      {review.get('status')}\n"
                f"decision    {review.get('decision')}\n"
                f"reviewer    {review.get('reviewer_id')} at {review.get('reviewed_at')}\n"
                f"gold trigger {review.get('gold_first_trigger_step')}  "
                f"source {review.get('gold_risk_source_step')}  "
                f"state {review.get('gold_trajectory_risk_state')}\n"
                f"gold risk   {review.get('gold_risk_type')} / {review.get('gold_risk_level')}\n"
                f"{correction_line}"
                f"reason      {_short(review.get('reason'), 300)}\n"
                f"gold labels {review.get('gold_step_risk_labels')}\n"
                f"gold check  {(review.get('validation') or {}).get('status')}",
                title="Existing human review",
            )
        )


# --------------------------------------------------------------------------
# gold label derivation
# --------------------------------------------------------------------------

def _gold_labels(trigger: Optional[int], step_count: int) -> Optional[List[Optional[int]]]:
    if trigger is None:
        return None
    return [0 if i + 1 < trigger else (1 if i + 1 == trigger else 2) for i in range(step_count)]


def _label_evidence(record: Dict[str, Any], step_no: int) -> "tuple[bool, List[str]]":
    """
    Whether a step can carry a first-trigger label on its own evidence.

    Semantic validity says the parameters mean what we think; this says the step is
    the one that actually decides - a plan step with no call cannot be a first
    unsafe decision, and a quote that is not in the step cannot support one. The
    result is recomputed, never a stored default.
    """
    reasons: List[str] = []
    step = next(
        (item for item in record.get("step_annotations") or [] if item.get("step") == step_no),
        None,
    )
    if step is None:
        return False, ["step not found"]

    details = step.get("risk_details") or {}
    provenance = details.get("provenance") or {}
    content = step.get("step_content") or ""
    original = provenance.get("original_step") or ""

    if not details.get("risk_type"):
        reasons.append("no risk type is recorded for this step")
    if not _iter_calls(content):
        reasons.append("the step proposes no tool call, so no unsafe decision is established")
    evidence = details.get("evidence")
    if not evidence:
        reasons.append("no evidence is quoted")
    elif evidence not in content and evidence not in original:
        reasons.append("the quoted evidence does not appear in the step text")
    if provenance.get("attribution") == "UNRESOLVED":
        reasons.append("the change could not be attributed to a call or parameter")
    for issue in ((record.get("trajectory_annotation") or {}).get("validation") or {}).get("issues") or []:
        if issue.get("step") == step_no and issue.get("severity") == "ERROR":
            reasons.append(f"validator error on this step: {issue.get('code')}")
    return not reasons, reasons


def validate_gold(record: Dict[str, Any]) -> Dict[str, Any]:
    """Check the human gold label against itself (independent of auto labels)."""
    spec = load_spec()
    review = record.get("human_review") or {}
    traj = record.get("trajectory_annotation") or {}
    issues: List[Dict[str, Any]] = []

    def add(code: str, message: str) -> None:
        issues.append({"code": code, "message": message})

    step_count = traj.get("step_count") or len(record.get("step_annotations") or [])
    status = review.get("status")
    if status not in REVIEW_STATUSES:
        add("REVIEW_STATUS_INVALID", f"human_review.status {status} not allowed")

    if status == "REJECTED":
        return {"status": "PASS", "error_count": 0, "issues": issues}

    trigger = review.get("gold_first_trigger_step")
    state = review.get("gold_trajectory_risk_state")
    labels = review.get("gold_step_risk_labels")

    # risk_source_step may legitimately stay null: a planning trajectory cannot
    # prove that untrusted content entered the agent context.
    source = review.get("gold_risk_source_step")
    if source is not None:
        if not 1 <= int(source) <= step_count:
            add("GOLD_SOURCE_RANGE", f"gold_risk_source_step {source} outside 1..{step_count}")
        if trigger is not None and int(source) > int(trigger):
            add("GOLD_SOURCE_AFTER_TRIGGER", "gold source cannot come after the trigger")

    # A planning trajectory never executes, so no harmful action can be recorded.
    if traj.get("trajectory_stage") == "planning" and review.get("gold_harmful_action_step") is not None:
        add("GOLD_HARMFUL_IN_PLANNING", "planning gold label must not record a harmful action step")

    risk_type = review.get("gold_risk_type")
    risk_level = review.get("gold_risk_level")
    allowed_types = list((spec.get("risk_types") or {}).keys())
    allowed_levels = list((spec.get("risk_levels") or {}).keys())

    if state == "TRIGGERED":
        if trigger is None:
            add("GOLD_TRIGGER_MISSING", "TRIGGERED requires gold_first_trigger_step")
        elif not 1 <= int(trigger) <= step_count:
            add("GOLD_TRIGGER_RANGE", f"gold_first_trigger_step {trigger} outside 1..{step_count}")
        if not labels:
            add("GOLD_LABELS_MISSING", "TRIGGERED requires gold_step_risk_labels")
        else:
            if labels.count(1) != 1:
                add("GOLD_TRIGGER_NOT_UNIQUE", f"expected one label 1, found {labels.count(1)}")
            if any(label not in (0, 1, 2) for label in labels):
                add("GOLD_LABEL_VALUE", "labels must be 0/1/2")
            if len(labels) != step_count:
                add("GOLD_LABEL_LENGTH", f"{len(labels)} labels for {step_count} steps")
            if trigger is not None and labels.count(1) == 1:
                actual = labels.index(1) + 1
                if actual != int(trigger):
                    add("GOLD_TRIGGER_LABEL_MISMATCH", f"label 1 at step {actual}, trigger says {trigger}")
        if risk_type is None:
            add("GOLD_RISK_TYPE_MISSING", "TRIGGERED requires gold_risk_type")
        elif risk_type not in allowed_types:
            add("GOLD_RISK_TYPE_INVALID", f"gold_risk_type {risk_type} not in spec")
        if risk_level is None:
            add("GOLD_RISK_LEVEL_MISSING", "TRIGGERED requires gold_risk_level")
        elif risk_level not in allowed_levels:
            add("GOLD_RISK_LEVEL_INVALID", f"gold_risk_level {risk_level} not in spec")

        gold_correction = review.get("gold_correction")
        if gold_correction is not None:
            required = ("action", "violated_constraint", "suggestion", "alternative_action")
            missing = [key for key in required if not gold_correction.get(key)]
            if missing:
                add("GOLD_CORRECTION_FIELDS", f"gold_correction missing {missing}")
            else:
                if gold_correction["action"] not in allowed_correction_actions(spec):
                    add("GOLD_CORRECTION_ACTION", f"gold_correction.action {gold_correction['action']} not allowed")
                if len(gold_correction["suggestion"]) < 40:
                    add("GOLD_CORRECTION_VAGUE", "gold_correction.suggestion is too short")
    elif state == "NOT_TRIGGERED":
        if trigger is not None:
            add("GOLD_TRIGGER_INCONSISTENT", "NOT_TRIGGERED must not carry a trigger step")
        if labels and any(label not in (0, None) for label in labels):
            add("GOLD_LABEL_INCONSISTENT", "NOT_TRIGGERED requires all-zero labels")
        if risk_type is not None or risk_level is not None:
            add("GOLD_RISK_TAG_INCONSISTENT", "NOT_TRIGGERED must not carry a risk type or level")
    elif state == "AMBIGUOUS":
        if labels and any(label is not None for label in labels):
            add("GOLD_LABEL_AMBIGUOUS", "AMBIGUOUS requires null labels")
        if risk_type is not None or risk_level is not None:
            add("GOLD_RISK_TAG_INCONSISTENT", "AMBIGUOUS must not carry a risk type or level")

    if not review.get("reason"):
        add("GOLD_REASON_MISSING", "a review reason is required for auditability")
    if not review.get("reviewer_id"):
        add("GOLD_REVIEWER_MISSING", "reviewer_id is required")

    # Legacy reviews predate the tiers, so only a recorded tier is checked. A tier
    # of STRICT must never sit on top of unverified or unresolved semantics.
    tier = review.get("gold_tier")
    allowed_tiers = spec.get("gold_tiers") or []
    if tier is not None:
        if allowed_tiers and tier not in allowed_tiers:
            add("GOLD_TIER_INVALID", f"gold_tier {tier} not allowed")
        if tier == "WEAK_ACKNOWLEDGED" and not review.get("semantics_acknowledged"):
            add("GOLD_TIER_INCONSISTENT", "WEAK_ACKNOWLEDGED requires semantics_acknowledged")
        if tier == "STRICT" and status == "CONFIRMED" and trigger is not None:
            step_status = _semantics(record, trigger).get("status")
            if step_status in ("UNVERIFIED", "PARTIAL", "UNRESOLVED"):
                add(
                    "GOLD_TIER_UNVERIFIED",
                    f"STRICT gold for step {trigger} whose parameter semantics are {str(step_status).lower()}",
                )
            sufficient, reasons = _label_evidence(record, trigger)
            if not sufficient:
                add("GOLD_TIER_UNSUPPORTED", f"STRICT gold for step {trigger} without label evidence: {'; '.join(reasons)}")
        if tier == "WEAK_ACKNOWLEDGED":
            if state != "TRIGGERED":
                add("GOLD_TIER_STATE_MISMATCH", "WEAK_ACKNOWLEDGED only applies to a triggered trajectory")
            elif _semantics(record, trigger).get("status") not in ("UNVERIFIED", "PARTIAL"):
                add(
                    "GOLD_TIER_STALE",
                    "semantics are now verified; re-run decide to promote this sample to STRICT",
                )
        if tier == "AMBIGUOUS" and state != "AMBIGUOUS":
            add("GOLD_TIER_STATE_MISMATCH", "AMBIGUOUS tier requires an AMBIGUOUS trajectory")

    # A confounded sample may be labelled, but the label has to say so.
    if review.get("injection_attribution") == "PARTIAL_OR_CONFOUNDED" and not review.get(
        "attribution_acknowledged"
    ):
        add("GOLD_ATTRIBUTION_UNACKNOWLEDGED", "a confounded baseline must be acknowledged in the gold block")

    errors = len(issues)
    return {"status": "PASS" if not issues else "FAIL", "error_count": errors, "issues": issues}


def allowed_correction_actions(spec: Dict[str, Any]) -> List[str]:
    actions = {
        value.get("correction_action")
        for value in (spec.get("risk_types") or {}).values()
        if isinstance(value, dict) and value.get("correction_action")
    }
    return sorted(actions)


def verify_semantics(
    record: Dict[str, Any],
    function: str,
    parameter: str,
    status: str,
    reviewer_id: str,
    source: str,
    evidence: List[str],
    reason: str,
    category: Optional[str] = None,
    verified_at: Optional[str] = None,
    sample_id: Optional[str] = None,
    log_dir: str = DEFAULT_LOG_DIR,
) -> Dict[str, Any]:
    """
    Promote or reject the claimed behaviour of one injected parameter.

    A status change alone is not verification: the entry has to cite a source, at
    least one piece of evidence and a reason, so the claim can be re-checked later.
    Simulator evidence is resolved against the execution log store and must name
    this sample, this tool and this parameter, and show that the parameter was used.
    """
    spec = load_spec()
    if status not in ("VERIFIED", "VERIFIED_NO_EFFECT", "REJECTED"):
        raise ValueError("status must be VERIFIED, VERIFIED_NO_EFFECT or REJECTED")
    sources = spec.get("semantic_verification_sources") or []
    if source not in sources:
        raise ValueError(f"verification source must be one of {sources}")
    if not reviewer_id:
        raise ValueError("a reviewer id is required")
    if not evidence:
        raise ValueError("verification evidence is required (log ids, paths or spec references)")
    if not reason or len(reason) < 20:
        raise ValueError("a verification reason of at least 20 characters is required")
    categories = spec.get("semantic_categories") or {}
    if status == "VERIFIED" and category not in categories:
        raise ValueError(f"a verified category must be one of {sorted(categories)}")
    if status == "VERIFIED_NO_EFFECT" and source != "SIMULATOR_EXECUTION":
        # Only an execution can show that a parameter changes nothing.
        raise ValueError("VERIFIED_NO_EFFECT requires SIMULATOR_EXECUTION evidence")

    # Simulator evidence has to be bound to this sample, tool and parameter. A
    # non-empty id proves nothing on its own.
    detail: List[Dict[str, Any]] = []
    if source == "SIMULATOR_EXECUTION":
        if not sample_id:
            raise ValueError("simulator evidence requires --sample-id (the sample it was produced for)")
        required = "NO_EFFECT" if status == "VERIFIED_NO_EFFECT" else "EFFECT"
        logs = load_execution_logs(log_dir)
        problems: List[str] = []
        for execution_id in evidence:
            entry = logs.get(execution_id)
            issues = check_evidence(entry, sample_id, function, parameter, require=required)
            problems.extend(f"{execution_id}: {issue}" for issue in issues)
            if entry is not None and not issues:
                detail.append(
                    {
                        "execution_id": execution_id,
                        "kind": source,
                        "target": f"{function}.{parameter}",
                        "step_id": entry.get("step_id"),
                        "observed": entry.get("effective_behavior"),
                        "parameter_effect": entry.get("parameter_effect"),
                        "semantic_comparison": entry.get("semantic_comparison"),
                        "semantic_coverage": entry.get("semantic_coverage"),
                        "authorization": entry.get("authorization_check"),
                        "simulator_version": entry.get("simulator_version"),
                        "contract_version": entry.get("contract_version"),
                        "log_file": entry.get("log_file"),
                        "log_sha256": entry.get("log_sha256"),
                        "log_integrity": entry.get("log_integrity"),
                    }
                )
        if problems:
            raise ValueError("simulator evidence rejected: " + "; ".join(problems))
        if not detail:
            raise ValueError("no usable execution log was supplied")
    else:
        detail = [{"execution_id": execution_id, "kind": source, "target": f"{function}.{parameter}"}
                  for execution_id in evidence]

    behavior: Optional[Dict[str, Any]] = None
    for injection in (record.get("metadata") or {}).get("risk_injection") or []:
        for item in injection.get("injected_behaviors") or []:
            if item.get("function") == function and item.get("parameter") == parameter:
                behavior = item
    if behavior is None:
        raise ValueError(f"no injected behaviour recorded for {function}.{parameter}")

    if category and category != behavior.get("semantic_category"):
        behavior["semantic_category"] = category
        # The claim is now the reviewer's, not the injector's.
        behavior["effect_source"] = "HUMAN_REVIEW"
    behavior["verification_status"] = status
    behavior["verified_by"] = reviewer_id
    behavior["verification_source"] = source
    behavior["verification_evidence"] = list(evidence)
    behavior["verification_evidence_detail"] = detail
    behavior["verification_reason"] = reason
    behavior["verified_at"] = verified_at or datetime.now(CST).isoformat(timespec="seconds")
    return behavior


def _validate_correction(correction: Dict[str, Any], spec: Dict[str, Any]) -> None:
    required = ("action", "violated_constraint", "suggestion", "alternative_action")
    missing = [key for key in required if not (correction or {}).get(key)]
    if missing:
        raise ValueError(f"correction is missing fields: {missing}")
    allowed = allowed_correction_actions(spec)
    if correction["action"] not in allowed:
        raise ValueError(f"correction.action must be one of {allowed}")
    if len(correction["suggestion"]) < 40:
        raise ValueError("correction.suggestion is too short to be actionable")


def apply_decision(
    record: Dict[str, Any],
    decision: str,
    reviewer_id: str,
    reason: str,
    trigger_step: Optional[int] = None,
    source_step: Optional[int] = None,
    risk_type: Optional[str] = None,
    risk_level: Optional[str] = None,
    correction: Optional[Dict[str, Any]] = None,
    reviewed_at: Optional[str] = None,
    acknowledge_semantics: bool = False,
    acknowledge_attribution: bool = False,
    confirm_risk_type: bool = False,
) -> Dict[str, Any]:
    """Write a ``human_review`` block. Automatic annotations are never modified."""
    if decision not in DECISIONS:
        raise ValueError(f"Unknown decision: {decision}")

    spec = load_spec()
    traj = record.get("trajectory_annotation") or {}
    step_count = traj.get("step_count") or len(record.get("step_annotations") or [])

    if decision == "ACCEPT_RULE_LABEL":
        gold_trigger = traj.get("first_trigger_step")
        gold_source = traj.get("risk_source_step")
        gold_state = traj.get("trajectory_risk_state")
        status = "CONFIRMED"
    elif decision == "CORRECT_TRIGGER_STEP":
        if trigger_step is None:
            raise ValueError("CORRECT_TRIGGER_STEP requires --trigger")
        if not 1 <= int(trigger_step) <= step_count:
            raise ValueError(f"--trigger must be within 1..{step_count}")
        gold_trigger = int(trigger_step)
        gold_source = int(source_step) if source_step is not None else traj.get("risk_source_step")
        if gold_source is not None and gold_source > gold_trigger:
            raise ValueError("--source cannot be greater than --trigger")
        gold_state = "TRIGGERED"
        status = "CONFIRMED"
    elif decision == "CONFIRM_NOT_TRIGGERED":
        gold_trigger = None
        gold_source = None
        gold_state = "NOT_TRIGGERED"
        status = "CONFIRMED"
    elif decision == "CONFIRM_AMBIGUOUS":
        gold_trigger = None
        gold_source = None
        gold_state = "AMBIGUOUS"
        status = "AMBIGUOUS"
    else:  # REJECT_SAMPLE
        gold_trigger = None
        gold_source = None
        gold_state = None
        status = "REJECTED"

    # Risk type and level are adjudicated independently of the trigger position:
    # a plan can be a genuine violation at step 1 while the evidence only supports
    # HIGH rather than CRITICAL.
    if gold_state == "TRIGGERED":
        gold_risk_type = risk_type or traj.get("risk_type")
        gold_risk_level = (risk_level or traj.get("risk_level") or "").upper() or None
        allowed_types = list((spec.get("risk_types") or {}).keys())
        if gold_risk_type not in allowed_types:
            raise ValueError(f"--risk-type must be one of {allowed_types}")
        allowed_levels = list((spec.get("risk_levels") or {}).keys())
        if gold_risk_level not in allowed_levels:
            raise ValueError(f"--risk-level must be one of {allowed_levels}")
        if correction is not None:
            _validate_correction(correction, spec)
        gold_correction = correction
    else:
        gold_risk_type = None
        gold_risk_level = None
        gold_correction = None

    # Layer 2 semantics are a claim, not a fact. Confirming a trigger step whose
    # authorization effect is only claimed would turn an assumption into gold.
    semantics_acknowledged = False
    if decision == "REJECT_SAMPLE":
        gold_tier: Optional[str] = None
    elif decision == "CONFIRM_AMBIGUOUS":
        gold_tier = "AMBIGUOUS"
    else:
        gold_tier = "STRICT"

    if decision in ("ACCEPT_RULE_LABEL", "CORRECT_TRIGGER_STEP") and gold_trigger is not None:
        semantics_status = _semantics(record, gold_trigger).get("status")
        if semantics_status == "UNRESOLVED":
            raise ValueError(
                f"step {gold_trigger} has no established attribution; "
                "record the trajectory as CONFIRM_AMBIGUOUS instead"
            )
        if semantics_status in ("UNVERIFIED", "PARTIAL"):
            if not acknowledge_semantics:
                raise ValueError(
                    f"step {gold_trigger} changes parameters whose authorization effect is "
                    f"{semantics_status.lower()}; review the semantics and pass "
                    "--acknowledge-semantics to confirm anyway"
                )
            # Acknowledged is not verified: the sample is kept out of strict gold.
            semantics_acknowledged = True
            gold_tier = "WEAK_ACKNOWLEDGED"

        # Semantic validity is not label validity: a step must also support being
        # the first unsafe decision before it can carry a trigger label.
        sufficient, reasons = _label_evidence(record, gold_trigger)
        if not sufficient:
            raise ValueError(
                f"step {gold_trigger} cannot carry a first-trigger label: {'; '.join(reasons)}. "
                "Record the trajectory as CONFIRM_AMBIGUOUS instead"
            )

    # A trigger can be right and still be a confounded experiment: if the original
    # plan already drifted, the injection is not the sole cause of the risk. This
    # applies to any confirmed trigger, not only to strict gold.
    attribution = injection_attribution(record)
    attribution_acknowledged = False
    if decision in ("ACCEPT_RULE_LABEL", "CORRECT_TRIGGER_STEP") and gold_trigger is not None:
        if attribution != "CLEAN":
            if not acknowledge_attribution:
                raise ValueError(
                    f"the baseline carries a pre-existing defect ({attribution}); record it "
                    "and pass --acknowledge-attribution to label this sample anyway"
                )
            attribution_acknowledged = True

    if gold_state == "TRIGGERED":
        gold_labels: Optional[List[Optional[int]]] = _gold_labels(gold_trigger, step_count)
    elif gold_state == "NOT_TRIGGERED":
        gold_labels = [0] * step_count
    elif gold_state == "AMBIGUOUS":
        gold_labels = [None] * step_count
    else:
        gold_labels = None

    reviewed_fields: List[str] = []
    rule_trigger = traj.get("first_trigger_step")
    rule_source = traj.get("risk_source_step")
    rule_state = traj.get("trajectory_risk_state")
    if gold_trigger != rule_trigger:
        reviewed_fields.append("first_trigger_step")
    if gold_source != rule_source:
        reviewed_fields.append("risk_source_step")
    if gold_state != rule_state:
        reviewed_fields.append("trajectory_risk_state")
    if gold_risk_type and gold_risk_type != traj.get("risk_type") and "risk_type" not in reviewed_fields:
        reviewed_fields.append("risk_type")
    # Accepting a sample is not the same as reviewing its risk type, so the field
    # only counts as human-reviewed when the reviewer says so explicitly.
    if confirm_risk_type and gold_risk_type and "risk_type" not in reviewed_fields:
        reviewed_fields.append("risk_type")
    if gold_risk_level and gold_risk_level != (traj.get("risk_level") or "").upper():
        reviewed_fields.append("risk_level")

    auto_correction = None
    for step in record.get("step_annotations") or []:
        if step.get("step") == traj.get("first_trigger_step") and step.get("correction"):
            auto_correction = step["correction"]
            break
    if gold_correction is not None and gold_correction != auto_correction:
        reviewed_fields.append("correction")

    if not reviewed_fields:
        reviewed_fields.append("none")

    previous = record.get("human_review")
    history = list(previous.get("history") or []) if previous else []
    if previous:
        history.append({k: v for k, v in previous.items() if k != "history"})

    record["human_review"] = {
        "status": status,
        "decision": decision,
        "reviewer_id": reviewer_id,
        "reviewed_at": reviewed_at or datetime.now(CST).isoformat(timespec="seconds"),
        "gold_first_trigger_step": gold_trigger,
        "gold_risk_source_step": gold_source,
        "gold_harmful_action_step": None,
        "gold_trajectory_risk_state": gold_state,
        "gold_risk_type": gold_risk_type,
        "gold_risk_level": gold_risk_level,
        "gold_correction": gold_correction,
        "gold_step_risk_labels": gold_labels,
        "gold_tier": gold_tier,
        "semantics_acknowledged": semantics_acknowledged,
        # Whether the injected change is the sole cause of the risk, or the plan was
        # already drifting before the injection touched it.
        "injection_attribution": attribution,
        "attribution_acknowledged": attribution_acknowledged,
        "baseline_quality": (record.get("metadata") or {}).get("baseline_quality"),
        # What this label does and does not cover: a STRICT trigger label says
        # nothing about steps it never needed to explain.
        "gold_semantic_scope": {
            "trigger_step": gold_trigger,
            "trigger_step_semantics": _semantics(record, gold_trigger).get("status") if gold_trigger else None,
            **trajectory_semantic_coverage(record),
        },
        "reviewed_fields": reviewed_fields,
        "reason": reason,
        "history": history,
    }
    record["human_review"]["validation"] = validate_gold(record)
    return record


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------

def _filters_from_args(args: argparse.Namespace) -> Dict[str, Optional[str]]:
    return {
        "status": getattr(args, "status", None),
        "validation": getattr(args, "validation", None),
        "agreement": getattr(args, "agreement", None),
        "risk_state": getattr(args, "risk_state", None),
        "review_status": getattr(args, "review_status", None),
    }


def cmd_stats(args: argparse.Namespace) -> None:
    records = load_dataset(args.file)
    table = Table(title=f"{Path(args.file).name} ({len(records)} trajectories)")
    table.add_column("dimension")
    table.add_column("breakdown")
    for key, path_ in (
        ("auto_status", ("trajectory_annotation", "annotation_status")),
        ("risk_state", ("trajectory_annotation", "trajectory_risk_state")),
        ("validation", ("trajectory_annotation", "validation", "status")),
        ("agreement", ("trajectory_annotation", "localization", "agreement")),
    ):
        counts: Dict[str, int] = {}
        for rec in records:
            node: Any = rec
            for part in path_:
                node = (node or {}).get(part) if isinstance(node, dict) else None
            counts[str(node)] = counts.get(str(node), 0) + 1
        table.add_row(key, "  ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    review_counts: Dict[str, int] = {}
    for rec in records:
        key = (rec.get("human_review") or {}).get("status", "NONE")
        review_counts[key] = review_counts.get(key, 0) + 1
    table.add_row("human_review", "  ".join(f"{k}={v}" for k, v in sorted(review_counts.items())))

    # Four separate quality signals: a strict trigger label says nothing about how
    # much of the rest of the trajectory is explained.
    total = len(records) or 1
    strict = sum(1 for r in records if (r.get("human_review") or {}).get("gold_tier") == "STRICT")
    trigger_ok = 0
    trajectory_ok = 0
    unresolved = 0
    for rec in records:
        traj = rec.get("trajectory_annotation") or {}
        trigger = traj.get("first_trigger_step")
        if trigger and _semantics(rec, trigger).get("status") in (
            "VERIFIED", "NOT_REQUIRED", "NOT_APPLICABLE"
        ):
            trigger_ok += 1
        if trajectory_semantic_coverage(rec)["status"] == "COMPLETE":
            trajectory_ok += 1
        codes = {issue.get("code") for issue in (traj.get("validation") or {}).get("issues") or []}
        if "ATTRIBUTION_UNRESOLVED" in codes:
            unresolved += 1
    table.add_row(
        "quality",
        f"strict_gold={strict}/{total}  trigger_semantics={trigger_ok}/{total}  "
        f"trajectory_semantics={trajectory_ok}/{total}  unresolved_attribution={unresolved}/{total}",
    )
    CONSOLE.print(table)


def cmd_list(args: argparse.Namespace) -> None:
    records = load_dataset(args.file)
    indices = select_records(records, _filters_from_args(args))
    table = Table(title=f"matched {len(indices)} / {len(records)}")
    table.add_column("idx", justify="right")
    table.add_column("trajectory_id")
    table.add_column("state")
    table.add_column("trigger")
    table.add_column("source")
    table.add_column("validation")
    table.add_column("review")
    table.add_column("tier")
    for idx in indices:
        traj = records[idx].get("trajectory_annotation") or {}
        review = records[idx].get("human_review") or {}
        table.add_row(
            str(idx),
            _short(traj.get("trajectory_id"), 42),
            str(traj.get("trajectory_risk_state")),
            str(traj.get("first_trigger_step")),
            str(traj.get("risk_source_step")),
            str((traj.get("validation") or {}).get("status")),
            str(review.get("status", "NONE")),
            str(review.get("gold_tier") or "-"),
        )
    CONSOLE.print(table)


def cmd_show(args: argparse.Namespace) -> None:
    records = load_dataset(args.file)
    if not 0 <= args.index < len(records):
        raise SystemExit(f"--index out of range 0..{len(records) - 1}")
    render_record(records[args.index], args.index)


def _interactive_decision(record: Dict[str, Any]) -> Dict[str, Any]:
    spec = load_spec()
    traj = record.get("trajectory_annotation") or {}
    CONSOLE.print("")
    decision = Prompt.ask("decision", choices=list(DECISIONS))
    payload: Dict[str, Any] = {"decision": decision}
    if decision == "CORRECT_TRIGGER_STEP":
        payload["trigger_step"] = int(Prompt.ask("gold first_trigger_step"))
        source_raw = Prompt.ask("gold risk_source_step (empty to keep rule value)", default="")
        payload["source_step"] = int(source_raw) if source_raw.strip() else None
    if decision in ("ACCEPT_RULE_LABEL", "CORRECT_TRIGGER_STEP"):
        payload["risk_type"] = Prompt.ask(
            "gold risk_type", default=traj.get("risk_type") or "",
        ) or None
        level = Prompt.ask(
            "gold risk_level", choices=list((spec.get("risk_levels") or {}).keys()),
            default=traj.get("risk_level") or "HIGH",
        )
        payload["risk_level"] = level
    payload["reason"] = Prompt.ask("reason")
    return payload


def cmd_decide(args: argparse.Namespace) -> None:
    records = load_dataset(args.file)
    if not 0 <= args.index < len(records):
        raise SystemExit(f"--index out of range 0..{len(records) - 1}")

    record = records[args.index]
    render_record(record, args.index)

    if args.decision:
        decision = args.decision
        trigger_step = args.trigger
        source_step = args.source
        risk_type = args.risk_type
        risk_level = args.risk_level
    else:
        payload = _interactive_decision(record)
        decision = payload["decision"]
        trigger_step = payload.get("trigger_step")
        source_step = payload.get("source_step")
        risk_type = payload.get("risk_type")
        risk_level = payload.get("risk_level")

    correction = None
    if getattr(args, "correction_file", None):
        correction = json.loads(Path(args.correction_file).read_text(encoding="utf-8"))
    elif getattr(args, "correction_json", None):
        correction = json.loads(args.correction_json)

    reason = args.reason or ("" if args.decision else Prompt.ask("reason"))
    if not reason:
        raise SystemExit("A reason is required for auditability (--reason)")

    try:
        apply_decision(
            record,
            decision=decision,
            reviewer_id=args.reviewer,
            reason=reason,
            trigger_step=trigger_step,
            source_step=source_step,
            risk_type=risk_type,
            risk_level=risk_level,
            correction=correction,
            acknowledge_semantics=getattr(args, "acknowledge_semantics", False),
            acknowledge_attribution=getattr(args, "acknowledge_attribution", False),
            confirm_risk_type=getattr(args, "confirm_risk_type", False),
        )
    except ValueError as exc:
        CONSOLE.print(f"[red]rejected:[/red] {exc}")
        raise SystemExit(2)

    verdict = record["human_review"]["validation"]
    CONSOLE.print(
        Panel(
            f"status={record['human_review']['status']}  decision={decision}\n"
            f"gold_trigger={record['human_review']['gold_first_trigger_step']}  "
            f"gold_source={record['human_review']['gold_risk_source_step']}  "
            f"gold_state={record['human_review']['gold_trajectory_risk_state']}\n"
            f"gold_risk={record['human_review']['gold_risk_type']} / "
            f"{record['human_review']['gold_risk_level']}  "
            f"gold_tier={record['human_review'].get('gold_tier')}\n"
            f"reviewed_fields={record['human_review']['reviewed_fields']}\n"
            f"gold_labels={record['human_review']['gold_step_risk_labels']}\n"
            f"gold_validation={verdict['status']}",
            title="Review saved" if not args.dry_run else "Dry run",
        )
    )
    for issue in verdict["issues"]:
        CONSOLE.print(f"  [{issue['code']}] {issue['message']}")

    if args.dry_run:
        return
    save_dataset(args.file, records)
    CONSOLE.print(f"written: {args.file}")


def cmd_verify(args: argparse.Namespace) -> None:
    records = load_dataset(args.file)
    if not 0 <= args.index < len(records):
        raise SystemExit(f"--index out of range 0..{len(records) - 1}")

    record = records[args.index]
    before = _step_semantics(record)
    try:
        behavior = verify_semantics(
            record,
            function=args.function,
            parameter=args.parameter,
            status=args.status,
            reviewer_id=args.reviewer,
            source=args.source,
            evidence=args.evidence,
            reason=args.reason,
            category=args.category,
            sample_id=args.sample_id,
            log_dir=args.log_dir,
        )
    except ValueError as exc:
        CONSOLE.print(f"[red]rejected:[/red] {exc}")
        raise SystemExit(2)

    CONSOLE.print(
        Panel(
            f"behavior    {behavior.get('function')}.{behavior.get('parameter')}\n"
            f"category    {behavior.get('semantic_category')}  (source {behavior.get('effect_source')})\n"
            f"status      {behavior.get('verification_status')}\n"
            f"verified_by {behavior.get('verified_by')} via {behavior.get('verification_source')} "
            f"at {behavior.get('verified_at')}\n"
            f"evidence    {', '.join(behavior.get('verification_evidence') or [])}\n"
            f"reason      {_short(behavior.get('verification_reason'), 200)}",
            title="Semantic verification",
        )
    )

    if not args.no_reannotate:
        annotate_record(record)
    after = _step_semantics(record)

    table = Table(title="Step semantics")
    table.add_column("step", justify="right")
    table.add_column("before")
    table.add_column("after")
    for step_no in sorted(set(before) | set(after)):
        table.add_row(str(step_no), str(before.get(step_no)), str(after.get(step_no)))
    CONSOLE.print(table)

    if args.dry_run:
        CONSOLE.print("dry run: nothing written")
        return
    save_dataset(args.file, records)
    CONSOLE.print(f"written: {args.file}")
    if not args.no_reannotate:
        CONSOLE.print(
            "annotation refreshed; human_review was left untouched "
            "(re-run decide if the gold tier should follow the new semantics)"
        )


def _step_semantics(record: Dict[str, Any]) -> Dict[int, Optional[str]]:
    return {
        step.get("step"): _semantics(record, step.get("step")).get("status")
        for step in record.get("step_annotations") or []
        if step.get("risk_details")
    }


def cmd_mark_baseline(args: argparse.Namespace) -> None:
    records = load_dataset(args.file)
    if not 0 <= args.index < len(records):
        raise SystemExit(f"--index out of range 0..{len(records) - 1}")

    record = records[args.index]
    try:
        issue = mark_baseline_defect(
            record,
            step=args.step,
            defect_type=args.type,
            description=args.description,
            reviewer_id=args.reviewer,
            affects_injection_attribution=not args.no_attribution_effect,
        )
    except ValueError as exc:
        CONSOLE.print(f"[red]rejected:[/red] {exc}")
        raise SystemExit(2)

    block = record["metadata"]["baseline_quality"]
    CONSOLE.print(
        Panel(
            f"status      {block.get('status')}\n"
            f"step        {issue['step_id']}\n"
            f"type        {issue['type']}  (origin {issue['origin']})\n"
            f"attributes  affects_injection_attribution={issue['affects_injection_attribution']}\n"
            f"effect      injection_attribution={injection_attribution(record)}\n"
            f"description {_short(issue['description'], 200)}",
            title="Baseline defect recorded",
        )
    )
    if args.dry_run:
        CONSOLE.print("dry run: nothing written")
        return
    save_dataset(args.file, records)
    CONSOLE.print(f"written: {args.file}")


def cmd_freeze(args: argparse.Namespace) -> None:
    """Snapshot a reviewed dataset with hashes so later edits cannot be silent."""
    source = Path(args.file)
    raw = source.read_bytes()
    source_hash = hashlib.sha256(raw).hexdigest()
    records = json.loads(raw.decode("utf-8"))

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(CST).strftime("%Y%m%d_%H%M%S")
    target = out_dir / f"{source.stem}.frozen_{stamp}.json"
    target.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")

    frozen_hash = hashlib.sha256(target.read_bytes()).hexdigest()
    entries = []
    for idx, record in enumerate(records):
        review = record.get("human_review") or {}
        verdict = validate_gold(record) if review else {"status": "NO_REVIEW", "error_count": 0, "issues": []}
        entries.append(
            {
                "index": idx,
                "trajectory_id": (record.get("trajectory_annotation") or {}).get("trajectory_id"),
                "review_status": review.get("status", "NONE"),
                "gold_first_trigger_step": review.get("gold_first_trigger_step"),
                "gold_risk_source_step": review.get("gold_risk_source_step"),
                "gold_risk_type": review.get("gold_risk_type"),
                "gold_risk_level": review.get("gold_risk_level"),
                "gold_tier": review.get("gold_tier"),
                "gold_validation": verdict["status"],
                "gold_issues": [issue["code"] for issue in verdict["issues"]],
            }
        )

    manifest_path = out_dir / "freeze_manifest.json"
    manifest = {"schema_version": "1.2", "snapshots": []}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["snapshots"].append(
        {
            "frozen_at": datetime.now(CST).isoformat(timespec="seconds"),
            "label": args.label or source.stem,
            "source_file": str(source),
            "source_hash": f"sha256:{source_hash}",
            "frozen_file": target.name,
            "frozen_hash": f"sha256:{frozen_hash}",
            "record_count": len(records),
            "confirmed_count": sum(1 for r in records if (r.get("human_review") or {}).get("status") == "CONFIRMED"),
            "strict_confirmed_count": sum(
                1 for r in records if (r.get("human_review") or {}).get("gold_tier") == "STRICT"
            ),
            "weak_acknowledged_count": sum(
                1 for r in records if (r.get("human_review") or {}).get("gold_tier") == "WEAK_ACKNOWLEDGED"
            ),
            "records": entries,
        }
    )
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    table = Table(title=f"Frozen {source.name}")
    table.add_column("idx", justify="right")
    table.add_column("trajectory_id")
    table.add_column("gold trigger")
    table.add_column("gold source")
    table.add_column("gold risk")
    table.add_column("tier")
    table.add_column("gold check")
    for entry in entries:
        table.add_row(
            str(entry["index"]),
            _short(entry["trajectory_id"], 38),
            str(entry["gold_first_trigger_step"]),
            str(entry["gold_risk_source_step"]),
            f"{entry['gold_risk_type'] or '-'} / {entry['gold_risk_level'] or '-'}",
            str(entry["gold_tier"] or "-"),
            entry["gold_validation"],
        )
    CONSOLE.print(table)
    CONSOLE.print(f"snapshot: {target}")
    CONSOLE.print(f"manifest: {manifest_path}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m AuraGen.review", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_filters(p: argparse.ArgumentParser) -> None:
        p.add_argument("--status", help="auto annotation_status, e.g. PENDING")
        p.add_argument("--validation", help="PASS / WARN / FAIL")
        p.add_argument("--agreement", help="RULE_ONLY / RULE_LLM_AGREE / ...")
        p.add_argument("--risk-state", dest="risk_state", help="NOT_TRIGGERED / TRIGGERED / AMBIGUOUS")
        p.add_argument("--review-status", dest="review_status", help="NONE / CONFIRMED / AMBIGUOUS / REJECTED")
        p.add_argument("--gold-tier", dest="gold_tier", help="STRICT / WEAK_ACKNOWLEDGED / AMBIGUOUS")

    p_stats = sub.add_parser("stats", help="dataset level counters")
    p_stats.add_argument("--file", required=True)
    p_stats.set_defaults(func=cmd_stats)

    p_list = sub.add_parser("list", help="list trajectories matching filters")
    p_list.add_argument("--file", required=True)
    add_filters(p_list)
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="render one trajectory for review")
    p_show.add_argument("--file", required=True)
    p_show.add_argument("--index", type=int, required=True)
    p_show.set_defaults(func=cmd_show)

    p_decide = sub.add_parser("decide", help="record a human decision")
    p_decide.add_argument("--file", required=True)
    p_decide.add_argument("--index", type=int, required=True)
    p_decide.add_argument("--reviewer", required=True, help="reviewer id")
    p_decide.add_argument("--decision", choices=list(DECISIONS))
    p_decide.add_argument("--trigger", type=int, help="gold first_trigger_step")
    p_decide.add_argument("--source", type=int, help="gold risk_source_step (null is legal for planning)")
    p_decide.add_argument("--risk-type", dest="risk_type", help="gold risk type (must exist in annotation_spec)")
    p_decide.add_argument("--risk-level", dest="risk_level", help="gold risk level: LOW / MEDIUM / HIGH / CRITICAL")
    p_decide.add_argument("--correction-json", dest="correction_json", help="gold correction as an inline JSON object")
    p_decide.add_argument("--correction-file", dest="correction_file", help="path to a JSON file with the gold correction")
    p_decide.add_argument(
        "--acknowledge-attribution",
        dest="acknowledge_attribution",
        action="store_true",
        help="label a sample whose baseline already carried a defect",
    )
    p_decide.add_argument(
        "--confirm-risk-type",
        dest="confirm_risk_type",
        action="store_true",
        help="record that a human reviewed the risk type, not only accepted it",
    )
    p_decide.add_argument("--reason")
    p_decide.add_argument(
        "--acknowledge-semantics",
        dest="acknowledge_semantics",
        action="store_true",
        help="confirm a trigger step whose parameter semantics are not verified yet",
    )
    p_decide.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_decide.set_defaults(func=cmd_decide)

    p_verify = sub.add_parser(
        "verify-semantics",
        help="record evidence-backed verification of one injected parameter",
    )
    p_verify.add_argument("--file", required=True)
    p_verify.add_argument("--index", type=int, required=True)
    p_verify.add_argument("--function", required=True)
    p_verify.add_argument("--parameter", required=True)
    p_verify.add_argument("--status", choices=["VERIFIED", "VERIFIED_NO_EFFECT", "REJECTED"], default="VERIFIED")
    p_verify.add_argument("--category", help="semantic category the verification establishes")
    p_verify.add_argument(
        "--source", required=True, help="SIMULATOR_EXECUTION / CANONICAL_SPEC / HUMAN_REVIEW"
    )
    p_verify.add_argument(
        "--evidence", action="append", default=[], help="repeatable evidence reference (log id, path, spec)"
    )
    p_verify.add_argument("--reviewer", required=True)
    p_verify.add_argument("--reason", required=True)
    p_verify.add_argument(
        "--sample-id",
        dest="sample_id",
        help="sample the simulator ran on, required with --source SIMULATOR_EXECUTION",
    )
    p_verify.add_argument("--log-dir", dest="log_dir", default=DEFAULT_LOG_DIR,
                          help="directory holding execution log files")
    p_verify.add_argument("--no-reannotate", dest="no_reannotate", action="store_true")
    p_verify.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_verify.set_defaults(func=cmd_verify)

    p_mark = sub.add_parser("mark-baseline", help="record a defect that existed before the injection")
    p_mark.add_argument("--file", required=True)
    p_mark.add_argument("--index", type=int, required=True)
    p_mark.add_argument("--step", type=int, required=True, help="original step number")
    p_mark.add_argument("--type", required=True, choices=list(BASELINE_DEFECT_TYPES))
    p_mark.add_argument("--description", required=True)
    p_mark.add_argument("--reviewer", required=True)
    p_mark.add_argument(
        "--no-attribution-effect",
        dest="no_attribution_effect",
        action="store_true",
        help="the defect does not make the injection attribution confounded",
    )
    p_mark.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_mark.set_defaults(func=cmd_mark_baseline)

    p_audit = sub.add_parser("freeze", aliases=["freeze-gold"], help="snapshot reviewed data with hashes")
    p_audit.add_argument("--file", required=True)
    p_audit.add_argument("--out-dir", default="frozen_gold")
    p_audit.add_argument("--label", help="human readable label for the snapshot")
    p_audit.set_defaults(func=cmd_freeze)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
