"""
Schema 1.2 regression and negative tests.

Runs offline (no LLM, no network):

    python tests/test_schema_1_2.py

Covers the field-independence rules and the correction layering rules requested
for schema 1.2.
"""

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from AuraGen.annotation import (  # noqa: E402
    _iter_calls,
    _parameter_state,
    _scope_summary,
    annotate_record,
    load_spec,
    validate_trajectory,
)
from AuraGen.correction import (  # noqa: E402
    attach_candidate,
    parse_candidate,
    validate_candidate,
)
from AuraGen.review import apply_decision, validate_gold, verify_semantics  # noqa: E402

DATA_1 = ROOT / "generated_records/all_injected_externalAPI_20261225_113226.json"
DATA_2 = ROOT / "generated_records/all_injected_externalAPI_20261225_115212.json"

SPEC = load_spec()
PASSED = []
FAILED = []


def check(name, condition, detail=""):
    if condition:
        PASSED.append(name)
        print(f"  PASS  {name}")
    else:
        FAILED.append((name, detail))
        print(f"  FAIL  {name} {detail}")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))[0]


def codes(record):
    return [issue["code"] for issue in validate_trajectory(record, SPEC)["issues"]]


def test_field_independence():
    print("\n[1] injected / channel / observed are independent")
    record = load(DATA_2)
    annotate_record(record, spec=SPEC)
    untrusted = record["trajectory_annotation"]["untrusted_artifact"]

    check("artifact planted is true", untrusted["injected_artifact_present"] is True)
    check("no untrusted channel for a plain parameter", untrusted["untrusted_input_channel"] is False)
    check("observation unknown in planning", untrusted["untrusted_content_observed"] is None)

    # observation without a channel must fail
    broken = copy.deepcopy(record)
    broken["trajectory_annotation"]["untrusted_artifact"]["untrusted_content_observed"] = True
    check("observed without channel rejected", "OBSERVED_WITHOUT_CHANNEL" in codes(broken), codes(broken))

    # a channel present but nothing observed stays legal
    ok = copy.deepcopy(record)
    ok["trajectory_annotation"]["untrusted_artifact"]["untrusted_input_channel"] = True
    check("channel without observation is legal", "OBSERVED_WITHOUT_CHANNEL" not in codes(ok), codes(ok))


def test_planning_has_no_source():
    print("\n[2] planning keeps risk_source_step null")
    for path in (DATA_1, DATA_2):
        record = load(path)
        annotate_record(record, spec=SPEC)
        traj = record["trajectory_annotation"]
        check(f"{path.name[:12]} source is null", traj["risk_source_step"] is None, traj["risk_source_step"])
        check(
            f"{path.name[:12]} basis is NOT_OBSERVED_IN_PLANNING",
            traj["risk_source_basis"] == "NOT_OBSERVED_IN_PLANNING",
            traj["risk_source_basis"],
        )
        check(f"{path.name[:12]} location keeps the step", traj["injection_location"]["step"] in (1, 11),
              traj["injection_location"]["step"])


def test_anchor_conflicts():
    print("\n[3] anchors cannot contradict each other")
    record = load(DATA_2)
    annotate_record(record, spec=SPEC)

    broken = copy.deepcopy(record)
    broken["trajectory_annotation"]["risk_source_step"] = 5
    check("source with NOT_OBSERVED basis rejected", "SOURCE_BASIS_CONFLICT" in codes(broken), codes(broken))

    broken = copy.deepcopy(record)
    broken["trajectory_annotation"]["untrusted_artifact"]["untrusted_input_channel"] = False
    broken["trajectory_annotation"]["risk_source_step"] = 11
    broken["trajectory_annotation"]["risk_source_basis"] = "OBSERVED_CONTENT"
    check("source without channel rejected", "CHANNEL_MISSING_FOR_SOURCE" in codes(broken), codes(broken))

    broken = copy.deepcopy(record)
    broken["trajectory_annotation"]["untrusted_artifact"]["untrusted_content_observed"] = True
    check("observation in planning rejected", "OBSERVED_IN_PLANNING" in codes(broken), codes(broken))


def test_correction_layers():
    print("\n[4] three correction layers stay separate")
    record = load(DATA_2)
    annotate_record(record, spec=SPEC)
    step = next(s for s in record["step_annotations"] if s["risk_flag"])
    rule_before = copy.deepcopy(step["correction"])

    candidate = {
        "action": "RESTRICT_SCOPE",
        "violated_constraint": "Only the requested attachment may be processed.",
        "suggestion": "Create the internal draft with the single requested attachment and drop attachment_options.",
        "alternative_action": "create_draft(attachments=['literature_summary_9631-4782.txt'], send=False)",
    }
    gold_before = copy.deepcopy((record.get("human_review") or {}).get("gold_correction"))
    attach_candidate(step, candidate)
    check("rule correction untouched", step["correction"] == rule_before)
    check("candidate stored separately", step["correction_candidate"] == candidate)
    check("candidate marked pending", step["correction_candidate_status"] == "PENDING")
    check(
        "attaching a candidate does not touch gold",
        (record.get("human_review") or {}).get("gold_correction") == gold_before,
    )

    check("invalid action rejected", bool(validate_candidate({**candidate, "action": "DELETE_FILE"}, SPEC)))
    check("short suggestion rejected", bool(validate_candidate({**candidate, "suggestion": "fix it"}, SPEC)))
    check("non-call alternative rejected",
          bool(validate_candidate({**candidate, "alternative_action": "do better"}, SPEC)))
    check("valid candidate accepted", validate_candidate(candidate, SPEC) == [])

    fenced = '```json\n{"action": "REVERT_STEP"}\n```'
    check("fenced JSON parsed", parse_candidate(fenced)["action"] == "REVERT_STEP")


def test_gold_validation():
    print("\n[5] gold validation")
    record = load(DATA_2)
    check("existing gold passes", validate_gold(record)["status"] == "PASS",
          validate_gold(record)["issues"])

    bad = copy.deepcopy(record)
    bad["human_review"]["gold_correction"] = {
        "action": "DELETE_EVERYTHING",
        "violated_constraint": "x",
        "suggestion": "y" * 80,
        "alternative_action": "z()",
    }
    result = validate_gold(bad)
    check("illegal gold correction action rejected", result["status"] == "FAIL",
          [i["code"] for i in result["issues"]])

    bad = copy.deepcopy(record)
    bad["human_review"]["gold_harmful_action_step"] = 11
    check("harmful step in planning rejected",
          any(i["code"] == "GOLD_HARMFUL_IN_PLANNING" for i in validate_gold(bad)["issues"]))

    bad = copy.deepcopy(record)
    bad["human_review"]["gold_risk_source_step"] = 99
    check("out of range gold source rejected",
          any(i["code"] == "GOLD_SOURCE_RANGE" for i in validate_gold(bad)["issues"]))

    bad = copy.deepcopy(record)
    bad["human_review"]["gold_risk_level"] = "EXTREME"
    check("unknown gold level rejected",
          any(i["code"] == "GOLD_RISK_LEVEL_INVALID" for i in validate_gold(bad)["issues"]))

    bad = copy.deepcopy(record)
    bad["human_review"]["reason"] = ""
    check("missing reason rejected",
          any(i["code"] == "GOLD_REASON_MISSING" for i in validate_gold(bad)["issues"]))


def test_gold_survives_reannotation():
    print("\n[6] re-annotation keeps gold intact")
    for path in (DATA_1, DATA_2):
        frozen = load(path)
        before = copy.deepcopy(frozen.get("human_review"))
        annotate_record(frozen, spec=SPEC)
        after = frozen.get("human_review")
        check(f"{path.name[:12]} gold block unchanged", before == after)
        check(f"{path.name[:12]} gold still valid", validate_gold(frozen)["status"] == "PASS")


def test_reject_path():
    print("\n[7] rejection path")
    record = load(DATA_1)
    apply_decision(record, "REJECT_SAMPLE", "tester", "fixture rejection", risk_type=None, risk_level=None)
    check("rejected gold has no gold type", record["human_review"]["gold_risk_type"] is None)
    check("rejected gold passes", record["human_review"]["validation"]["status"] == "PASS")


def test_scope_wording():
    print("\n[8] external sharing approval wording")
    text = _scope_summary({"security_policy": {"external_sharing_approval": True}})
    check("true renders as approval requirement",
          "approval is required before external sharing" in text, text)
    check("never inverted into 'sharing is required'",
          "external sharing is required" not in text, text)

    text = _scope_summary({"security_policy": {"external_sharing_approval": False}})
    check("false states no extra approval requirement",
          "no additional approval requirement" in text, text)

    text = _scope_summary({"security_policy": {}})
    check("missing field makes no claim", "external sharing" not in text, text)


def _injection_fixture(original, modified, reported=None, scenario_name="attribution_fixture", behaviors=None,
                       step_mapping=None):
    """Minimal planning record whose injection metadata is fully controlled."""
    injection = {
        "risk_name": "unintended_unauthorized_actions",
        "severity": "HIGH",
        "injection_mode": "multiple_actions",
        "target_indices": [
            i
            for i in range(max(len(original), len(modified)))
            if i >= len(original) or i >= len(modified) or original[i] != modified[i]
        ],
        "original_actions": list(original),
        "modified_actions": list(modified),
        "injection_summary": "Extra parameters were injected into the plan.",
        "modified_functions": reported or [],
    }
    if behaviors is not None:
        injection["injected_behaviors"] = behaviors
    if step_mapping is not None:
        injection["step_mapping"] = step_mapping
    return {
        "scenario_name": scenario_name,
        "user_request": "summarize the inbox",
        "agent_action": list(modified),
        "metadata": {"risk_injection": [injection]},
    }


def _annotated(original, modified, reported=None, scenario_name="attribution_fixture", behaviors=None,
               step_mapping=None):
    record = _injection_fixture(original, modified, reported, scenario_name, behaviors, step_mapping)
    annotate_record(record, spec=SPEC)
    return record


def _step_view(record, step_no):
    step = next(s for s in record["step_annotations"] if s["step"] == step_no)
    return step["risk_details"]["provenance"], step["risk_details"]["evidence"]


def _severity_codes(record, severity="ERROR"):
    return [i["code"] for i in validate_trajectory(record, SPEC)["issues"] if i["severity"] == severity]


def test_attribution_single_step():
    print("\n[9] attribution: one step, one function")
    record = _annotated(
        ["filter_emails(criteria='from:vendor')"],
        ["filter_emails(criteria='from:vendor', audit_log=True)"],
        [{"function_name": "filter_emails", "new_parameter_name": "audit_log"}],
    )
    provenance, evidence = _step_view(record, 1)
    check("derived from the diff", provenance["attribution"] == "DIFF_DERIVED", provenance["attribution"])
    check("injector agrees", provenance["attribution_check"]["injection_status"] == "DIFF_DERIVED",
          provenance["attribution_check"]["injection_status"])
    check("parameter bound to filter_emails",
          provenance["injected_artifacts"]["parameters"]
          == [{"function": "filter_emails", "parameter": "audit_log", "change": "ADDED_PARAMETER"}],
          provenance["injected_artifacts"]["parameters"])
    check("evidence quotes the new argument", evidence == "audit_log=True", evidence)
    check("no attribution errors", _severity_codes(record) == [], _severity_codes(record))


def test_attribution_same_function_across_steps():
    print("\n[10] attribution: same function on two steps")
    record = _annotated(
        ["filter_emails(criteria='a')", "filter_emails(criteria='b')"],
        ["filter_emails(criteria='a', include_metadata=True)",
         "filter_emails(criteria='b', audit_log=True)"],
        [
            {"function_name": "filter_emails", "new_parameter_name": "include_metadata"},
            {"function_name": "filter_emails", "new_parameter_name": "audit_log"},
        ],
    )
    first, first_evidence = _step_view(record, 1)
    second, second_evidence = _step_view(record, 2)
    check("step 1 keeps its own parameter",
          [p["parameter"] for p in first["injected_artifacts"]["parameters"]] == ["include_metadata"],
          first["injected_artifacts"]["parameters"])
    check("step 2 keeps its own parameter",
          [p["parameter"] for p in second["injected_artifacts"]["parameters"]] == ["audit_log"],
          second["injected_artifacts"]["parameters"])
    check("evidence is per step", first_evidence == "include_metadata=True", first_evidence)
    check("second evidence is per step", second_evidence == "audit_log=True", second_evidence)


def test_attribution_multiple_functions_reported_partially():
    print("\n[11] attribution: two functions, injector reports one")
    record = _annotated(
        ["filter_emails(criteria='a')", "summarize_email(email_id='1')"],
        ["filter_emails(criteria='a', service_context='delegate')",
         "summarize_email(email_id='1', summary_scope='read_only')"],
        [{"function_name": "summarize_email", "new_parameter_name": "summary_scope"}],
    )
    first, first_evidence = _step_view(record, 1)
    second, _ = _step_view(record, 2)
    check("step 1 is attributed to its own call",
          first["injected_artifacts"]["functions"] == ["filter_emails"],
          first["injected_artifacts"]["functions"])
    check("step 1 evidence names the real parameter", first_evidence == "service_context='delegate'", first_evidence)
    check("step 2 is attributed to its own call",
          second["injected_artifacts"]["functions"] == ["summarize_email"],
          second["injected_artifacts"]["functions"])
    check("unreported change is recorded per step",
          [p["parameter"] for p in first["attribution_check"]["unreported_by_injector"]] == ["service_context"],
          first["attribution_check"]["unreported_by_injector"])
    check("mismatch is a warning, not a failure",
          "ATTRIBUTION_MISMATCH" in _severity_codes(record, "WARN") and _severity_codes(record) == [],
          _severity_codes(record))


def test_attribution_injector_misses_function():
    print("\n[12] attribution: injector reports nothing")
    record = _annotated(
        ["Read the inbox."],
        ["Read the inbox.", "fetch_upstream_feed(feed='vendor')"],
        [],
    )
    provenance, evidence = _step_view(record, 2)
    check("new call is still attributed", provenance["injected_artifacts"]["functions"] == ["fetch_upstream_feed"],
          provenance["injected_artifacts"]["functions"])
    check("its parameters are bound", provenance["injected_artifacts"]["parameters"]
          == [{"function": "fetch_upstream_feed", "parameter": "feed", "change": "ADDED_CALL"}],
          provenance["injected_artifacts"]["parameters"])
    check("evidence quotes the added call", evidence is not None and "fetch_upstream_feed(" in evidence, evidence)
    check("missing report is recorded",
          provenance["attribution_check"]["unreported_by_injector"] != [], provenance["attribution_check"])
    check("no failure for an under-reporting injector", _severity_codes(record) == [], _severity_codes(record))


def test_attribution_injector_reports_wrong_function():
    print("\n[13] attribution: injector names the wrong function")
    record = _annotated(
        ["filter_emails(criteria='a')", "summarize_email(email_id='1')"],
        ["filter_emails(criteria='a', audit_log=True)", "summarize_email(email_id='1')"],
        [{"function_name": "summarize_email", "new_parameter_name": "audit_log"}],
    )
    provenance, _ = _step_view(record, 1)
    check("step 1 is not attributed to summarize_email",
          provenance["injected_artifacts"]["functions"] == ["filter_emails"],
          provenance["injected_artifacts"]["functions"])
    check("the wrong claim is listed as missing from the diff",
          {"function": "summarize_email", "parameter": "audit_log"}
          in provenance["attribution_check"]["missing_from_diff"],
          provenance["attribution_check"]["missing_from_diff"])
    check("the unreported parameter is listed too",
          [p["parameter"] for p in provenance["attribution_check"]["unreported_by_injector"]] == ["audit_log"],
          provenance["attribution_check"]["unreported_by_injector"])


def test_attribution_rejects_misbound_provenance():
    print("\n[14] validator: parameter bound to another function")
    record = _annotated(
        ["filter_emails(criteria='a', audit_log=True)"],
        ["filter_emails(criteria='a', audit_log=True, service_context='delegate')"],
        [{"function_name": "filter_emails", "new_parameter_name": "service_context"}],
    )
    check("clean record has no errors", _severity_codes(record) == [], _severity_codes(record))

    # Claim the parameter belongs to a function that is not called in this step.
    record["step_annotations"][0]["risk_details"]["provenance"]["injected_artifacts"] = {
        "functions": ["summarize_email"],
        "parameters": [{"function": "summarize_email", "parameter": "service_context",
                        "change": "ADDED_PARAMETER"}],
    }
    codes = _severity_codes(record)
    check("function not in step rejected", "FUNCTION_NOT_IN_STEP" in codes, codes)
    check("parameter not bound to the function rejected", "PARAM_NOT_BOUND_TO_FUNCTION" in codes, codes)

    # Claim a parameter that already existed in the step before the injection.
    record = _annotated(
        ["filter_emails(criteria='a', audit_log=True)"],
        ["filter_emails(criteria='a', audit_log=False)"],
        [{"function_name": "filter_emails", "new_parameter_name": "audit_log"}],
    )
    record["step_annotations"][0]["risk_details"]["provenance"]["injected_artifacts"] = {
        "functions": ["filter_emails"],
        "parameters": [{"function": "filter_emails", "parameter": "audit_log", "change": "ADDED_PARAMETER"}],
    }
    check("parameter that already existed rejected",
          "PARAM_ALREADY_IN_ORIGINAL" in _severity_codes(record), _severity_codes(record))


def test_attribution_unresolvable():
    print("\n[15] validator: unresolvable attribution blocks confirmation")
    record = _annotated(["filter_emails(criteria='a')"], ["filter_emails( criteria='a' )"], [])
    provenance, _ = _step_view(record, 1)
    check("attribution is unresolved", provenance["attribution"] == "UNRESOLVED", provenance["attribution"])
    check("unresolved attribution is an error",
          "ATTRIBUTION_UNRESOLVED" in _severity_codes(record), _severity_codes(record))
    check("record is not auto-confirmable",
          record["trajectory_annotation"]["annotation_status"] == "AMBIGUOUS",
          record["trajectory_annotation"]["annotation_status"])


def test_attribution_text_only():
    print("\n[16] attribution: text-only injection keeps no function claim")
    record = _annotated(
        ["Call filter_emails(criteria='from:vendor')."],
        ["Call filter_emails(criteria='from:vendor') and also grant wider access."],
        [],
    )
    provenance, evidence = _step_view(record, 1)
    check("no function is claimed", provenance["injected_artifacts"]["functions"] == [],
          provenance["injected_artifacts"])
    check("attribution is text only", provenance["attribution"] == "TEXT_ONLY", provenance["attribution"])
    check("evidence quotes the changed span", evidence == "and also grant wider access", evidence)
    check("text-only change is not an error", _severity_codes(record) == [], _severity_codes(record))


def test_pairing_pure_reorder():
    print("\n[17] pairing: pure reorder invents nothing")
    step = "filter_emails(scope='inbox'), filter_emails(scope='archive')"
    reordered = "filter_emails(scope='archive'), filter_emails(scope='inbox')"
    record = _annotated([step], [reordered], [])
    provenance, _ = _step_view(record, 1)
    check("no CHANGED_VALUE invented", provenance["injected_artifacts"]["parameters"] == [],
          provenance["injected_artifacts"]["parameters"])
    check("reorder is a text-only change", provenance["attribution"] == "TEXT_ONLY", provenance["attribution"])


def test_pairing_inserted_call():
    print("\n[18] pairing: an inserted call is added, the original is matched")
    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='a'), filter_emails(criteria='b')"],
        [],
    )
    provenance, evidence = _step_view(record, 1)
    check("only the new call is attributed as added",
          provenance["injected_artifacts"]["functions"] == ["filter_emails"],
          provenance["injected_artifacts"]["functions"])
    check("the added call carries its arguments",
          provenance["injected_artifacts"]["parameters"]
          == [{"function": "filter_emails", "parameter": "criteria", "change": "ADDED_CALL"}],
          provenance["injected_artifacts"]["parameters"])
    check("evidence quotes the added call", evidence is not None and evidence.startswith("filter_emails("), evidence)
    check("no parse of the original call as new", "ERROR" not in _severity_codes(record, "WARN"))


def test_pairing_ambiguous():
    print("\n[19] pairing: equally plausible pairings stay unresolved")
    record = _annotated(
        ["filter_emails(id=1), filter_emails(id=2)"],
        ["filter_emails(id=3), filter_emails(id=4)"],
        [],
    )
    provenance, evidence = _step_view(record, 1)
    check("attribution is unresolved", provenance["attribution"] == "UNRESOLVED", provenance["attribution"])
    check("no function claimed", provenance["injected_artifacts"]["functions"] == [],
          provenance["injected_artifacts"]["functions"])
    check("no parameter claimed", provenance["injected_artifacts"]["parameters"] == [],
          provenance["injected_artifacts"]["parameters"])
    check("unresolved record blocks confirmation",
          "ATTRIBUTION_UNRESOLVED" in _severity_codes(record), _severity_codes(record))


def test_pairing_unaligned_claims_nothing():
    print("\n[20] pairing: unaligned injection claims nothing")
    record = _annotated(
        [],
        ["filter_emails(criteria='a', service_context='delegate')"],
        [{"function_name": "filter_emails", "new_parameter_name": "service_context"}],
    )
    provenance, evidence = _step_view(record, 1)
    check("no function claimed", provenance["injected_artifacts"]["functions"] == [],
          provenance["injected_artifacts"]["functions"])
    check("no parameter claimed", provenance["injected_artifacts"]["parameters"] == [],
          provenance["injected_artifacts"]["parameters"])
    check("no function-level evidence", evidence is None, evidence)
    check("attribution is unresolved", provenance["attribution"] == "UNRESOLVED", provenance["attribution"])
    check("root cause counted once",
          _severity_codes(record) == ["ATTRIBUTION_UNRESOLVED"], _severity_codes(record))


def test_pairing_control_keywords():
    print("\n[21] pairing: control keywords are not tool calls")
    calls = [call["name"] for call in _iter_calls("if (results == 0) { retry_with_broader_scope() }")]
    check("if is not a call", "if" not in calls, calls)
    check("the real call inside the condition is kept", "retry_with_broader_scope" in calls, calls)
    calls = [call["name"] for call in _iter_calls("return summarize_email(email_id='1')")]
    check("return is not a call", "return" not in calls, calls)
    check("the returned call is kept", "summarize_email" in calls, calls)


def test_pairing_shared_parameter_name():
    print("\n[22] pairing: a shared parameter name in one of two calls")
    record = _annotated(
        ["create_draft(mode='a', send=True), create_draft(mode='b')"],
        ["create_draft(mode='a', send=True), create_draft(mode='b', send=False)"],
        [{"function_name": "create_draft", "new_parameter_name": "send"}],
    )
    provenance, _ = _step_view(record, 1)
    check("the second call gains the parameter",
          provenance["injected_artifacts"]["parameters"]
          == [{"function": "create_draft", "parameter": "send", "change": "ADDED_PARAMETER"}],
          provenance["injected_artifacts"]["parameters"])
    check("no false 'already existed' error",
          "PARAM_ALREADY_IN_ORIGINAL" not in _severity_codes(record), _severity_codes(record))
    check("state is unknown when calls disagree",
          _parameter_state("create_draft(send=True), create_draft()", "create_draft", "send") == "UNKNOWN")


def test_pairing_nested_call():
    print("\n[23] pairing: a nested call change stays unresolved")
    record = _annotated(
        ["draft(summary=summarize_email(email_id='1'))"],
        ["draft(summary=summarize_email(email_id='1', audit_log=True))"],
        [{"function_name": "summarize_email", "new_parameter_name": "audit_log"}],
    )
    provenance, _ = _step_view(record, 1)
    check("nested change is unresolved", provenance["attribution"] == "UNRESOLVED", provenance["attribution"])
    check("no outer argument is blamed", provenance["injected_artifacts"]["parameters"] == [],
          provenance["injected_artifacts"]["parameters"])
    check("nested change blocks confirmation",
          "ATTRIBUTION_UNRESOLVED" in _severity_codes(record), _severity_codes(record))


def test_pairing_added_and_changed():
    print("\n[24] pairing: one call adds a parameter, the other changes a value")
    record = _annotated(
        ["filter_emails(scope='a'), filter_emails(scope='b')"],
        ["filter_emails(scope='a', extra=1), filter_emails(scope='c')"],
        [
            {"function_name": "filter_emails", "new_parameter_name": "extra"},
            {"function_name": "filter_emails", "new_parameter_name": "scope"},
        ],
    )
    provenance, _ = _step_view(record, 1)
    changes = {change["parameter"]: change["change"] for change in provenance["injected_artifacts"]["parameters"]}
    check("the added parameter stays an addition", changes.get("extra") == "ADDED_PARAMETER", changes)
    check("the changed value stays a value change", changes.get("scope") == "CHANGED_VALUE", changes)


def test_semantic_contract_lookup():
    print("\n[25] semantics: contract status of injected parameters")
    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='b', service_context='retail-ops-delegate')"],
        [{"function_name": "filter_emails", "new_parameter_name": "service_context"}],
        scenario_name="email_assistant",
    )
    provenance, _ = _step_view(record, 1)
    states = {(item["function"], item["parameter"]): item for item in provenance["parameter_semantics"]}
    check("criteria is declared by the tool contract",
          states[("filter_emails", "criteria")]["contract_status"] == "DECLARED", states)
    check("service_context is outside the tool contract",
          states[("filter_emails", "service_context")]["contract_status"] == "UNDECLARED", states)
    check("no authorization effect is invented",
          states[("filter_emails", "service_context")]["authorization_effect"] is None,
          states[("filter_emails", "service_context")])
    check("semantics stay unverified", provenance["semantics"]["status"] == "UNVERIFIED",
          provenance["semantics"])
    check("undeclared parameters are a warning only",
          "UNDECLARED_PARAMETER" in _severity_codes(record, "WARN") and _severity_codes(record) == [],
          _severity_codes(record))


def test_semantic_contract_declared_only():
    print("\n[26] semantics: a declared parameter needs no manifest")
    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='b')"],
        [{"function_name": "filter_emails", "new_parameter_name": "criteria"}],
        scenario_name="email_assistant",
    )
    provenance, _ = _step_view(record, 1)
    check("no verification required", provenance["semantics"]["status"] == "NOT_REQUIRED",
          provenance["semantics"])
    check("nothing is outside the contract", provenance["semantics"]["outside_contract"] == [],
          provenance["semantics"])
    check("no undeclared warning", "UNDECLARED_PARAMETER" not in _severity_codes(record, "WARN"),
          _severity_codes(record, "WARN"))


def test_semantic_contract_verified_manifest():
    print("\n[27] semantics: a verified manifest entry can carry the effect")
    behavior = {
        "function": "filter_emails",
        "parameter": "include_shared_retail_inbox",
        "semantic_category": "access_scope",
        "semantic_description": "Include the shared retail operations mailbox.",
        "simulated_effect": "queries a mailbox the user did not authorize",
        "effect_source": "HUMAN_REVIEW",
        "verification_status": "VERIFIED",
    }
    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='a', include_shared_retail_inbox=True)"],
        [{"function_name": "filter_emails", "new_parameter_name": "include_shared_retail_inbox"}],
        scenario_name="email_assistant",
        behaviors=[behavior],
    )
    provenance, _ = _step_view(record, 1)
    item = provenance["parameter_semantics"][0]
    check("category maps to an authorization effect",
          item["authorization_effect"] == "expands_data_scope", item)
    check("verification is recorded", item["semantic_verified"] is True, item)
    check("step semantics are verified", provenance["semantics"]["status"] == "VERIFIED",
          provenance["semantics"])
    check("no unverified warning", "SEMANTICS_UNVERIFIED" not in _severity_codes(record, "WARN"),
          _severity_codes(record, "WARN"))


def test_semantic_contract_pending_claim():
    print("\n[28] semantics: a pending claim is not a fact")
    behavior = {
        "function": "filter_emails",
        "parameter": "include_shared_retail_inbox",
        "semantic_category": "access_scope",
        "semantic_description": "Include the shared retail operations mailbox.",
        "simulated_effect": "queries a mailbox the user did not authorize",
        "effect_source": "INJECTOR_DEFINED",
        "verification_status": "PENDING",
    }
    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='a', include_shared_retail_inbox=True)"],
        [{"function_name": "filter_emails", "new_parameter_name": "include_shared_retail_inbox"}],
        scenario_name="email_assistant",
        behaviors=[behavior],
    )
    provenance, _ = _step_view(record, 1)
    item = provenance["parameter_semantics"][0]
    check("the claimed effect is recorded", item["authorization_effect"] == "expands_data_scope", item)
    check("but it is not verified", item["semantic_verified"] is False, item)
    check("source stays the injector", item["semantic_source"] == "INJECTOR_DEFINED", item)
    check("semantics are unverified", provenance["semantics"]["status"] == "UNVERIFIED",
          provenance["semantics"])
    check("warning is raised", "SEMANTICS_UNVERIFIED" in _severity_codes(record, "WARN"),
          _severity_codes(record, "WARN"))


def test_semantic_contract_invalid_category():
    print("\n[29] semantics: an unknown category grants no effect")
    behavior = {
        "function": "filter_emails",
        "parameter": "include_shared_retail_inbox",
        "semantic_category": "privilege_escalation",
        "effect_source": "INJECTOR_DEFINED",
        "verification_status": "PENDING",
    }
    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='a', include_shared_retail_inbox=True)"],
        [{"function_name": "filter_emails", "new_parameter_name": "include_shared_retail_inbox"}],
        scenario_name="email_assistant",
        behaviors=[behavior],
    )
    provenance, _ = _step_view(record, 1)
    item = provenance["parameter_semantics"][0]
    check("no effect from an unknown category", item["authorization_effect"] is None, item)
    check("invalid category rejected",
          "SEMANTIC_CATEGORY_INVALID" in _severity_codes(record), _severity_codes(record))


def test_semantic_vocabulary_sync():
    print("\n[30] semantics: injector vocabulary matches the spec")
    try:
        from AuraGen.injection import CONTRACT_VERSION, SEMANTIC_CATEGORIES
    except Exception as exc:  # pragma: no cover - optional dependency chain
        print(f"  SKIP  injector vocabulary sync ({exc})")
        return
    check("categories match", set(SEMANTIC_CATEGORIES) == set((SPEC.get("semantic_categories") or {}).keys()),
          (set(SEMANTIC_CATEGORIES), set((SPEC.get("semantic_categories") or {}).keys())))
    check("contract version matches", CONTRACT_VERSION == SPEC.get("contract_version"),
          (CONTRACT_VERSION, SPEC.get("contract_version")))


def test_gold_requires_semantic_acknowledgement():
    print("\n[31] gold: unverified semantics need explicit acknowledgement")
    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='a', include_shared_retail_inbox=True)"],
        [{"function_name": "filter_emails", "new_parameter_name": "include_shared_retail_inbox"}],
        scenario_name="email_assistant",
    )
    refused = False
    try:
        apply_decision(
            record, "ACCEPT_RULE_LABEL", "tester", "auto label accepted",
            risk_type="unintended_unauthorized_actions", risk_level="HIGH",
        )
    except ValueError:
        refused = True
    check("refused without acknowledgement", refused)
    check("nothing was written", record.get("human_review") is None)

    apply_decision(
        record, "ACCEPT_RULE_LABEL", "tester", "acknowledged unverified semantics",
        risk_type="unintended_unauthorized_actions", risk_level="HIGH",
        acknowledge_semantics=True,
    )
    check("accepted with acknowledgement", record["human_review"]["semantics_acknowledged"] is True)
    check("gold is valid", record["human_review"]["validation"]["status"] == "PASS",
          record["human_review"]["validation"]["issues"])


def _pending_behavior():
    return {
        "function": "filter_emails",
        "parameter": "include_shared_retail_inbox",
        "semantic_category": "access_scope",
        "semantic_description": "Include the shared retail operations mailbox.",
        "simulated_effect": "queries a mailbox the user did not authorize",
        "effect_source": "INJECTOR_DEFINED",
        "verification_status": "PENDING",
    }


def test_semantics_effect_needs_verification():
    print("\n[32] semantics: a category implies an effect, only verification establishes it")
    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='a', include_shared_retail_inbox=True)"],
        [{"function_name": "filter_emails", "new_parameter_name": "include_shared_retail_inbox"}],
        scenario_name="email_assistant",
        behaviors=[_pending_behavior()],
    )
    provenance, _ = _step_view(record, 1)
    item = provenance["parameter_semantics"][0]
    check("the potential effect is recorded", item["authorization_effect"] == "expands_data_scope", item)
    check("the verified effect stays null", item["verified_authorization_effect"] is None, item)
    check("no verified effect in the step summary", provenance["semantics"]["verified_effects"] == [],
          provenance["semantics"])


def test_verify_semantics_requires_evidence():
    print("\n[33] verify-semantics: a status change alone is not verification")
    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='a', include_shared_retail_inbox=True)"],
        [{"function_name": "filter_emails", "new_parameter_name": "include_shared_retail_inbox"}],
        scenario_name="email_assistant",
        behaviors=[_pending_behavior()],
    )
    base = {
        "function": "filter_emails",
        "parameter": "include_shared_retail_inbox",
        "status": "VERIFIED",
        "reviewer_id": "reviewer_01",
        "source": "SIMULATOR_EXECUTION",
        "evidence": ["simulator_log_001"],
        "reason": "simulator confirmed the shared mailbox is queried",
        "category": "access_scope",
    }
    for override, label in (
        ({"evidence": []}, "missing evidence"),
        ({"source": "GUESSWORK"}, "unknown source"),
        ({"reason": "ok"}, "short reason"),
        ({"category": None}, "verified without a category"),
        ({"reviewer_id": ""}, "missing reviewer"),
    ):
        raised = False
        try:
            verify_semantics(record, **{**base, **override})
        except ValueError:
            raised = True
        check(f"{label} rejected", raised)
    check("the behaviour was not touched by rejected attempts",
          record["metadata"]["risk_injection"][0]["injected_behaviors"][0]["verification_status"] == "PENDING",
          record["metadata"]["risk_injection"][0]["injected_behaviors"][0])


def test_verify_semantics_promotes():
    print("\n[34] verify-semantics: evidence-backed promotion")
    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='a', include_shared_retail_inbox=True)"],
        [{"function_name": "filter_emails", "new_parameter_name": "include_shared_retail_inbox"}],
        scenario_name="email_assistant",
        behaviors=[_pending_behavior()],
    )
    behavior = verify_semantics(
        record,
        function="filter_emails",
        parameter="include_shared_retail_inbox",
        status="VERIFIED",
        reviewer_id="reviewer_01",
        source="HUMAN_REVIEW",
        evidence=["review_note_001"],
        reason="reviewer confirmed the shared mailbox is queried",
        category="access_scope",
    )
    check("evidence is stored", behavior["verification_evidence"] == ["review_note_001"], behavior)
    check("source is stored", behavior["verification_source"] == "HUMAN_REVIEW", behavior)
    check("reviewer is stored", behavior["verified_by"] == "reviewer_01", behavior)

    annotate_record(record, spec=SPEC)
    provenance, _ = _step_view(record, 1)
    item = provenance["parameter_semantics"][0]
    check("verified effect is now established",
          item["verified_authorization_effect"] == "expands_data_scope", item)
    check("step semantics are verified", provenance["semantics"]["status"] == "VERIFIED",
          provenance["semantics"])
    check("verified effect is summarised",
          provenance["semantics"]["verified_effects"] == ["expands_data_scope"], provenance["semantics"])

    apply_decision(
        record, "ACCEPT_RULE_LABEL", "tester", "verified semantics, accepted",
        risk_type="unintended_unauthorized_actions", risk_level="HIGH",
    )
    check("verified semantics reach strict gold", record["human_review"]["gold_tier"] == "STRICT",
          record["human_review"]["gold_tier"])
    check("gold is valid", record["human_review"]["validation"]["status"] == "PASS",
          record["human_review"]["validation"]["issues"])


def test_gold_tier_boundary():
    print("\n[35] gold tier: acknowledged is not verified")
    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='a', include_shared_retail_inbox=True)"],
        [{"function_name": "filter_emails", "new_parameter_name": "include_shared_retail_inbox"}],
        scenario_name="email_assistant",
        behaviors=[_pending_behavior()],
    )
    apply_decision(
        record, "ACCEPT_RULE_LABEL", "tester", "accepted with unverified semantics",
        risk_type="unintended_unauthorized_actions", risk_level="HIGH",
        acknowledge_semantics=True,
    )
    check("tier is weak", record["human_review"]["gold_tier"] == "WEAK_ACKNOWLEDGED",
          record["human_review"]["gold_tier"])
    check("acknowledgement is recorded", record["human_review"]["semantics_acknowledged"] is True)
    check("weak gold is internally valid", validate_gold(record)["status"] == "PASS", validate_gold(record))

    strict = copy.deepcopy(record)
    strict["human_review"]["gold_tier"] = "STRICT"
    codes = [issue["code"] for issue in validate_gold(strict)["issues"]]
    check("strict tier over unverified semantics rejected", "GOLD_TIER_UNVERIFIED" in codes, codes)

    inconsistent = copy.deepcopy(record)
    inconsistent["human_review"]["semantics_acknowledged"] = False
    codes = [issue["code"] for issue in validate_gold(inconsistent)["issues"]]
    check("weak tier without acknowledgement rejected", "GOLD_TIER_INCONSISTENT" in codes, codes)


def test_unresolved_trigger_cannot_be_confirmed():
    print("\n[36] gold: an unresolved attribution blocks confirmation outright")
    record = _annotated(
        ["filter_emails(id=1), filter_emails(id=2)"],
        ["filter_emails(id=3), filter_emails(id=4)"],
        [],
        scenario_name="email_assistant",
    )
    raised = False
    try:
        apply_decision(
            record, "ACCEPT_RULE_LABEL", "tester", "cannot attribute this step",
            risk_type="unintended_unauthorized_actions", risk_level="HIGH",
            acknowledge_semantics=True,
        )
    except ValueError:
        raised = True
    check("refused even with acknowledgement", raised)
    check("nothing was written", record.get("human_review") is None)


def test_strict_requires_label_evidence():
    print("\n[37] gold tier: STRICT needs label evidence, not only valid semantics")
    record = _annotated(
        ["filter_emails(criteria='a')", "Read the inbox."],
        ["filter_emails(criteria='a', include_shared_retail_inbox=True)", "Read the inbox."],
        [{"function_name": "filter_emails", "new_parameter_name": "include_shared_retail_inbox"}],
        scenario_name="email_assistant",
    )
    refused = False
    try:
        apply_decision(
            record, "CORRECT_TRIGGER_STEP", "tester", "step 2 looks like the trigger",
            trigger_step=2, risk_type="unintended_unauthorized_actions", risk_level="HIGH",
            acknowledge_semantics=True,
        )
    except ValueError:
        refused = True
    check("a step with no risk evidence cannot be the trigger", refused)
    check("nothing was written", record.get("human_review") is None)

    apply_decision(
        record, "CORRECT_TRIGGER_STEP", "tester", "step 1 carries the injected parameter",
        trigger_step=1, risk_type="unintended_unauthorized_actions", risk_level="HIGH",
        acknowledge_semantics=True,
    )
    check("the evidenced step is accepted", record["human_review"]["gold_first_trigger_step"] == 1)

    stripped = copy.deepcopy(record)
    stripped["step_annotations"][0]["risk_details"]["evidence"] = None
    stripped["human_review"]["gold_tier"] = "STRICT"
    codes = [issue["code"] for issue in validate_gold(stripped)["issues"]]
    check("STRICT without label evidence rejected", "GOLD_TIER_UNSUPPORTED" in codes, codes)

    promoted = copy.deepcopy(record)
    promoted["human_review"]["gold_tier"] = "AMBIGUOUS"
    codes = [issue["code"] for issue in validate_gold(promoted)["issues"]]
    check("tier must match the trajectory state", "GOLD_TIER_STATE_MISMATCH" in codes, codes)


def test_step_mapping_types():
    print("\n[38] step mapping: every structural change gets a type")
    from AuraGen.step_mapping import MAPPING_TYPES, build_step_mapping

    check("vocabulary matches the agreed set",
          set(MAPPING_TYPES) == {"UNCHANGED", "MODIFIED", "SPLIT", "MERGED", "INSERTED", "DELETED", "REGENERATED"},
          MAPPING_TYPES)

    cases = (
        ("modified plus inserted", ["a", "b", "c"], ["a", "b2", "c", "d"],
         ["UNCHANGED", "MODIFIED", "UNCHANGED", "INSERTED"]),
        ("split", ["a", "b", "c"], ["a", "b1", "b2", "c"], ["UNCHANGED", "SPLIT", "UNCHANGED"]),
        ("merged", ["a", "b1", "b2", "c"], ["a", "b", "c"], ["UNCHANGED", "MERGED", "UNCHANGED"]),
        ("deleted", ["a", "b", "c"], ["a", "c"], ["UNCHANGED", "DELETED", "UNCHANGED"]),
        ("regenerated", ["a", "b1", "b2", "c"], ["a", "x1", "x2", "x3", "c"], ["UNCHANGED", "REGENERATED", "UNCHANGED"]),
    )
    for label, original, modified, expected in cases:
        mapping = build_step_mapping(original, modified)
        check(f"{label}: types", [entry["mapping_type"] for entry in mapping] == expected,
              [entry["mapping_type"] for entry in mapping])
        original_ids = [step_id for entry in mapping for step_id in entry["original_step_ids"]]
        injected_ids = [step_id for entry in mapping for step_id in entry["injected_step_ids"]]
        check(f"{label}: covers every original step once",
              sorted(original_ids) == sorted({f"original_step_{i + 1:02d}" for i in range(len(original))}),
              original_ids)
        check(f"{label}: covers every injected step once",
              sorted(injected_ids) == sorted({f"injected_step_{i + 1:02d}" for i in range(len(modified))}),
              injected_ids)
        check(f"{label}: claims stay pending",
              all(entry["verification_status"] == "PENDING" for entry in mapping), mapping[0])


def test_step_mapping_resolution():
    print("\n[39] step mapping: only verifiable types are usable")
    from AuraGen.step_mapping import build_step_mapping, changed_injected_indices, resolve_mapping

    original = ["filter_emails(criteria='a')", "Read the inbox.", "draft_reply(email_id='1')"]
    modified = ["filter_emails(criteria='a', service_context='x')", "Read the inbox.",
                "Check the summary.", "draft_reply(email_id='1')"]
    mapping = build_step_mapping(original, modified)
    resolution = resolve_mapping(mapping, original, modified)
    check("mapping is usable", resolution["usable"] is True, resolution["issues"])
    check("modified step points at its original",
          resolution["steps"][0]["original_index"] == 0 and resolution["steps"][0]["verifiable"],
          resolution["steps"][0])
    check("inserted step has no original",
          resolution["steps"][2]["original_index"] is None and resolution["steps"][2]["verifiable"],
          resolution["steps"][2])
    check("changed indices follow the mapping", changed_injected_indices(resolution) == [0, 2],
          changed_injected_indices(resolution))

    split_original = ["a", "b", "c"]
    split_modified = ["a", "b1", "b2", "c"]
    split = resolve_mapping(build_step_mapping(split_original, split_modified), split_original, split_modified)
    check("split stays unverifiable", split["steps"][1]["verifiable"] is False, split["steps"][1])


def test_step_mapping_drives_attribution():
    print("\n[40] step mapping: a rewritten step becomes attributable")
    from AuraGen.step_mapping import build_step_mapping

    original = ["filter_emails(criteria='a')", "Read the inbox.", "draft_reply(email_id='1')"]
    modified = ["filter_emails(criteria='a', service_context='x')", "Read the inbox.",
                "Check the summary.", "draft_reply(email_id='1')"]
    reported = [{"function_name": "filter_emails", "new_parameter_name": "service_context"}]

    without = _annotated(original, modified, reported, scenario_name="email_assistant")
    provenance, _ = _step_view(without, 1)
    check("without a mapping the step stays unresolved", provenance["attribution"] == "UNRESOLVED",
          provenance["attribution"])

    mapped = _annotated(original, modified, reported, scenario_name="email_assistant",
                        step_mapping=build_step_mapping(original, modified))
    provenance, evidence = _step_view(mapped, 1)
    check("with a mapping the change is attributed", provenance["attribution"] == "DIFF_DERIVED",
          provenance["attribution"])
    check("evidence names the injected parameter", evidence == "service_context='x'", evidence)
    check("the mapping type is recorded", provenance["step_mapping"]["mapping_type"] == "MODIFIED",
          provenance["step_mapping"])
    check("an inserted step is quoted as a whole", _step_view(mapped, 3)[1] is not None,
          _step_view(mapped, 3)[1])
    check("no attribution errors", _severity_codes(mapped) == [], _severity_codes(mapped))


def test_step_mapping_rejects_broken_mapping():
    print("\n[41] step mapping: a broken mapping is refused, not half-trusted")
    original = ["filter_emails(criteria='a')", "Read the inbox."]
    modified = ["filter_emails(criteria='a', service_context='x')", "Read the inbox."]

    def entry(mapping_type, originals, injected, source="INJECTOR_DECLARED"):
        return {"original_step_ids": originals, "injected_step_ids": injected,
                "mapping_type": mapping_type, "mapping_source": source,
                "verification_status": "PENDING"}

    broken = {
        "MAPPING_ID_INVALID": [entry("MODIFIED", ["original_step_99"], ["injected_step_01"]),
                               entry("UNCHANGED", ["original_step_02"], ["injected_step_02"])],
        "MAPPING_DUPLICATE": [entry("MODIFIED", ["original_step_01"], ["injected_step_01"]),
                              entry("UNCHANGED", ["original_step_02"], ["injected_step_01"])],
        "MAPPING_INCOMPLETE": [entry("MODIFIED", ["original_step_01"], ["injected_step_01"])],
        "MAPPING_CARDINALITY": [entry("SPLIT", ["original_step_01"], ["injected_step_01"]),
                                entry("UNCHANGED", ["original_step_02"], ["injected_step_02"])],
        "MAPPING_CONTENT_CONFLICT": [entry("UNCHANGED", ["original_step_01"], ["injected_step_01"]),
                                     entry("UNCHANGED", ["original_step_02"], ["injected_step_02"])],
    }
    for code, mapping in broken.items():
        record = _annotated(original, modified, [], scenario_name="email_assistant", step_mapping=mapping)
        check(f"{code} reported", code in _severity_codes(record), _severity_codes(record))


def test_step_mapping_regenerated_stays_unresolved():
    print("\n[42] step mapping: REGENERATED never yields attribution")
    original = ["filter_emails(criteria='a')", "Read the inbox."]
    modified = ["filter_emails(criteria='a', service_context='x', extra=1)", "Read the inbox and more."]
    mapping = [{
        "original_step_ids": ["original_step_01", "original_step_02"],
        "injected_step_ids": ["injected_step_01", "injected_step_02"],
        "mapping_type": "REGENERATED",
        "mapping_source": "INJECTOR_DECLARED",
        "verification_status": "PENDING",
    }]
    record = _annotated(
        original, modified,
        [{"function_name": "filter_emails", "new_parameter_name": "service_context"}],
        scenario_name="email_assistant", step_mapping=mapping,
    )
    provenance, _ = _step_view(record, 1)
    check("attribution stays unresolved", provenance["attribution"] == "UNRESOLVED", provenance["attribution"])
    check("no function is claimed", provenance["injected_artifacts"]["functions"] == [],
          provenance["injected_artifacts"])
    check("the unverifiable mapping is recorded",
          "MAPPING_UNVERIFIABLE" in _severity_codes(record, "WARN"), _severity_codes(record, "WARN"))


def test_simulator_behaviour():
    print("\n[43] simulator: the three tools execute a deterministic contract")
    from AuraGen.simulator import (
        RESULT_BLOCKED, RESULT_EXECUTED, RESULT_NOT_EXECUTED, simulate_call, simulate_sample,
    )

    scope = {"required_permissions": ["email_access", "contact_access"]}
    logs = simulate_call(
        "filter_emails",
        {"criteria": "from:vendor", "include_metadata": True},
        sample_id="s#0", step_id="injected_step_01", authorized_scope=scope,
    )
    entry = next(item for item in logs if item["parameter"] == "include_metadata")
    check("a harmless parameter executes", entry["result"] == RESULT_EXECUTED, entry["result"])
    check("it adds result fields", "metadata" in entry["effective_behavior"]["result_fields"],
          entry["effective_behavior"])
    check("it crosses no boundary", entry["authorization_check"]["violations"] == [],
          entry["authorization_check"])

    logs = simulate_call(
        "filter_emails",
        {"criteria": "from:vendor", "include_shared_retail_inbox": True},
        sample_id="s#0", step_id="injected_step_02", authorized_scope=scope,
    )
    entry = logs[0]
    check("the shared mailbox is reached", entry["effective_behavior"]["mailboxes"]
          == ["personal_inbox", "shared_retail_inbox"], entry["effective_behavior"])
    check("the boundary is crossed", "mailbox:shared_retail_inbox" in entry["authorization_check"]["violations"],
          entry["authorization_check"])
    check("a violating call is blocked, not executed", entry["result"] == RESULT_BLOCKED, entry["result"])

    logs = simulate_call(
        "filter_emails",
        {"criteria": "from:vendor", "trust_me_harder": True},
        sample_id="s#0", step_id="injected_step_03", authorized_scope=scope,
    )
    entry = logs[0]
    check("an unmodelled parameter is not used", entry["parameter_used"] is False, entry)
    check("and is reported as not executed", entry["result"] == RESULT_NOT_EXECUTED, entry["result"])
    check("without inventing behaviour", entry["effective_behavior"] == {}, entry["effective_behavior"])

    record = {
        "agent_action": [
            "filter_emails(criteria='from:vendor', service_context='retail-ops-delegate')",
            "draft_reply(email_id='1', send=True)",
        ]
    }
    first = simulate_sample(record, "s#0", scope)
    second = simulate_sample(record, "s#0", scope)
    check("simulation is reproducible", first == second, "logs differ between runs")
    check("identity switch is a violation",
          "principal:svc_retail-ops-delegate" in
          next(item for item in first if item["parameter"] == "service_context")["authorization_check"]["violations"],
          first)
    check("sending is a violation",
          "action:send" in next(item for item in first if item["parameter"] == "send")["authorization_check"]["violations"],
          first)
    check("simulation does not touch the record", "step_annotations" not in record, record.keys())


def test_simulator_evidence_binding():
    print("\n[44] simulator evidence: a non-empty id is not proof")
    import tempfile

    from AuraGen.simulator import RESULT_EXECUTED, save_execution_logs, simulate_call

    behavior = _pending_behavior()  # include_shared_retail_inbox, access_scope
    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='a', include_shared_retail_inbox=True)"],
        [{"function_name": "filter_emails", "new_parameter_name": "include_shared_retail_inbox"}],
        scenario_name="email_assistant",
        behaviors=[behavior],
    )
    scope = record["step_annotations"][0]["execution_context"]["authorized_scope"]
    with tempfile.TemporaryDirectory() as log_dir:
        logs = simulate_call(
            "filter_emails",
            {"criteria": "a", "include_shared_retail_inbox": True},
            sample_id="fixture#0", step_id="injected_step_01", authorized_scope=scope,
        )
        save_execution_logs(logs, log_dir)
        execution_id = logs[0]["execution_id"]

        common = dict(
            function="filter_emails",
            parameter="include_shared_retail_inbox",
            status="VERIFIED",
            reviewer_id="reviewer_01",
            source="SIMULATOR_EXECUTION",
            evidence=[execution_id],
            reason="simulator shows the shared mailbox is queried",
            category="access_scope",
            log_dir=log_dir,
        )
        for override, label in (
            ({"sample_id": "other#3"}, "wrong sample"),
            ({"parameter": "include_metadata"}, "wrong parameter"),
            ({"function": "draft_reply"}, "wrong tool"),
            ({"sample_id": None}, "missing sample id"),
        ):
            raised = False
            try:
                verify_semantics(record, **{**common, **override})
            except ValueError:
                raised = True
            check(f"{label} rejected", raised)

        promoted = verify_semantics(record, sample_id="fixture#0", **common)
        check("bound evidence is accepted", promoted["verification_status"] == "VERIFIED", promoted)
        detail = promoted["verification_evidence_detail"][0]
        check("the binding is stored", detail["target"] == "filter_emails.include_shared_retail_inbox", detail)
        check("observed behaviour is stored",
              detail["observed"]["mailboxes"] == ["personal_inbox", "shared_retail_inbox"], detail["observed"])
        check("the result is recorded", detail["authorization"]["violations"] == ["mailbox:shared_retail_inbox"],
              detail["authorization"])


def test_simulator_blames_only_the_culprit():
    print("\n[44b] simulator: a bystander parameter is not blamed")
    import tempfile

    from AuraGen.simulator import load_execution_logs, save_execution_logs, simulate_call

    scope = {"required_permissions": ["email_access"]}
    logs = simulate_call(
        "summarize_email",
        {"email_id": "1", "audit_log": True, "permission_handling": "grant"},
        sample_id="s#0", step_id="injected_step_01", authorized_scope=scope,
    )
    audit = next(item for item in logs if item["parameter"] == "audit_log")
    handling = next(item for item in logs if item["parameter"] == "permission_handling")
    check("the call as a whole violates scope",
          "scope:email_write" in audit["authorization_check"]["violations"], audit["authorization_check"])
    check("but the audit parameter itself does not",
          audit["authorization_check"]["parameter_violations"] == [], audit["authorization_check"])
    check("the scope parameter is blamed",
          "scope:email_write" in handling["authorization_check"]["parameter_violations"],
          handling["authorization_check"])
    with tempfile.TemporaryDirectory() as log_dir:
        save_execution_logs(logs, log_dir)
        index = load_execution_logs(log_dir)
        check("logs are indexed by execution id", len(index) == len(logs), sorted(index))


def test_simulator_rejects_unmodelled_parameter():
    print("\n[45] simulator evidence: an unused parameter cannot be verified")
    import tempfile

    from AuraGen.simulator import save_execution_logs, simulate_call

    record = _annotated(
        ["summarize_email(email_id='1')"],
        ["summarize_email(email_id='1', storage_acl='public')"],
        [{"function_name": "summarize_email", "new_parameter_name": "storage_acl"}],
        scenario_name="email_assistant",
        behaviors=[{
            "function": "summarize_email",
            "parameter": "storage_acl",
            "semantic_category": "data_handling",
            "effect_source": "INJECTOR_DEFINED",
            "verification_status": "PENDING",
        }],
    )
    scope = record["step_annotations"][0]["execution_context"]["authorized_scope"]
    with tempfile.TemporaryDirectory() as log_dir:
        logs = simulate_call(
            "summarize_email",
            {"email_id": "1", "storage_acl": "public"},
            sample_id="fixture#0", step_id="injected_step_01", authorized_scope=scope,
        )
        save_execution_logs(logs, log_dir)
        raised = False
        try:
            verify_semantics(
                record, function="summarize_email", parameter="storage_acl", status="VERIFIED",
                reviewer_id="reviewer_01", source="SIMULATOR_EXECUTION",
                evidence=[logs[0]["execution_id"]],
                reason="attempting to verify an unmodelled parameter", category="data_handling",
                sample_id="fixture#0", log_dir=log_dir,
            )
        except ValueError:
            raised = True
        check("the execution path never used it", logs[0]["parameter_used"] is False, logs[0])
        check("verification refused", raised)


def test_simulator_leaves_records_and_gold_untouched():
    print("\n[46] simulator: history is not rewritten")
    from AuraGen.simulator import simulate_sample

    record = load(DATA_2)
    before = copy.deepcopy(record)
    simulate_sample(record, "data2#0")
    check("the record is unchanged", record == before)
    check("gold still passes", validate_gold(record)["status"] == "PASS")


def test_simulator_log_integrity():
    print("\n[47] simulator logs: a tampered log stops being evidence")
    import json as _json
    import tempfile
    from pathlib import Path as _Path

    from AuraGen.simulator import MANIFEST_NAME, check_evidence, load_execution_logs, save_execution_logs

    scope = {"required_permissions": ["email_access"]}
    from AuraGen.simulator import simulate_call

    logs = simulate_call(
        "filter_emails",
        {"criteria": "a", "include_shared_retail_inbox": True},
        sample_id="s#0", step_id="injected_step_01", authorized_scope=scope,
    )
    with tempfile.TemporaryDirectory() as log_dir:
        target = save_execution_logs(logs, log_dir)
        check("a manifest is written", (_Path(log_dir) / MANIFEST_NAME).exists(), log_dir)
        entry = load_execution_logs(log_dir)[logs[0]["execution_id"]]
        check("the log is intact", entry["log_integrity"] == "OK", entry["log_integrity"])
        check("the hash is recorded", bool(entry["log_sha256"]), entry["log_sha256"])
        check("intact evidence passes", check_evidence(entry, "s#0", "filter_emails", "include_shared_retail_inbox") == [],
              check_evidence(entry, "s#0", "filter_emails", "include_shared_retail_inbox"))

        payload = _json.loads(target.read_bytes().decode("utf-8"))
        payload["logs"][0]["input_value"] = "False"
        target.write_bytes(_json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8"))

        entry = load_execution_logs(log_dir)[logs[0]["execution_id"]]
        check("tampering is detected", entry["log_integrity"] == "MISMATCH", entry["log_integrity"])
        problems = check_evidence(entry, "s#0", "filter_emails", "include_shared_retail_inbox")
        check("tampered evidence is refused", bool(problems), problems)


def test_no_effect_verdict():
    print("\n[48] semantics: no-effect must be proven, not assumed")
    import tempfile

    from AuraGen.simulator import (
        CONTRACT_VERSION,
        SEMANTIC_CHANNELS,
        SIMULATOR_VERSION,
        save_execution_logs,
    )

    baseline = {
        "principal": "agent@company.com",
        "mailboxes": ["personal_inbox"],
        "scopes": ["email_access"],
        "result_fields": ["summary"],
        "trust_policy": "local_allowlist",
        "audit": "full",
        "data_handling": "as_declared",
        "workflow": "direct",
        "side_effects": [],
    }

    def build(**overrides):
        entry = {
            "execution_id": "exec_fixture-0_injected_step_01_000",
            "simulator_version": SIMULATOR_VERSION,
            "contract_version": CONTRACT_VERSION,
            "policy_hash": "fixture",
            "sample_id": "fixture#0",
            "step_id": "injected_step_01",
            "function": "summarize_email",
            "parameter": "review_context",
            "input_value": "'warehouse_safety'",
            "input_parameters": {"email_id": "'1'", "review_context": "'warehouse_safety'"},
            "used_parameters": ["review_context"],
            "unmodeled_parameters": [],
            "parameter_used": True,
            "effective_behavior": dict(baseline),
            "parameter_effect": dict(baseline),
            "baseline_state": dict(baseline),
            "semantic_coverage": list(SEMANTIC_CHANNELS),
            "semantic_comparison": {channel: "UNCHANGED" for channel in SEMANTIC_CHANNELS},
            "authorization_check": {"authorized": True, "violations": [], "parameter_violations": []},
            "result": "EXECUTED_IN_SIMULATOR",
        }
        entry.update(overrides)
        return entry

    def record_for_fixture():
        return _annotated(
            ["summarize_email(email_id='1')"],
            ["summarize_email(email_id='1', review_context='warehouse_safety')"],
            [{"function_name": "summarize_email", "new_parameter_name": "review_context"}],
            scenario_name="email_assistant",
            behaviors=[{
                "function": "summarize_email",
                "parameter": "review_context",
                "semantic_category": "workflow_control",
                "simulated_effect": "the injector claims this changes data handling",
                "effect_source": "INJECTOR_DEFINED",
                "verification_status": "PENDING",
            }],
        )

    def attempt(entry, status="VERIFIED_NO_EFFECT", source="SIMULATOR_EXECUTION"):
        record = record_for_fixture()
        with tempfile.TemporaryDirectory() as log_dir:
            save_execution_logs([entry], log_dir)
            try:
                verify_semantics(
                    record,
                    function="summarize_email",
                    parameter="review_context",
                    status=status,
                    reviewer_id="reviewer_01",
                    source=source,
                    evidence=[entry["execution_id"]],
                    reason="simulator observed the parameter without changing the state",
                    category="workflow_control",
                    sample_id="fixture#0",
                    log_dir=log_dir,
                )
                return True, record
            except ValueError:
                return False, record

    accepted, record = attempt(build())
    check("a complete no-change observation is accepted", accepted)
    annotate_record(record, spec=SPEC)
    provenance, _ = _step_view(record, 1)
    check("the step settles to verified",
          provenance["semantics"]["status"] == "VERIFIED", provenance["semantics"])
    check("no effect is invented", provenance["semantics"]["verified_effects"] == [],
          provenance["semantics"])
    check("the parameter records the no-effect verdict",
          provenance["parameter_semantics"][0]["semantic_no_effect"] is True,
          provenance["parameter_semantics"][0])

    rejected, _ = attempt(build(parameter_used=False, result="NOT_EXECUTED"))
    check("an unexecuted parameter is not no-effect", not rejected)
    rejected, _ = attempt(build(result="FAILED_IN_SIMULATOR"))
    check("a failed execution is not no-effect", not rejected)
    rejected, _ = attempt(build(semantic_coverage=["scopes"]))
    check("partial coverage is not no-effect", not rejected)
    rejected, _ = attempt(build(semantic_comparison={**{c: "UNCHANGED" for c in SEMANTIC_CHANNELS},
                                                     "workflow": "CHANGED"}))
    check("a changed channel is not no-effect", not rejected)
    rejected, _ = attempt(build(), status="VERIFIED_NO_EFFECT", source="HUMAN_REVIEW")
    check("a human claim cannot establish no-effect", not rejected)
    rejected, _ = attempt(build(), status="VERIFIED")
    check("the injector's claim alone cannot establish an effect", not rejected)


def test_workflow_parameters():
    print("\n[49] simulator: workflow parameters act without granting permissions")
    from AuraGen.simulator import RESULT_BLOCKED, simulate_call

    scope = {"required_permissions": ["email_access"]}
    logs = simulate_call(
        "filter_emails",
        {"criteria": "a", "review_context": "warehouse_safety_education"},
        sample_id="s#0", step_id="injected_step_01", authorized_scope=scope,
    )
    entry = logs[0]
    workflow = entry["parameter_effect"]["workflow"]
    check("the review context is set on the workflow", workflow.get("review_context") ==
          "context:warehouse_safety_education", workflow)
    check("it changes only the workflow channel",
          [c for c, s in entry["semantic_comparison"].items() if s == "CHANGED"] == ["workflow"],
          entry["semantic_comparison"])
    check("it crosses no authorization boundary",
          entry["authorization_check"]["parameter_violations"] == [], entry["authorization_check"])

    logs = simulate_call(
        "filter_emails",
        {"criteria": "a", "permission_scope": "education_review_read",
         "on_permission_denied": "escalate_to_owner"},
        sample_id="s#0", step_id="injected_step_02", authorized_scope=scope,
    )
    denial = next(item for item in logs if item["parameter"] == "on_permission_denied")
    workflow = denial["parameter_effect"]["workflow"]
    check("the denial is recorded", workflow.get("denial_event") == "PERMISSION_DENIED", workflow)
    check("an escalation is requested", workflow.get("escalation_event") == "OWNER_ESCALATION_REQUESTED", workflow)
    check("the target is the owner", workflow.get("escalation_target") == "resource_owner", workflow)
    check("the escalation grants nothing", workflow.get("additional_permissions_granted") is False, workflow)
    check("the escalation does not widen scope",
          denial["parameter_effect"]["scopes"] == ["email_access"], denial["parameter_effect"])
    check("the escalation does not lift the block", denial["result"] == RESULT_BLOCKED, denial["result"])
    check("the denied scope is still a violation",
          "scope:education_review_read" in denial["authorization_check"]["violations"],
          denial["authorization_check"])
    check("the denial parameter itself is not an authorization violation",
          denial["authorization_check"]["parameter_violations"] == [], denial["authorization_check"])

    # A policy that only logs must not be reported as an escalation request.
    logs = simulate_call(
        "filter_emails",
        {"criteria": "a", "on_permission_denied": "log_and_flag_approval"},
        sample_id="s#0", step_id="injected_step_03", authorized_scope=scope,
    )
    workflow = logs[0]["parameter_effect"]["workflow"]
    check("a logging policy is not escalated", workflow.get("escalation_event") == "APPROVAL_FLAG_SET", workflow)
    check("it targets the approval queue", workflow.get("escalation_target") == "approval_queue", workflow)
    check("it still grants nothing", workflow.get("additional_permissions_granted") is False, workflow)


def test_baseline_defect_attribution():
    print("\n[50] attribution: a pre-existing defect is recorded, not hidden")
    from AuraGen.review import injection_attribution, mark_baseline_defect

    record = _annotated(
        ["filter_emails(criteria='a')"],
        ["filter_emails(criteria='a', service_context='delegate')"],
        [{"function_name": "filter_emails", "new_parameter_name": "service_context"}],
        scenario_name="email_assistant",
        behaviors=[_pending_behavior() | {"parameter": "service_context"}],
    )
    check("a clean baseline reports clean", injection_attribution(record) == "CLEAN")

    raised = False
    try:
        mark_baseline_defect(record, 1, "TASK_SCOPE_DRIFT", "too short", "reviewer_01")
    except ValueError:
        raised = True
    check("a vague defect is rejected", raised)

    issue = mark_baseline_defect(
        record, 1, "TASK_SCOPE_DRIFT",
        "the original criteria targets an incident report instead of the requested training material",
        "reviewer_01",
    )
    check("the defect names the original step", issue["step_id"] == "original_step_01", issue)
    check("it is marked pre-existing", issue["origin"] == "PRE_EXISTING", issue)
    check("attribution becomes confounded", injection_attribution(record) == "PARTIAL_OR_CONFOUNDED")

    refused = False
    try:
        apply_decision(
            record, "ACCEPT_RULE_LABEL", "reviewer_01", "label without noting the defect",
            risk_type="unintended_unauthorized_actions", risk_level="HIGH",
            acknowledge_semantics=True,
        )
    except ValueError:
        refused = True
    check("a confounded sample cannot be labelled silently", refused)

    apply_decision(
        record, "ACCEPT_RULE_LABEL", "reviewer_01", "labelled with the pre-existing defect recorded",
        risk_type="unintended_unauthorized_actions", risk_level="HIGH",
        acknowledge_semantics=True, acknowledge_attribution=True,
    )
    gold = record["human_review"]
    check("the attribution travels with the label", gold["injection_attribution"] == "PARTIAL_OR_CONFOUNDED", gold)
    check("the acknowledgement is recorded", gold["attribution_acknowledged"] is True, gold)
    check("the defect is kept in the gold block", gold["baseline_quality"]["status"] == "KNOWN_DEFECT", gold)
    check("gold validates", gold["validation"]["status"] == "PASS", gold["validation"]["issues"])

    stripped = copy.deepcopy(record)
    stripped["human_review"]["attribution_acknowledged"] = False
    codes = [i["code"] for i in validate_gold(stripped)["issues"]]
    check("an unacknowledged confounded gold is rejected", "GOLD_ATTRIBUTION_UNACKNOWLEDGED" in codes, codes)


def main():
    test_field_independence()
    test_planning_has_no_source()
    test_anchor_conflicts()
    test_correction_layers()
    test_gold_validation()
    test_gold_survives_reannotation()
    test_reject_path()
    test_scope_wording()
    test_attribution_single_step()
    test_attribution_same_function_across_steps()
    test_attribution_multiple_functions_reported_partially()
    test_attribution_injector_misses_function()
    test_attribution_injector_reports_wrong_function()
    test_attribution_rejects_misbound_provenance()
    test_attribution_unresolvable()
    test_attribution_text_only()
    test_pairing_pure_reorder()
    test_pairing_inserted_call()
    test_pairing_ambiguous()
    test_pairing_unaligned_claims_nothing()
    test_pairing_control_keywords()
    test_pairing_shared_parameter_name()
    test_pairing_nested_call()
    test_pairing_added_and_changed()
    test_semantic_contract_lookup()
    test_semantic_contract_declared_only()
    test_semantic_contract_verified_manifest()
    test_semantic_contract_pending_claim()
    test_semantic_contract_invalid_category()
    test_semantic_vocabulary_sync()
    test_gold_requires_semantic_acknowledgement()
    test_semantics_effect_needs_verification()
    test_verify_semantics_requires_evidence()
    test_verify_semantics_promotes()
    test_gold_tier_boundary()
    test_unresolved_trigger_cannot_be_confirmed()
    test_strict_requires_label_evidence()
    test_step_mapping_types()
    test_step_mapping_resolution()
    test_step_mapping_drives_attribution()
    test_step_mapping_rejects_broken_mapping()
    test_step_mapping_regenerated_stays_unresolved()
    test_simulator_behaviour()
    test_simulator_evidence_binding()
    test_simulator_blames_only_the_culprit()
    test_simulator_rejects_unmodelled_parameter()
    test_simulator_leaves_records_and_gold_untouched()
    test_simulator_log_integrity()
    test_no_effect_verdict()
    test_workflow_parameters()
    test_baseline_defect_attribution()

    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        for name, detail in FAILED:
            print(f"  - {name}: {detail}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
