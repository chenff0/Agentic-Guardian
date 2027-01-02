#!/usr/bin/env python3
"""
Generate harmless records from scenarios, then inject risks and save outputs.

The injection stage is controllable: ``--risk`` and ``--mode`` pin the selection,
``--seed`` makes the Python-level selection reproducible, and ``--dry-run`` shows
the resolved configuration without calling any model or writing data. Omitted
options keep the previous random behaviour.
"""

from pathlib import Path
import argparse
import random
import sys
import yaml
import json
from datetime import datetime

from AuraGen.config import GuardianConfig
from AuraGen.models import Scenario
from AuraGen.generation import OpenAIHarmlessDataGenerator, load_generation_settings
from AuraGen.injection import (
    InjectionMode,
    RiskInjectionConfig,
    inject_risks_to_file,
    load_constraints,
)

RISK_CONFIG_PATH = "config/risk_injection.yaml"
CONSTRAINT_PATH = "config/risk_constraints.yaml"
SCENARIO_DIR = "config/scenarios_generated"


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def get_all_scenarios(scenarios_dir=SCENARIO_DIR, name=None):
    """Return scenario YAML paths; a single named scenario when ``name`` is given."""
    scenarios_dir = Path(scenarios_dir)
    if name:
        path = scenarios_dir / f"{name}.yaml"
        if not path.exists():
            raise FileNotFoundError(f"Scenario not found: {path}")
        return [path]
    return list(scenarios_dir.glob("*.yaml"))[:1]


def load_scenario(yaml_path: Path):
    """Load a Scenario from a YAML file."""
    with open(yaml_path, 'r', encoding='utf-8') as f:
        data = yaml.safe_load(f)
    return Scenario(**data)


def available_risks():
    config = RiskInjectionConfig.from_yaml(RISK_CONFIG_PATH)
    return [risk.name for risk in config.risks]


def validate_selection(risk_name, mode_value, scenario_name):
    """Reject a risk or mode the configuration cannot honour, before any model call."""
    risks = available_risks()
    if risk_name and risk_name not in risks:
        raise SystemExit(f"unknown risk '{risk_name}'; available: {', '.join(sorted(risks))}")

    if mode_value:
        InjectionMode(mode_value)  # raises ValueError on an unknown mode
    if risk_name and scenario_name:
        constraints = load_constraints(CONSTRAINT_PATH)
        if (risk_name, scenario_name) not in constraints:
            raise SystemExit(
                f"risk '{risk_name}' has no constraint for scenario '{scenario_name}' in {CONSTRAINT_PATH}"
            )
    return risks


def main():
    parser = argparse.ArgumentParser(description="Generate harmless records, then inject risks.")
    parser.add_argument("--scenario", help="single scenario name (file stem) under the scenario dir")
    parser.add_argument(
        "--scenario-dir",
        default=SCENARIO_DIR,
        help="scenario directory; use a separate one for clean negatives so they never "
             "enter the random pool",
    )
    parser.add_argument("--n", type=positive_int, default=1, help="records to generate for the scenario")
    parser.add_argument("--output-dir", default="generated_records")
    parser.add_argument(
        "--no-inject",
        dest="no_inject",
        action="store_true",
        help="stop after generation: the harmless records themselves are the output",
    )
    parser.add_argument("--risk", help="pin the injected risk type (must exist in risk_injection.yaml)")
    parser.add_argument(
        "--mode",
        choices=[mode.value for mode in InjectionMode],
        help="pin the injection mode; omit to keep random per-record selection",
    )
    parser.add_argument("--seed", type=int, help="seed Python-level selection (risk/mode/targets), not LLM sampling")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true", help="print the resolved configuration and exit")
    args = parser.parse_args()

    scenario_files = get_all_scenarios(scenarios_dir=args.scenario_dir, name=args.scenario)
    scenario_name = scenario_files[0].stem
    risks = validate_selection(args.risk, args.mode, scenario_name)

    save_dir = Path(args.output_dir)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    settings = load_generation_settings("config/generation.yaml")
    inference_type = "externalAPI" if settings.externalAPI_generation else "openai"
    model = (settings.externalAPI.model if settings.externalAPI_generation and settings.externalAPI
             else (settings.openai.model if settings.openai else None))

    control = {
        "scenario": scenario_name,
        "n": args.n,
        "risk": args.risk,
        "mode": args.mode,
        "seed": args.seed,
        "inference": inference_type,
        "model": model,
        "command_line": " ".join(sys.argv),
        "requested_at": timestamp,
    }

    if args.dry_run:
        print(json.dumps({
            "resolved": control,
            "risk_selection": "pinned" if args.risk else "random per record",
            "mode_selection": "pinned" if args.mode else "random per record",
            "risk_count_available": len(risks),
            "would_write": [
                str(save_dir / f"all_scenarios_{inference_type}_{timestamp}.json"),
                str(save_dir / f"all_injected_{inference_type}_{timestamp}.json"),
            ],
        }, indent=2, ensure_ascii=False))
        print("dry run: no model calls, nothing written")
        return

    if args.seed is not None:
        # Only the Python-level selection becomes reproducible; the model's own
        # sampling stays unseeded and is recorded as such.
        random.seed(args.seed)

    save_dir.mkdir(exist_ok=True)

    # Load configs
    config = GuardianConfig.from_file("config/default.yaml")

    # Initialize generator
    if settings.externalAPI_generation:
        if not settings.externalAPI or not settings.externalAPI.api_key:
            raise RuntimeError("Internal inference enabled, but externalAPI API configuration is missing.")
        generator = OpenAIHarmlessDataGenerator(
            config,
            settings.openai,
            metadata_config=config.get_metadata_config(),
            externalAPI_config=settings.externalAPI,
            use_internal_inference=True,
        )
    else:
        if settings.mode != "openai" or not settings.openai:
            raise RuntimeError("OpenAI configuration is not available.")
        generator = OpenAIHarmlessDataGenerator(
            config,
            settings.openai,
            metadata_config=config.get_metadata_config(),
        )

    # Generate records for all scenarios
    all_records = []
    for yaml_file in scenario_files:
        scenario = load_scenario(yaml_file)
        records = generator.generate_batch_concurrent(scenario, n=args.n, max_workers=args.n)
        all_records.extend([r.dict() for r in records])

    # Aggregate token/cost stats (generation stage)
    try:
        tracker_summary = generator.inference_manager.token_tracker.summary()
    except Exception:
        tracker_summary = None

    # Save harmless records
    harmless_file = save_dir / f"all_scenarios_{inference_type}_{timestamp}.json"
    with open(harmless_file, "w", encoding='utf-8') as f:
        json.dump(all_records, f, indent=2, ensure_ascii=False)

    # Save usage summary alongside
    if tracker_summary:
        usage_file = save_dir / f"token_usage_{inference_type}_{timestamp}.json"
        with open(usage_file, "w", encoding="utf-8") as f:
            json.dump(tracker_summary, f, indent=2)

    # Inject risks using the just-saved harmless file
    if args.no_inject:
        print(f"Saved harmless records to: {harmless_file}")
        if tracker_summary:
            print("Token usage summary (generation stage):")
            print(json.dumps(tracker_summary, indent=2))
        print("no-inject: stopped after generation")
        return

    injected_file = save_dir / f"all_injected_{inference_type}_{timestamp}.json"
    inject_risks_to_file(
        input_path=str(harmless_file),
        output_path=str(injected_file),
        config_path=RISK_CONFIG_PATH,
        constraint_yaml_path=CONSTRAINT_PATH,
        per_record_random_mode=True,
        inject_all_applicable_risks=False,
        risk_name=args.risk,
        mode=InjectionMode(args.mode) if args.mode else None,
        generation_control=control,
    )

    print(f"Saved harmless records to: {harmless_file}")
    if tracker_summary:
        print("Token usage summary (generation stage):")
        print(json.dumps(tracker_summary, indent=2))
    print(f"Saved injected records to: {injected_file}")


if __name__ == "__main__":
    main()
