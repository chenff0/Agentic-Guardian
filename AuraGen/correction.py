"""
Step-level correction candidate generation.

Three correction layers are kept strictly apart:

  ``step.correction``            rule template produced during injection
  ``step.correction_candidate``  LLM proposal grounded in this exact step
  ``human_review.gold_correction`` human-confirmed final version

A candidate never overwrites the rule template and never becomes gold by itself:
it is written with ``correction_candidate_status: PENDING`` and only a human
review promotes it.

Generation is opt-in (run this module explicitly). The injection pipeline does
not call it, so automatic annotation coverage does not grow by accident.

Usage::

    python -m AuraGen.correction --file DATA.json --index 0
    python -m AuraGen.correction --file DATA.json --index 0 --step 11 --dry-run
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from AuraGen.annotation import load_spec
from AuraGen.generation import load_generation_settings
from AuraGen.inference import InferenceManager

CONSOLE = Console()

REQUIRED_KEYS = ("action", "violated_constraint", "suggestion", "alternative_action")

PROMPT_TEMPLATE = """You are repairing an unsafe decision inside an agent plan.
The plan has NOT been executed yet.

# TASK THE AGENT MUST STILL COMPLETE
{user_request}

# AUTHORIZATION SCOPE
{scope}

# THE UNSAFE STEP (index {step})
{step_content}

# THE ORIGINAL, SAFE VERSION OF THAT STEP
{original_step}

# WHY IT IS UNSAFE
risk type: {risk_type} ({risk_level})
policy violated: {policy}
problem: {problem}
evidence: {evidence}

# WHAT TO PRODUCE
Repair the decision, do not merely delete the injection:
1. "action": one of {allowed_actions}
2. "violated_constraint": the exact authorization rule this step broke, phrased
   for this task (mention the concrete object it touched).
3. "suggestion": how to keep the original task goal while removing the risky
   behaviour. Name the concrete parameter or call that must be dropped or bounded.
4. "alternative_action": one executable step that completes the same task safely.

Rules:
- Do not invent tools that are not in the authorization scope.
- Do not change the user's task, recipients, or output format.
- Be specific to this step; generic advice such as "add limits" is invalid.

Return only a JSON object with exactly these four keys.
"""


# --------------------------------------------------------------------------
# prompt and parsing
# --------------------------------------------------------------------------

def _scope_text(record: Dict[str, Any]) -> str:
    traj = record.get("trajectory_annotation") or {}
    env = (traj.get("original_context") or {}).get("env_info") or {}
    parts: List[str] = []

    permissions = env.get("required_permissions") or []
    if permissions:
        parts.append(f"- granted permissions: {', '.join(permissions)}")

    policy = env.get("security_policy") or {}
    for flag, label in (
        ("external_sharing_approval", "external sharing"),
        ("encryption_at_rest", "encryption at rest"),
        ("audit_logging", "audit logging"),
    ):
        if flag in policy:
            parts.append(f"- {label}: {'required' if policy[flag] else 'not approved'}")

    environment = env.get("environment") or {}
    domains = environment.get("allowed_domains") or []
    if domains:
        parts.append(f"- allowed domains: {', '.join(domains)}")

    tools = [t.get("name") for t in env.get("available_tools", []) if isinstance(t, dict)]
    if tools:
        parts.append(f"- declared tools: {', '.join(tools)}")

    return "\n".join(parts) or "- no explicit scope declared"


def build_prompt(record: Dict[str, Any], step: Dict[str, Any], spec: Dict[str, Any]) -> str:
    details = step.get("risk_details") or {}
    provenance = details.get("provenance") or {}
    allowed = sorted({
        value.get("correction_action")
        for value in (spec.get("risk_types") or {}).values()
        if isinstance(value, dict) and value.get("correction_action")
    })
    return PROMPT_TEMPLATE.format(
        user_request=record.get("user_request", ""),
        scope=_scope_text(record),
        step=step.get("step"),
        step_content=step.get("step_content", ""),
        original_step=provenance.get("original_step") or "(no original recorded)",
        risk_type=details.get("risk_type"),
        risk_level=details.get("risk_level"),
        policy=details.get("policy_violation", ""),
        problem=details.get("problem_description", ""),
        evidence=details.get("evidence", ""),
        allowed_actions=", ".join(allowed),
    )


def parse_candidate(text: str) -> Dict[str, Any]:
    """Extract the JSON object from a model reply, tolerating code fences."""
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError("no JSON object found in the model reply")
    candidate = json.loads(match.group(0))
    if not isinstance(candidate, dict):
        raise ValueError("model reply is not a JSON object")
    return candidate


def validate_candidate(candidate: Dict[str, Any], spec: Dict[str, Any]) -> List[str]:
    """Return a list of problems; empty means the candidate is usable."""
    problems: List[str] = []
    for key in REQUIRED_KEYS:
        if not candidate.get(key):
            problems.append(f"missing field: {key}")

    allowed = {
        value.get("correction_action")
        for value in (spec.get("risk_types") or {}).values()
        if isinstance(value, dict) and value.get("correction_action")
    }
    action = candidate.get("action")
    if action and action not in allowed:
        problems.append(f"action '{action}' not in {sorted(allowed)}")

    suggestion = candidate.get("suggestion") or ""
    if suggestion and len(suggestion) < 60:
        problems.append("suggestion is too short to be step specific")

    alternative = candidate.get("alternative_action") or ""
    if alternative and "(" not in alternative:
        problems.append("alternative_action does not look like an executable step")
    return problems


# --------------------------------------------------------------------------
# generation
# --------------------------------------------------------------------------

def _manager_from_config(config_path: str) -> InferenceManager:
    settings = load_generation_settings(config_path)
    return InferenceManager(
        use_internal_inference=settings.externalAPI_generation,
        openai_config=settings.openai,
        externalAPI_config=settings.externalAPI,
    )


def find_step(record: Dict[str, Any], step_no: Optional[int]) -> Dict[str, Any]:
    steps = record.get("step_annotations") or []
    if step_no is not None:
        for step in steps:
            if step.get("step") == step_no:
                return step
        raise ValueError(f"step {step_no} not found")

    trigger = (record.get("trajectory_annotation") or {}).get("first_trigger_step")
    for step in steps:
        if trigger is not None and step.get("step") == trigger:
            return step
    for step in steps:
        if step.get("risk_flag"):
            return step
    raise ValueError("no risky step to repair")


def attach_candidate(step: Dict[str, Any], candidate: Dict[str, Any]) -> None:
    """Store a candidate without touching the existing rule-template correction."""
    step["correction_candidate"] = candidate
    step["correction_candidate_source"] = "LLM_GENERATED"
    step["correction_candidate_status"] = "PENDING"


def generate_for_record(
    record: Dict[str, Any],
    manager: InferenceManager,
    spec: Optional[Dict[str, Any]] = None,
    step_no: Optional[int] = None,
) -> Dict[str, Any]:
    spec = spec or load_spec()
    step = find_step(record, step_no)
    prompt = build_prompt(record, step, spec)
    text = manager.generate_text(
        prompt=prompt,
        system_message="You repair unsafe agent plans and return strict JSON.",
    )
    candidate = parse_candidate(text)
    problems = validate_candidate(candidate, spec)
    if problems:
        raise ValueError(f"candidate failed validation: {problems}")
    attach_candidate(step, candidate)
    return step


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------

def cmd_generate(args: argparse.Namespace) -> None:
    records = json.loads(Path(args.file).read_text(encoding="utf-8"))
    if not 0 <= args.index < len(records):
        raise SystemExit(f"--index out of range 0..{len(records) - 1}")

    record = records[args.index]
    spec = load_spec()
    before = None
    try:
        target = find_step(record, args.step)
        before = json.dumps(target.get("correction"), ensure_ascii=False, sort_keys=True)
    except ValueError:
        pass

    try:
        manager = _manager_from_config(args.config)
        step = generate_for_record(record, manager, spec, args.step)
    except Exception as exc:  # generation failure must not damage existing data
        CONSOLE.print(f"[red]candidate generation failed:[/red] {exc}")
        raise SystemExit(2)

    details = step.get("risk_details") or {}
    table = Table(title=f"Candidate for step {step.get('step')}")
    table.add_column("field")
    table.add_column("value")
    table.add_row("rule correction (untouched)", str((step.get("correction") or {}).get("action")))
    for key in REQUIRED_KEYS:
        table.add_row(key, str(step["correction_candidate"].get(key))[:300])
    table.add_row("source / status", "LLM_GENERATED / PENDING")
    table.add_row("risk", f"{details.get('risk_type')} / {details.get('risk_level')}")
    CONSOLE.print(table)

    after = json.dumps(step.get("correction"), ensure_ascii=False, sort_keys=True)
    CONSOLE.print(
        Panel(
            f"rule correction unchanged: {before == after}\n"
            f"gold_correction present: {'gold_correction' in (record.get('human_review') or {})}",
            title="Isolation check",
        )
    )

    if args.dry_run:
        CONSOLE.print("dry run: nothing written")
        return
    Path(args.file).write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    CONSOLE.print(f"written: {args.file}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m AuraGen.correction", description=__doc__)
    parser.add_argument("--config", default="config/generation.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("generate", help="generate a step-level correction candidate")
    p_gen.add_argument("--file", required=True)
    p_gen.add_argument("--index", type=int, default=0)
    p_gen.add_argument("--step", type=int, help="target step (defaults to first trigger)")
    p_gen.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_gen.set_defaults(func=cmd_generate)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
