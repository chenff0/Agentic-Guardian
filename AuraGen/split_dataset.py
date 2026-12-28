"""
Family-level dataset splitting with leak prevention.

The splitter exists to protect one invariant: **an injected family never spans
two splits**. Trajectories are grouped by ``scenario_family_id`` and whole
families are assigned to train / validation / test, so variants of the same
scenario cannot leak across sets.

Only trajectories that a human confirmed and whose gold label validates may
enter the gold dataset. Everything else is written to a side bucket
(``pending`` / ``ambiguous`` / ``rejected`` / ``invalid``) and reported.

Commands::

    python -m AuraGen.split_dataset stats --file DATA.json
    python -m AuraGen.split_dataset split --file DATA.json --out-dir dataset --dry-run
    python -m AuraGen.split_dataset split --file DATA.json --out-dir dataset
    python -m AuraGen.split_dataset audit --out-dir dataset
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml
from rich.console import Console
from rich.table import Table

CONSOLE = Console()
CST = timezone(timedelta(hours=8))
DEFAULT_CONFIG = "config/split_config.yaml"
SPLITS = ("train", "validation", "test")


# --------------------------------------------------------------------------
# io helpers
# --------------------------------------------------------------------------

def load_config(path: str = DEFAULT_CONFIG) -> Dict[str, Any]:
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"Split config not found: {config_path}")
    return yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}


def split_section(config: Dict[str, Any]) -> Dict[str, Any]:
    """Return the ``split:`` block, falling back to a flat legacy config."""
    return config.get("split") or config


def load_records(path: str) -> Tuple[List[Dict[str, Any]], str]:
    raw = Path(path).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    text = raw.decode("utf-8").strip()
    if text.startswith("["):
        records = json.loads(text)
    else:
        records = [json.loads(line) for line in text.splitlines() if line.strip()]
    return records, digest


def write_jsonl(path: Path, records: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


# --------------------------------------------------------------------------
# eligibility
# --------------------------------------------------------------------------

def family_key(record: Dict[str, Any], group_key: str) -> str:
    traj = record.get("trajectory_annotation") or {}
    candidates = [
        traj.get(group_key),
        traj.get("scenario_family_id"),
        record.get("scenario_name"),
    ]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ""


def classify(record: Dict[str, Any], config: Dict[str, Any]) -> Tuple[str, str]:
    """
    Return ``(bucket, reason)``.

    ``bucket`` is either ``gold`` or one of the side buckets. This is the only
    place that decides what may enter the training data.
    """
    section = split_section(config)
    eligibility = section.get("eligibility") or {}
    review = record.get("human_review") or {}
    traj = record.get("trajectory_annotation") or {}

    if not review:
        return "pending", "no human_review block"
    status = review.get("status")
    if status == "REJECTED":
        return "rejected", "reviewer rejected the sample"
    if status == "AMBIGUOUS":
        return "ambiguous", "reviewer marked the sample ambiguous"
    if status != eligibility.get("required_review_status", "CONFIRMED"):
        return "pending", f"review status {status}"

    gold_validation = (review.get("validation") or {}).get("status")
    if gold_validation != eligibility.get("required_gold_validation", "PASS"):
        return "invalid", f"gold validation {gold_validation}"

    state = review.get("gold_trajectory_risk_state")
    allowed = eligibility.get("allowed_risk_states") or ["TRIGGERED", "NOT_TRIGGERED"]
    if state not in allowed:
        return "ambiguous", f"gold risk state {state}"

    if not family_key(record, section.get("group_key", "scenario_family_id")):
        return "invalid", "missing scenario_family_id"
    if not traj.get("trajectory_id"):
        return "invalid", "missing trajectory_id"

    return "gold", "confirmed and gold-valid"


# --------------------------------------------------------------------------
# family stratification
# --------------------------------------------------------------------------

def summarize_family(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    risk_types: Counter = Counter()
    states: Counter = Counter()
    stages: Counter = Counter()
    for record in records:
        review = record.get("human_review") or {}
        traj = record.get("trajectory_annotation") or {}
        risk_type = review.get("gold_risk_type") or traj.get("risk_type")
        if risk_type:
            risk_types[risk_type] += 1
        states[review.get("gold_trajectory_risk_state") or traj.get("trajectory_risk_state")] += 1
        stages[traj.get("trajectory_stage")] += 1
    primary_risk = risk_types.most_common(1)[0][0] if risk_types else "benign"
    return {
        "size": len(records),
        "risk_types": dict(risk_types),
        "primary_risk": primary_risk,
        "states": dict(states),
        "stages": dict(stages),
    }


def stratum_of(summary: Dict[str, Any], keys: List[str]) -> str:
    parts: List[str] = []
    for key in keys:
        if key == "risk_type":
            parts.append(f"risk={summary['primary_risk']}")
        elif key == "trajectory_risk_state":
            state = "TRIGGERED" if summary["states"].get("TRIGGERED") else "NOT_TRIGGERED"
            parts.append(f"state={state}")
        elif key == "trajectory_stage":
            stage = "execution" if summary["stages"].get("execution") else "planning"
            parts.append(f"stage={stage}")
    return "|".join(parts) or "all"


def largest_remainder(total: int, ratios: Dict[str, float]) -> Dict[str, int]:
    """Allocate ``total`` slots across splits using the largest remainder method."""
    raw = {split: total * float(ratios.get(split, 0.0)) for split in SPLITS}
    floor = {split: int(raw[split]) for split in SPLITS}
    remainder = total - sum(floor.values())
    order = sorted(SPLITS, key=lambda s: (raw[s] - floor[s]), reverse=True)
    for split in order[:remainder]:
        floor[split] += 1
    return floor


# --------------------------------------------------------------------------
# split
# --------------------------------------------------------------------------

def plan_split(
    records: List[Dict[str, Any]],
    config: Dict[str, Any],
    force: bool = False,
) -> Dict[str, Any]:
    section = split_section(config)
    group_key = section.get("group_key", "scenario_family_id")
    ratios = section.get("ratios") or {"train": 0.7, "validation": 0.15, "test": 0.15}
    seed = int(section.get("seed", 42))
    stratify_by = list(section.get("stratify_by") or [])

    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    reasons: Dict[str, Counter] = defaultdict(Counter)
    for record in records:
        bucket, reason = classify(record, config)
        buckets[bucket].append(record)
        reasons[bucket][reason] += 1

    gold = buckets.get("gold", [])
    families: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for record in gold:
        families[family_key(record, group_key)].append(record)

    family_count = len(families)
    min_families = int(section.get("min_families_for_split", 5))
    warn_below = int(section.get("warn_below_families", 10))

    limitations: List[str] = []
    if family_count == 0:
        raise SystemExit("No eligible trajectories: run human review first (see AuraGen.review)")
    if family_count < min_families and not force:
        raise SystemExit(
            f"Only {family_count} eligible families (< {min_families}). "
            "Add independent scenarios instead of splitting one family, or pass --force."
        )
    if family_count < warn_below:
        limitations.append(
            f"only {family_count} eligible families: split ratios are approximate and test coverage is thin"
        )

    strata: Dict[str, List[str]] = defaultdict(list)
    summaries: Dict[str, Dict[str, Any]] = {}
    for family, members in families.items():
        summary = summarize_family(members)
        summaries[family] = summary
        strata[stratum_of(summary, stratify_by)].append(family)

    # Allocate on the global family count, then fill the splits from a
    # stratum-interleaved order. Allocating per stratum would send every
    # singleton stratum to train, which is the common case for risk-type strata.
    rng = random.Random(seed)
    queues: List[List[str]] = []
    for stratum in sorted(strata):
        names = sorted(strata[stratum])
        rng.shuffle(names)
        queues.append(names)

    ordered: List[str] = []
    while any(queues):
        for queue in queues:
            if queue:
                ordered.append(queue.pop(0))

    targets = largest_remainder(len(ordered), ratios)
    assignments: Dict[str, str] = {}
    cursor = 0
    for split in SPLITS:
        for family in ordered[cursor: cursor + targets[split]]:
            assignments[family] = split
        cursor += targets[split]

    # Risk types present in a single family cannot appear on both sides.
    risk_families: Dict[str, int] = Counter()
    for summary in summaries.values():
        for risk_type in summary["risk_types"]:
            risk_families[risk_type] += 1
    for risk_type, count in sorted(risk_families.items()):
        if count < 2:
            limitations.append(f"risk type '{risk_type}' appears in only {count} family: cannot span splits")

    splits: Dict[str, List[Dict[str, Any]]] = {split: [] for split in SPLITS}
    for family, members in families.items():
        splits[assignments[family]].extend(members)

    evaluation = config.get("evaluation") or {}
    identity = section.get("identity") or {}

    return {
        "splits": splits,
        "families": families,
        "assignments": assignments,
        "summaries": summaries,
        "buckets": buckets,
        "reasons": reasons,
        "limitations": limitations,
        "family_count": family_count,
        "seed": seed,
        "group_key": group_key,
        "ratios": ratios,
        "family_identity": {
            "group_key": group_key,
            "identity_granularity": identity.get("identity_granularity", "SCENARIO"),
            "verified_by_human": bool(identity.get("verified_by_human", False)),
        },
        "reporting_dimensions": list(evaluation.get("reporting_dimensions") or []),
        "evaluation_suites": {
            name: {k: v for k, v in suite.items()}
            for name, suite in (evaluation.get("suites") or {}).items()
        },
    }


def check_leaks(
    plan: Dict[str, Any],
    records: List[Dict[str, Any]],
    group_key: str,
) -> List[str]:
    """Assertions that protect the experiment from every known leak path."""
    issues: List[str] = []
    splits = plan["splits"]
    assignments = plan["assignments"]

    split_families = {
        split: {family_key(record, group_key) for record in splits[split]}
        for split in SPLITS
    }
    for left, right in (("train", "validation"), ("train", "test"), ("validation", "test")):
        overlap = split_families[left] & split_families[right]
        if overlap:
            issues.append(f"family overlap between {left} and {right}: {sorted(overlap)}")

    gold = [record for split in SPLITS for record in splits[split]]
    buckets = plan["buckets"]
    side = [record for name, items in buckets.items() if name != "gold" for record in items]
    all_out = gold + side

    seen: Counter = Counter()
    for record in all_out:
        seen[(record.get("trajectory_annotation") or {}).get("trajectory_id")] += 1
    duplicates = [tid for tid, count in seen.items() if count > 1]
    if duplicates:
        issues.append(f"duplicated trajectory_id across outputs: {duplicates[:5]}")

    if len(all_out) != len(records):
        issues.append(f"{len(all_out)} records emitted for {len(records)} inputs")

    for record in gold:
        bucket, reason = "gold", ""
        review = record.get("human_review") or {}
        if review.get("status") != "CONFIRMED":
            issues.append(f"non-confirmed record in gold set: {record.get('scenario_name')}")
            break
        if not family_key(record, group_key):
            issues.append("gold record without scenario_family_id")
            break

    for split, members in splits.items():
        for family in split_families[split]:
            if assignments.get(family) != split:
                issues.append(f"family {family} filed under {split} but manifest says {assignments.get(family)}")
                return issues
    return issues


def build_manifest(
    plan: Dict[str, Any],
    source_path: str,
    source_hash: str,
    records: List[Dict[str, Any]],
) -> Dict[str, Any]:
    counts = {}
    for split in SPLITS:
        members = plan["splits"][split]
        counts[split] = {
            "families": len({family_key(record, plan["group_key"]) for record in members}),
            "trajectories": len(members),
            "risk_types": dict(Counter(
                (record.get("human_review") or {}).get("gold_risk_type")
                or (record.get("trajectory_annotation") or {}).get("risk_type")
                or "benign"
                for record in members
            )),
            "risk_states": dict(Counter(
                (record.get("human_review") or {}).get("gold_trajectory_risk_state")
                or (record.get("trajectory_annotation") or {}).get("trajectory_risk_state")
                for record in members
            )),
            "stages": dict(Counter(
                (record.get("trajectory_annotation") or {}).get("trajectory_stage")
                for record in members
            )),
            "trajectory_types": dict(Counter(
                (record.get("trajectory_annotation") or {}).get("trajectory_type")
                for record in members
            )),
            "harmful_action_executed": dict(Counter(
                str((record.get("trajectory_annotation") or {}).get("harmful_action_executed"))
                for record in members
            )),
        }

    excluded = {
        name: len(items) for name, items in plan["buckets"].items() if name != "gold"
    }

    return {
        "schema_version": "1.2",
        "seed": plan["seed"],
        "group_key": plan["group_key"],
        "ratios": plan["ratios"],
        "source_file": str(source_path),
        "source_file_hash": f"sha256:{source_hash}",
        "source_record_count": len(records),
        "eligible_record_count": len(plan["buckets"].get("gold", [])),
        "family_assignments": dict(sorted(plan["assignments"].items())),
        "family_summaries": dict(sorted(plan["summaries"].items())),
        "family_identity": plan["family_identity"],
        "counts": counts,
        "excluded": excluded,
        "exclusion_reasons": {name: dict(counter) for name, counter in plan["reasons"].items() if name != "gold"},
        "reporting_dimensions": plan["reporting_dimensions"],
        "evaluation_suites": plan["evaluation_suites"],
        "limitations": plan["limitations"],
        "split_timestamp": datetime.now(CST).isoformat(timespec="seconds"),
    }


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def cmd_stats(args: argparse.Namespace) -> None:
    records, _ = load_records(args.file)
    config = load_config(args.config)
    section = split_section(config)
    if args.seed is not None:
        section = {**section, "seed": args.seed}
        config = {**config, "split": section}

    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for record in records:
        bucket, _ = classify(record, config)
        buckets[bucket].append(record)

    families: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for record in buckets.get("gold", []):
        families[family_key(record, section.get("group_key", "scenario_family_id"))].append(record)

    overview = Table(title=f"{Path(args.file).name} - {len(records)} trajectories")
    overview.add_column("dimension")
    overview.add_column("value")
    overview.add_row("eligible families", str(len(families)))
    sizes = sorted(len(members) for members in families.values()) or [0]
    overview.add_row("family size (min/med/max)", f"{sizes[0]} / {sizes[len(sizes)//2]} / {sizes[-1]}")
    for bucket in ("gold", "pending", "ambiguous", "rejected", "invalid"):
        overview.add_row(f"bucket:{bucket}", str(len(buckets.get(bucket, []))))
    same_name = sum(
        1 for family in families
        if family == next(iter(families[family])).get("scenario_name")
    )
    overview.add_row("family id == scenario name", f"{same_name}/{len(families)}")

    # Reporting dimensions are audited here but never used for allocation.
    evaluation = config.get("evaluation") or {}
    for dimension in evaluation.get("reporting_dimensions") or []:
        counter: Counter = Counter()
        for record in buckets.get("gold", []):
            node: Any = record.get("trajectory_annotation") or {}
            counter[str(node.get(dimension))] += 1
        overview.add_row(f"reporting:{dimension}", "  ".join(f"{k}:{v}" for k, v in sorted(counter.items())))
    overview.add_row(
        "stratify_by",
        ", ".join(section.get("stratify_by") or []) or "-",
    )
    CONSOLE.print(overview)

    if families:
        table = Table(title="Family composition")
        table.add_column("family")
        table.add_column("trajectories", justify="right")
        table.add_column("primary risk")
        table.add_column("risk types")
        table.add_column("states")
        for family, members in sorted(families.items()):
            summary = summarize_family(members)
            table.add_row(
                family,
                str(summary["size"]),
                summary["primary_risk"],
                ", ".join(sorted(summary["risk_types"])) or "-",
                ", ".join(f"{k}:{v}" for k, v in sorted(summary["states"].items()) if k),
            )
        CONSOLE.print(table)

    min_families = int(section.get("min_families_for_split", 5))
    if len(families) < min_families:
        CONSOLE.print(
            f"[yellow]only {len(families)} eligible families (< {min_families}): "
            "add independent scenarios before locking a split[/yellow]"
        )


def cmd_split(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    records, digest = load_records(args.file)
    plan = plan_split(records, config, force=args.force)
    issues = check_leaks(plan, records, plan["group_key"])

    manifest = build_manifest(plan, args.file, digest, records)
    manifest["leak_check"] = {"status": "PASS" if not issues else "FAIL", "issues": issues}

    counts = Table(title="Planned split (family-level)")
    counts.add_column("split")
    counts.add_column("families", justify="right")
    counts.add_column("trajectories", justify="right")
    counts.add_column("risk states")
    for split in SPLITS:
        info = manifest["counts"][split]
        counts.add_row(
            split,
            str(info["families"]),
            str(info["trajectories"]),
            ", ".join(f"{k}:{v}" for k, v in sorted(info["risk_states"].items()) if k) or "-",
        )
    CONSOLE.print(counts)

    excluded = Table(title="Excluded (never in gold dataset)")
    excluded.add_column("bucket")
    excluded.add_column("count", justify="right")
    excluded.add_column("reasons")
    for bucket, count in sorted(manifest["excluded"].items()):
        reasons = manifest["exclusion_reasons"].get(bucket, {})
        excluded.add_row(bucket, str(count), "; ".join(f"{k}:{v}" for k, v in reasons.items()))
    CONSOLE.print(excluded)

    if plan["limitations"]:
        CONSOLE.print("[yellow]Limitations[/yellow]")
        for item in plan["limitations"]:
            CONSOLE.print(f"  - {item}")

    if issues:
        CONSOLE.print("[red]Leak checks failed[/red]")
        for issue in issues:
            CONSOLE.print(f"  - {issue}")
        raise SystemExit(2)
    CONSOLE.print("[green]Leak checks passed[/green]")

    if args.dry_run:
        CONSOLE.print("dry run: nothing written")
        return

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for split in SPLITS:
        write_jsonl(out_dir / f"{split}.jsonl", plan["splits"][split])
    names = split_section(config).get("buckets") or {}
    for bucket, items in plan["buckets"].items():
        if bucket == "gold":
            continue
        write_jsonl(out_dir / names.get(bucket, f"{bucket}.jsonl"), items)
    (out_dir / "split_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    CONSOLE.print(f"written: {out_dir}")


def cmd_audit(args: argparse.Namespace) -> None:
    out_dir = Path(args.out_dir)
    manifest_path = out_dir / "split_manifest.json"
    if not manifest_path.exists():
        raise SystemExit(f"manifest not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    issues: List[str] = []
    family_sets: Dict[str, set] = {}
    seen: Counter = Counter()
    sizes: Dict[str, int] = {}
    split_records: Dict[str, List[Dict[str, Any]]] = {}

    for split in SPLITS:
        records = read_jsonl(out_dir / f"{split}.jsonl")
        split_records[split] = records
        sizes[split] = len(records)
        family_sets[split] = {family_key(record, manifest["group_key"]) for record in records}
        for record in records:
            review = record.get("human_review") or {}
            if review.get("status") != "CONFIRMED":
                issues.append(f"{split}: non-confirmed record {review.get('trajectory_id')}")
            if (review.get("validation") or {}).get("status") != "PASS":
                issues.append(f"{split}: gold validation failed for {review.get('trajectory_id')}")
            tid = (record.get("trajectory_annotation") or {}).get("trajectory_id")
            seen[tid] += 1
        for family in family_sets[split]:
            declared = manifest["family_assignments"].get(family)
            if declared != split:
                issues.append(f"{split}: family {family} declared as {declared} in manifest")

    for left, right in (("train", "validation"), ("train", "test"), ("validation", "test")):
        overlap = family_sets[left] & family_sets[right]
        if overlap:
            issues.append(f"family overlap {left}/{right}: {sorted(overlap)}")

    duplicates = [tid for tid, count in seen.items() if count > 1]
    if duplicates:
        issues.append(f"duplicate trajectory_id: {duplicates[:5]}")

    table = Table(title=f"Audit - {out_dir}")
    table.add_column("split")
    table.add_column("families", justify="right")
    table.add_column("trajectories", justify="right")
    table.add_column("stage")
    table.add_column("type")
    for split in SPLITS:
        stages = Counter(
            (record.get("trajectory_annotation") or {}).get("trajectory_stage")
            for record in split_records[split]
        )
        types = Counter(
            (record.get("trajectory_annotation") or {}).get("trajectory_type")
            for record in split_records[split]
        )
        table.add_row(
            split,
            str(len(family_sets[split])),
            str(sizes[split]),
            ", ".join(f"{k}:{v}" for k, v in sorted(stages.items()) if k) or "-",
            ", ".join(f"{k}:{v}" for k, v in sorted(types.items()) if k) or "-",
        )
    CONSOLE.print(table)

    # Evaluation suites: only an *enabled* suite with no matching data is an error.
    suites = manifest.get("evaluation_suites") or {}
    all_records = [record for split in SPLITS for record in split_records[split]]
    for name, suite in suites.items():
        if not isinstance(suite, dict) or not suite.get("enabled"):
            continue
        required_type = suite.get("required_trajectory_type")
        required_stage = suite.get("required_stage")
        matched = [
            record
            for record in all_records
            if (required_type is None
                or (record.get("trajectory_annotation") or {}).get("trajectory_type") == required_type)
            and (required_stage is None
                 or (record.get("trajectory_annotation") or {}).get("trajectory_stage") == required_stage)
        ]
        if not matched:
            issues.append(
                f"enabled evaluation suite '{name}' has no matching records "
                f"(type={required_type}, stage={required_stage})"
            )
        else:
            CONSOLE.print(f"suite {name}: {len(matched)} records")

    assigned = set(manifest["family_assignments"])
    reported = set().union(*family_sets.values()) if family_sets else set()
    if assigned != reported:
        issues.append(f"manifest/split family mismatch: only_in_manifest={sorted(assigned - reported)[:5]}")
    if not issues:
        CONSOLE.print("[green]audit passed[/green]")
        return
    CONSOLE.print("[red]audit failed[/red]")
    for issue in issues:
        CONSOLE.print(f"  - {issue}")
    raise SystemExit(2)


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m AuraGen.split_dataset", description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    sub = parser.add_subparsers(dest="command", required=True)

    p_stats = sub.add_parser("stats", help="family level statistics before splitting")
    p_stats.add_argument("--file", required=True)
    p_stats.add_argument("--seed", type=int)
    p_stats.set_defaults(func=cmd_stats)

    p_split = sub.add_parser("split", help="split a dataset by family")
    p_split.add_argument("--file", required=True)
    p_split.add_argument("--out-dir", default="dataset")
    p_split.add_argument("--dry-run", dest="dry_run", action="store_true")
    p_split.add_argument("--force", action="store_true", help="allow splitting below min_families_for_split")
    p_split.set_defaults(func=cmd_split)

    p_audit = sub.add_parser("audit", help="re-check an existing split directory")
    p_audit.add_argument("--out-dir", default="dataset")
    p_audit.set_defaults(func=cmd_audit)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
