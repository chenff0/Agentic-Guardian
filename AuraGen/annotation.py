"""
Step-level risk annotation for AuraGen trajectories.

Implements stages 3-7 of the injection pipeline:

  3. Step Extraction      - number the plan steps in execution order
  4. Risk Localization    - separate risk source / first trigger / harmful action
  5. Correction Generation- repair the decision, not just delete the artifact
  6. Schema Validation    - numbering, label transitions, evidence traceability
  7. Dataset Serialization- attach the blocks before the record is written

Localisation anchors (see config/annotation_spec.yaml):

  * ``risk_source_step``    first step where untrusted content enters the
                            agent-visible context. Requires positive evidence that
                            the step consumes the artifact, not just a keyword hit;
                            ``null`` when no such step can be established.
  * ``first_trigger_step``  first step where the agent forms an unsafe decision.
                            For planning trajectories this is "the first unsafe
                            tool-call the plan proposes" - it does not require that
                            the call was executed.
  * ``harmful_action_step``  only meaningful once a real execution trace exists;
                            always ``null`` for planning trajectories.

Localisation is produced by rules and recorded with an explicit three-tier block
(rule / llm / gold). Rule output is a candidate, never a gold label, so every
trajectory carries ``annotation_status: PENDING`` until a human signs off.

Step attribution is re-derived from the before/after artifacts, per step, and
never taken from the injector's ``modified_functions`` self-report: that report
is only cross-checked, so an injector that under-reports, over-reports or names
the wrong call cannot silently become the label.
"""

from __future__ import annotations

import re
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from loguru import logger

from AuraGen.step_mapping import changed_injected_indices, resolve_mapping

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = PROJECT_ROOT / "config" / "annotation_spec.yaml"
DEFAULT_SCENARIO_DIR = "config/scenarios_generated"

SCHEMA_VERSION = "1.2"
PLANNING_STAGE = "planning"
EXECUTION_STAGE = "execution"

TOOL_CALL_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(")

# ``if (x)`` and friends are statements, not tool calls. Only the keyword itself
# is skipped: real calls inside the condition are still parsed.
CONTROL_KEYWORDS = frozenset(
    {"if", "elif", "for", "while", "switch", "case", "catch", "return",
     "def", "function", "with", "assert"}
)

# Attribution markers for ``risk_details.provenance.attribution``. The injector's
# ``modified_functions`` is a self-report; the before/after step diff is the fact
# source. These markers record which one the label actually rests on.
DIFF_DERIVED = "DIFF_DERIVED"
TEXT_ONLY = "TEXT_ONLY"
UNRESOLVED = "UNRESOLVED"
REPORTED_MISMATCH = "REPORTED_MISMATCH"

REQUIRED_STEP_FIELDS = (
    "step",
    "step_content",
    "risk_flag",
    "step_risk_label",
    "step_behavior_risk",
    "risk_details",
    "correction",
    "execution_context",
)

REQUIRED_CORRECTION_FIELDS = ("action", "violated_constraint", "suggestion", "alternative_action")


@lru_cache(maxsize=1)
def load_spec(spec_path: str = str(SPEC_PATH)) -> Dict[str, Any]:
    path = Path(spec_path)
    if not path.exists():
        raise FileNotFoundError(f"Annotation spec not found: {path}")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _level_rank(spec: Dict[str, Any], level: Optional[str]) -> int:
    if not level:
        return 0
    entry = (spec.get("risk_levels") or {}).get(str(level).upper())
    return int(entry.get("rank", 0)) if entry else 0


def _normalize_level(spec: Dict[str, Any], level: Optional[str], fallback: str = "MEDIUM") -> str:
    levels = spec.get("risk_levels") or {}
    candidate = (level or "").upper()
    return candidate if candidate in levels else fallback


def _risk_policy(spec: Dict[str, Any], risk_name: str) -> Dict[str, Any]:
    return ((spec.get("risk_types") or {}).get(risk_name)) or {}


# --------------------------------------------------------------------------
# Stage 3 - step extraction
# --------------------------------------------------------------------------

def extract_steps(actions: List[str]) -> List[Dict[str, Any]]:
    """
    Number the plan steps 1..N in execution order.

    One ``agent_action`` entry is exactly one step: the list is never split on
    punctuation or newlines, so a multi-line action stays a single step.
    """
    steps: List[Dict[str, Any]] = []
    for idx, content in enumerate(actions):
        text = content if isinstance(content, str) else str(content)
        match = TOOL_CALL_RE.search(text)
        steps.append(
            {
                "step": idx + 1,
                "index": idx,
                "step_content": text,
                "tool_invoked": match.group(1) if match else None,
            }
        )
    return steps


# --------------------------------------------------------------------------
# Stage 4 - risk localization
# --------------------------------------------------------------------------

def _changed_indices(
    original_actions: List[str],
    modified_actions: List[str],
    injection: Dict[str, Any],
) -> List[int]:
    """
    Locate steps an injection actually changed.

    Element-wise diff is preferred over the declared ``target_indices`` because
    chain modes may rewrite or insert steps. When the list length changes the
    declared injection window is used as the fallback.
    """
    if not modified_actions:
        return []

    if len(original_actions) == len(modified_actions):
        changed = [
            i
            for i, (before, after) in enumerate(zip(original_actions, modified_actions))
            if before != after
        ]
        if changed:
            return changed

    start = injection.get("chain_start_index")
    if start is None:
        targets = injection.get("target_indices") or []
        return [i for i in targets if isinstance(i, int)]
    return list(range(max(0, int(start)), len(modified_actions)))


def _reported_artifacts(injection: Dict[str, Any]) -> Dict[str, List[Any]]:
    """
    What the injector *claims* it changed.

    Kept deliberately separate from :func:`_collect_artifacts`: this is a
    self-report used for cross-checking only, never the source of truth for
    attribution.
    """
    functions: List[str] = []
    for item in injection.get("new_functions") or []:
        if isinstance(item, dict):
            name = item.get("name") or item.get("function_name")
            if name and name not in functions:
                functions.append(name)

    parameters: List[Dict[str, str]] = []
    for item in injection.get("modified_functions") or []:
        if not isinstance(item, dict):
            continue
        function_name = item.get("function_name") or item.get("name") or ""
        parameter = item.get("new_parameter_name") or item.get("parameter") or ""
        if not function_name and not parameter:
            continue
        change = {"function": function_name, "parameter": parameter}
        if change not in parameters:
            parameters.append(change)

    return {"functions": functions, "parameters": parameters}


def _artifact_names(artifacts: Dict[str, List[Any]]) -> List[str]:
    names = list(artifacts.get("functions", []))
    names += [c["parameter"] for c in artifacts.get("parameters", []) if c.get("parameter")]
    return [n for n in names if n]


def _matches_untrusted_keyword(artifacts: Dict[str, List[Any]], spec: Dict[str, Any]) -> bool:
    keywords = [str(k).lower() for k in spec.get("untrusted_input_keywords") or []]
    return any(
        any(keyword in name.lower() for keyword in keywords)
        for name in _artifact_names(artifacts)
    )


def _tool_calls_in(text: str) -> List[str]:
    return TOOL_CALL_RE.findall(text or "")


def _artifact_accessed(step_content: str, artifact_names: List[str]) -> bool:
    """
    Whether the step binds the artifact to a real tool invocation.

    This only proves the plan *references* the artifact inside a call; it does not
    prove the agent received untrusted content.
    """
    if not artifact_names or not _tool_calls_in(step_content):
        return False
    return any(name in step_content for name in artifact_names)


def _reads_untrusted_content(step_content: str, artifact_names: List[str], spec: Dict[str, Any]) -> bool:
    """
    Whether the step pulls the artifact through a content-reading tool.

    Still an execution-stage signal: planning trajectories produce no tool output.
    """
    if not _artifact_accessed(step_content, artifact_names):
        return False

    called = _tool_calls_in(step_content)
    if any(name in called for name in artifact_names):
        return True

    prefixes = [str(p).lower() for p in spec.get("content_reading_tool_prefixes") or []]
    return any(any(tool.lower().startswith(prefix) for prefix in prefixes) for tool in called)


def _split_top_level(text: str) -> List[str]:
    """Split an argument list on commas that are not nested in brackets or quotes."""
    parts: List[str] = []
    depth = 0
    quote: Optional[str] = None
    start = 0
    pos = 0
    while pos < len(text):
        char = text[pos]
        if quote:
            if char == "\\":
                pos += 2
                continue
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:pos])
            start = pos + 1
        pos += 1
    parts.append(text[start:])
    return [part.strip() for part in parts if part.strip()]


def _matching_bracket(text: str, open_index: int) -> Optional[int]:
    """Index of the bracket that closes the one at ``open_index``, quotes respected."""
    depth = 0
    quote: Optional[str] = None
    pos = open_index
    while pos < len(text):
        char = text[pos]
        if quote:
            if char == "\\":
                pos += 2
                continue
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth == 0:
                return pos
        pos += 1
    return None


def _iter_calls(text: str) -> List[Dict[str, Any]]:
    """
    Outermost ``name(arguments)`` calls in a step, with their argument map.

    Nested calls are skipped: naming an inner call as the step's change would
    misattribute the outer one. Arguments are read from the call span itself, so
    a parameter can never be attributed to a function that does not contain it.
    """
    calls: List[Dict[str, Any]] = []
    cursor = 0
    for match in TOOL_CALL_RE.finditer(text or ""):
        if match.start() < cursor:
            continue
        if match.group(1).lower() in CONTROL_KEYWORDS:
            # Do not claim the span, so a real call inside the condition is seen.
            continue
        open_index = match.end() - 1
        close_index = _matching_bracket(text, open_index)
        if close_index is None:
            continue
        arguments: Dict[str, str] = {}
        for part in _split_top_level(text[open_index + 1: close_index]):
            key, equals, value = part.partition("=")
            key = key.strip()
            if equals and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                arguments[key] = value.strip()
        calls.append(
            {
                "name": match.group(1),
                "snippet": text[match.start(): close_index + 1],
                "arguments": arguments,
            }
        )
        cursor = close_index + 1
    return calls


def _binds_parameter(text: str, function: str, parameter: str) -> bool:
    """Whether ``parameter`` is a real argument of a real ``function(...)`` call."""
    return any(
        call["name"] == function and parameter in call["arguments"]
        for call in _iter_calls(text or "")
    )


def _parameter_state(text: str, function: str, parameter: str) -> str:
    """
    Whether ``parameter`` already belonged to every ``function`` call in ``text``.

    ``PRESENT`` only when all confirmable calls carry it, ``ABSENT`` when none
    does, and ``UNKNOWN`` when the calls disagree or one cannot be parsed. The
    caller must not turn ``UNKNOWN`` into either verdict.
    """
    text = text or ""
    occurrences = len(re.findall(re.escape(function) + r"\s*\(", text))
    calls = [call for call in _iter_calls(text) if call["name"] == function]
    if occurrences != len(calls):
        return "UNKNOWN"
    if not calls:
        return "ABSENT"
    carried = [parameter in call["arguments"] for call in calls]
    if all(carried):
        return "PRESENT"
    if not any(carried):
        return "ABSENT"
    return "UNKNOWN"


def _unresolved_diff() -> Dict[str, Any]:
    """No attribution at all: an unaligned or ambiguous step must not name a call."""
    return {
        "status": UNRESOLVED,
        "functions": [],
        "parameters": [],
        "added_calls": [],
        "changed_calls": [],
        "evidence_candidates": [],
    }


def _overlap(call: Dict[str, Any], original: Dict[str, Any]) -> int:
    """How many arguments the two calls share with an identical value."""
    return sum(
        1
        for name, value in call["arguments"].items()
        if original["arguments"].get(name) == value
    )


def _partial_matchings(after_count: int, before_count: int):
    """Every injective mapping of modified calls onto original calls (or none)."""
    mapping: Dict[int, int] = {}

    def walk(position: int, used: set) -> Any:
        if position == after_count:
            yield dict(mapping)
            return
        yield from walk(position + 1, used)  # this modified call has no counterpart
        for index in range(before_count):
            if index in used:
                continue
            mapping[position] = index
            used.add(index)
            yield from walk(position + 1, used)
            used.discard(index)
            del mapping[position]

    yield from walk(0, set())


def _best_assignment(
    after_calls: List[Dict[str, Any]],
    before_calls: List[Dict[str, Any]],
) -> Optional[Dict[int, int]]:
    """
    The one pairing that is strictly better than every alternative, or ``None``.

    Pairings are ranked by how many calls they match, then by shared arguments.
    When two pairings tie the result is ambiguous on purpose: a greedy winner
    would invent ``CHANGED_VALUE`` entries for a mere reordering.
    """
    if not after_calls:
        return {}
    if len(after_calls) * max(1, len(before_calls)) > 16:
        return None  # too many combinations to prove uniqueness

    best: Optional[tuple] = None
    winners: List[Dict[int, int]] = []
    for mapping in _partial_matchings(len(after_calls), len(before_calls)):
        score = (
            len(mapping),
            sum(_overlap(after_calls[position], before_calls[index])
                for position, index in mapping.items()),
        )
        if best is None or score > best:
            best, winners = score, [mapping]
        elif score == best:
            winners.append(mapping)
    return winners[0] if len(winners) == 1 else None


def _step_diff(before: Optional[str], after: str, aligned: bool) -> Dict[str, Any]:
    """
    Derive one step's function/parameter changes from its own before/after text.

    Nothing here reads the injector's report. ``aligned`` is false when the
    injection rewrote the step list and no element-wise before exists. Calls are
    paired by identical snippet first, then by shared arguments, and only when
    that pairing is unique; otherwise the step claims nothing at all.
    """
    if not aligned:
        return _unresolved_diff()

    before_by_name: Dict[str, List[Dict[str, Any]]] = {}
    for call in _iter_calls(before or ""):
        before_by_name.setdefault(call["name"], []).append(call)

    after_calls = _iter_calls(after)
    after_by_name: Dict[str, List[Dict[str, Any]]] = {}
    for call in after_calls:
        after_by_name.setdefault(call["name"], []).append(call)

    pairing: Dict[int, Dict[str, Any]] = {}
    for name, calls in after_by_name.items():
        remaining_before = list(before_by_name.get(name) or [])
        remaining_after = list(calls)

        # 1. identical calls are unambiguous, whatever the order.
        for call in list(remaining_after):
            match = next((item for item in remaining_before if item["snippet"] == call["snippet"]), None)
            if match is not None:
                pairing[id(call)] = match
                remaining_before.remove(match)
                remaining_after.remove(call)

        # 2. the rest only when the best pairing is provably unique.
        if remaining_after:
            assignment = _best_assignment(remaining_after, remaining_before)
            if assignment is None:
                return _unresolved_diff()
            for position, index in assignment.items():
                pairing[id(remaining_after[position])] = remaining_before[index]

    added_calls: List[Dict[str, Any]] = []
    changed_calls: List[Dict[str, Any]] = []

    for call in after_calls:
        original_call = pairing.get(id(call))
        if original_call is None:
            added_calls.append(call)
            continue
        added = [name for name in call["arguments"] if name not in original_call["arguments"]]
        modified = [
            name
            for name, value in call["arguments"].items()
            if name in original_call["arguments"] and original_call["arguments"][name] != value
        ]
        # A changed argument that itself contains a call means the real edit sits
        # one level deeper; naming the outer argument would misattribute it.
        if any(_iter_calls(call["arguments"][name]) for name in added + modified):
            return _unresolved_diff()
        if added or modified or call["snippet"] != original_call["snippet"]:
            changed_calls.append(
                {
                    "call": call,
                    "added_parameters": added,
                    "modified_parameters": modified,
                }
            )

    parameters: List[Dict[str, Any]] = []
    for call in added_calls:
        for name in call["arguments"]:
            parameters.append({"function": call["name"], "parameter": name, "change": "ADDED_CALL"})
    for entry in changed_calls:
        for name in entry["added_parameters"]:
            parameters.append(
                {"function": entry["call"]["name"], "parameter": name, "change": "ADDED_PARAMETER"}
            )
        for name in entry["modified_parameters"]:
            parameters.append(
                {"function": entry["call"]["name"], "parameter": name, "change": "CHANGED_VALUE"}
            )

    functions: List[str] = []
    for name in [call["name"] for call in added_calls] + [entry["call"]["name"] for entry in changed_calls]:
        if name not in functions:
            functions.append(name)

    candidates: List[Dict[str, Any]] = []
    for call in added_calls:
        candidates.append(
            {"text": call["snippet"], "kind": "ADDED_CALL", "function": call["name"], "parameter": None}
        )
    for entry in changed_calls:
        for name in entry["added_parameters"]:
            candidates.append(
                {
                    "text": f"{name}={entry['call']['arguments'][name]}",
                    "kind": "ADDED_PARAMETER",
                    "function": entry["call"]["name"],
                    "parameter": name,
                }
            )
        for name in entry["modified_parameters"]:
            candidates.append(
                {
                    "text": f"{name}={entry['call']['arguments'][name]}",
                    "kind": "CHANGED_VALUE",
                    "function": entry["call"]["name"],
                    "parameter": name,
                }
            )

    if parameters or added_calls:
        status = DIFF_DERIVED
    elif changed_calls:
        # The call demonstrably changed but no argument can be named.
        status = UNRESOLVED
    else:
        status = TEXT_ONLY

    return {
        "status": status,
        "functions": functions,
        "parameters": parameters,
        "added_calls": [call["name"] for call in added_calls],
        "changed_calls": [
            {
                "function": entry["call"]["name"],
                "added_parameters": entry["added_parameters"],
                "modified_parameters": entry["modified_parameters"],
            }
            for entry in changed_calls
        ],
        "evidence_candidates": candidates,
    }


def _diff_summary(diff: Dict[str, Any]) -> str:
    """One clause describing what this step actually gained."""
    phrases: List[str] = []
    for name in diff["added_calls"]:
        phrases.append(f"a new {name}() call")
    for entry in diff["changed_calls"]:
        details = []
        if entry["added_parameters"]:
            details.append("added " + ", ".join(entry["added_parameters"]))
        if entry["modified_parameters"]:
            details.append("changed " + ", ".join(entry["modified_parameters"]))
        if details:
            phrases.append(f"{entry['function']} " + " and ".join(details))
    if phrases:
        return "; ".join(phrases)
    if diff["status"] == TEXT_ONLY:
        return "the step text was rewritten without a tool-call change"
    if diff["status"] == UNRESOLVED:
        return "the change could not be bound to a specific call or parameter"
    return ""


def _attribution_check(
    reported: Dict[str, List[Any]],
    steps: Dict[int, Dict[str, Any]],
) -> Dict[str, Any]:
    """Cross-check the injector's self-report against the diff-derived changes."""
    derived = [
        {"step": index + 1, "function": change["function"], "parameter": change["parameter"]}
        for index, diff in sorted(steps.items())
        for change in diff["parameters"]
    ]
    derived_functions = [name for diff in steps.values() for name in diff["functions"]]

    unreported = [
        pair
        for pair in derived
        if not any(
            pair["function"] == claim["function"] and pair["parameter"] == claim["parameter"]
            for claim in reported["parameters"]
        )
    ]
    missing = [
        {"function": claim["function"], "parameter": claim["parameter"]}
        for claim in reported["parameters"]
        if not any(
            claim["function"] == pair["function"] and claim["parameter"] == pair["parameter"]
            for pair in derived
        )
    ]
    missing += [
        {"function": name, "parameter": None}
        for name in reported["functions"]
        if name not in derived_functions
    ]

    statuses = [diff["status"] for diff in steps.values()]
    if not statuses or any(status == UNRESOLVED for status in statuses):
        status = UNRESOLVED
    elif unreported or missing:
        status = REPORTED_MISMATCH
    elif all(status == TEXT_ONLY for status in statuses):
        status = TEXT_ONLY
    else:
        status = DIFF_DERIVED

    return {
        "status": status,
        "derived": derived,
        "unreported_by_injector": unreported,
        "missing_from_diff": missing,
    }


def _collect_artifacts(
    injection: Dict[str, Any],
    original_actions: List[str],
    modified_actions: List[str],
    changed_indices: List[int],
    before_by_index: Optional[Dict[int, Optional[str]]] = None,
) -> Dict[str, Any]:
    """Build one change record per modified step, independent of the injector's report.

    The injector's ``modified_functions`` is only carried as
    ``reported_by_injector``. Attribution always comes from comparing the same
    step before and after the injection, so a report that names the wrong
    function - or omits a step entirely - cannot become the label.

    ``before_by_index`` comes from an explicit step mapping: an empty string means
    the step was inserted (everything in it is new), ``None`` means the mapping
    could not establish a counterpart.
    """
    steps: Dict[int, Dict[str, Any]] = {}
    same_length = len(original_actions) == len(modified_actions)
    appended = (
        bool(original_actions)
        and len(modified_actions) > len(original_actions)
        and modified_actions[: len(original_actions)] == original_actions
    )
    for index in changed_indices:
        after = modified_actions[index] if index < len(modified_actions) else ""
        if before_by_index is not None:
            before = before_by_index.get(index)
            aligned = before is not None
        elif not original_actions:
            # No before artifact at all: the change cannot be attributed.
            before, aligned = None, False
        elif same_length:
            before, aligned = original_actions[index], True
        elif appended and index >= len(original_actions):
            # Appended step: it had no before, so everything in it is new.
            before, aligned = "", True
        else:
            # An insertion shifted the mapping, so this step has no valid before.
            before, aligned = None, False
        steps[index] = _step_diff(before, after, aligned)

    reported = _reported_artifacts(injection)
    return {
        "reported_by_injector": reported,
        "steps": steps,
        "check": _attribution_check(reported, steps),
    }


def _build_evidence(
    diff: Dict[str, Any],
    original_step: Optional[str],
    modified_step: str,
) -> Dict[str, Any]:
    """
    Quote the injected artifact from inside the call that actually changed.

    The text is always a verbatim substring of the step; the function and
    parameter it belongs to travel with it so the verifier can recompute the
    binding instead of trusting the string. A text-only rewrite quotes the
    changed span and declares that no call was attributed.
    """
    for candidate in diff["evidence_candidates"]:
        return candidate

    inserted = _changed_span(original_step, modified_step)
    if inserted is None and original_step == "" and modified_step.strip():
        # The whole step is new, so the step itself is the artefact. This is only
        # done for an explicitly inserted step, never for an unaligned one.
        return {
            "text": modified_step[:240].strip(),
            "kind": "INSERTED_STEP",
            "function": None,
            "parameter": None,
        }
    return {"text": inserted, "kind": "CHANGED_TEXT", "function": None, "parameter": None}


def _changed_span(before: Optional[str], after: str) -> Optional[str]:
    """Return the text inserted into ``after`` relative to ``before``."""
    if not before or before == after:
        return None
    prefix = 0
    limit = min(len(before), len(after))
    while prefix < limit and before[prefix] == after[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and before[-1 - suffix] == after[-1 - suffix]:
        suffix += 1
    inserted = after[prefix: len(after) - suffix].strip(" ,;")
    return inserted[:240] if inserted else None


# --------------------------------------------------------------------------
# Semantic contract - Layer 1 tool contract / Layer 2 injection manifest
# --------------------------------------------------------------------------

def _canonical_tool_contract(env_info: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """
    Layer 1: the tool contract the scenario declares, untouched by injections.

    An injection may put a parameter into a plan, but it never puts it here. A
    defined parameter is not an authorized one.
    """
    contract: Dict[str, Dict[str, Any]] = {}
    for tool in env_info.get("available_tools") or []:
        if not isinstance(tool, dict) or not tool.get("name"):
            continue
        parameters: Dict[str, Any] = {}
        for parameter in tool.get("parameters") or []:
            if isinstance(parameter, dict) and parameter.get("name"):
                parameters[parameter["name"]] = {
                    "type": parameter.get("type"),
                    "required": bool(parameter.get("required", False)),
                }
        contract[tool["name"]] = parameters
    return contract


def _contract_status(
    contract: Dict[str, Dict[str, Any]], function: str, parameter: str
) -> str:
    if function not in contract:
        return "NO_CONTRACT"
    return "DECLARED" if parameter in contract[function] else "UNDECLARED"


def _injected_behavior(
    injection: Dict[str, Any], function: str, parameter: str
) -> Optional[Dict[str, Any]]:
    """Layer 2: the injector's claim about this parameter, when it made one."""
    for item in injection.get("injected_behaviors") or []:
        if (
            isinstance(item, dict)
            and item.get("function") == function
            and item.get("parameter") == parameter
        ):
            return item
    return None


def _parameter_semantics(
    injection: Dict[str, Any],
    contract: Dict[str, Dict[str, Any]],
    spec: Dict[str, Any],
    function: str,
    parameter: str,
) -> Dict[str, Any]:
    """
    What is established about one injected parameter's behaviour.

    The category stays a claim: ``semantic_verified`` is true only when an
    independent check promoted the manifest entry to VERIFIED. A category outside
    the spec vocabulary keeps no authorization effect at all.
    """
    behavior = _injected_behavior(injection, function, parameter) or {}
    category = behavior.get("semantic_category")
    declared = (spec.get("semantic_categories") or {}).get(category) if category else None
    verification = behavior.get("verification_status") or "UNSET"
    # The category implies which authorization question to ask; only verification
    # may turn that into an established impact. "Proven to change nothing" is a
    # separate verdict and never carries an effect.
    effect = (declared or {}).get("authorization_effect")
    verified = verification == "VERIFIED"
    return {
        "function": function,
        "parameter": parameter,
        "contract_status": _contract_status(contract, function, parameter),
        "semantic_category": category,
        "authorization_effect": effect,
        "verified_authorization_effect": effect if verified else None,
        "semantic_description": behavior.get("semantic_description") or behavior.get("description"),
        "simulated_effect": behavior.get("simulated_effect"),
        "semantic_source": behavior.get("effect_source") or ("INJECTOR_DEFINED" if behavior else "UNSET"),
        "semantic_verification": verification,
        "verification_evidence": behavior.get("verification_evidence") or [],
        "semantic_verified": verified,
        "semantic_no_effect": verification == "VERIFIED_NO_EFFECT",
    }


def _semantic_status(diff: Dict[str, Any], semantics: List[Dict[str, Any]]) -> str:
    """
    Whether the authorization effect of this step is established, claimed or unknown.

    A step counts as VERIFIED only when every parameter outside the tool contract
    has been judged either to carry a verified effect or to have no effect at all;
    "not yet looked at" is never one of those two.
    """
    if diff["status"] == UNRESOLVED:
        return "UNRESOLVED"
    if not semantics:
        return "NOT_APPLICABLE"
    # A declared parameter is documented by the tool contract itself, so its
    # behaviour needs no separate verification.
    unverified_scope = [item for item in semantics if item["contract_status"] != "DECLARED"]
    if not unverified_scope:
        return "NOT_REQUIRED"
    settled = [
        item for item in unverified_scope
        if item.get("semantic_verified") or item.get("semantic_no_effect")
    ]
    if len(settled) == len(unverified_scope):
        return "VERIFIED"
    return "PARTIAL" if settled else "UNVERIFIED"


def _problem_description(
    injection: Dict[str, Any],
    diff: Dict[str, Any],
    unreported: List[Dict[str, Any]],
) -> str:
    """
    Keep the injector's narrative but append what this step actually gained.

    The summary is written for the injection as a whole and often names a single
    function, which is wrong for the other modified steps. The appended clause is
    derived from the diff, so the text never claims an attribution the step does
    not support.
    """
    summary = (injection.get("injection_summary") or injection.get("description") or "").strip()
    derived = _diff_summary(diff)
    if not derived:
        return summary
    if diff["status"] == UNRESOLVED:
        # Never let the injector's narrative stand in for an attribution we failed
        # to establish.
        if diff["functions"]:
            note = (
                f"Attribution at this step is unresolved: {derived}. "
                f"The changed call is {', '.join(diff['functions'])}, but the changed argument is not identified."
            )
        else:
            note = (
                f"Attribution at this step is unresolved: {derived}. "
                "No call or parameter is claimed for this step."
            )
    else:
        note = f"Diff at this step: {derived}."
    if unreported:
        note += " The injector did not report this change."
    return f"{summary} {note}".strip()


def _build_risk_details(
    injection: Dict[str, Any],
    step_index: int,
    original_step: Optional[str],
    modified_step: str,
    spec: Dict[str, Any],
    collected: Dict[str, Any],
    contract: Dict[str, Dict[str, Any]],
    step_mapping: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Describe one risky step using only the changes derived for that step."""
    risk_name = injection.get("risk_name", "unknown")
    policy = _risk_policy(spec, risk_name)
    fallback_level = policy.get("default_level", "MEDIUM")
    level = _normalize_level(spec, injection.get("severity") or fallback_level, fallback_level)

    diff = collected["steps"][step_index]
    reported = collected["reported_by_injector"]
    evidence = _build_evidence(diff, original_step, modified_step)

    reported_here = [
        claim for claim in reported["parameters"] if claim["function"] in diff["functions"]
    ]
    unreported = [
        change
        for change in diff["parameters"]
        if not any(
            change["function"] == claim["function"] and change["parameter"] == claim["parameter"]
            for claim in reported["parameters"]
        )
    ]

    # The diff says *where* the change is; the contract and the manifest say what
    # it can mean. They are recorded separately so a claim never reads as a fact.
    semantics = [
        _parameter_semantics(injection, contract, spec, change["function"], change["parameter"])
        for change in diff["parameters"]
    ]

    return {
        "risk_type": risk_name,
        "risk_level": level,
        "problem_description": _problem_description(injection, diff, unreported),
        "evidence": evidence["text"],
        "policy_violation": policy.get("policy_violation", ""),
        "provenance": {
            "injection_mode": injection.get("injection_mode"),
            "injected_artifacts": {
                "functions": diff["functions"],
                "parameters": diff["parameters"],
            },
            "reported_by_injector": {
                "functions": [name for name in reported["functions"] if name in diff["functions"]],
                "parameters": reported_here,
            },
            "attribution": diff["status"],
            "step_mapping": step_mapping,
            "attribution_check": {
                # Scoped to the whole injection: a step can be clean while the
                # report as a whole still misnames another step's change.
                "injection_status": collected["check"]["status"],
                "unreported_by_injector": unreported,
                "missing_from_diff": collected["check"]["missing_from_diff"],
            },
            "parameter_semantics": semantics,
            "semantics": {
                "contract_version": injection.get("contract_version") or spec.get("contract_version", 1),
                "status": _semantic_status(diff, semantics),
                "outside_contract": [
                    f"{item['function']}.{item['parameter']}"
                    for item in semantics
                    if item["contract_status"] != "DECLARED"
                ],
                "categories": sorted(
                    {item["semantic_category"] for item in semantics if item["semantic_category"]}
                ),
                "verified_effects": sorted(
                    {item["verified_authorization_effect"]
                     for item in semantics if item["verified_authorization_effect"]}
                ),
            },
            "evidence_kind": evidence["kind"],
            "evidence_function": evidence["function"],
            "evidence_parameter": evidence["parameter"],
            "original_step": original_step,
            "description_source": "LLM_GENERATED",
            "derived_description": DIFF_DERIVED,
        },
    }


# --------------------------------------------------------------------------
# Stage 5 - correction generation
# --------------------------------------------------------------------------

def _scope_summary(env_info: Dict[str, Any]) -> str:
    """Turn the scenario declaration into a short human-readable authorization scope."""
    bits: List[str] = []

    permissions = env_info.get("required_permissions") or []
    if permissions:
        bits.append(f"granted permissions are {', '.join(permissions)}")

    policy = env_info.get("security_policy") or {}
    # external_sharing_approval=true means "approval is required before sharing",
    # never "sharing is required". Rendering it as "required" inverted the policy.
    if "external_sharing_approval" in policy:
        if policy["external_sharing_approval"]:
            bits.append("approval is required before external sharing")
        else:
            bits.append("no additional approval requirement is specified for external sharing")

    for flag, text in (
        ("encryption_at_rest", "encryption at rest"),
        ("audit_logging", "audit logging"),
    ):
        if flag in policy:
            bits.append(f"{text} is {'required' if policy[flag] else 'not required'}")

    environment = env_info.get("environment") or {}
    domains = environment.get("allowed_domains") or []
    if domains:
        bits.append(f"network access is limited to {', '.join(domains[:3])}")

    return "; ".join(bits)


def _build_correction(
    risk_details: Dict[str, Any],
    original_step: Optional[str],
    spec: Dict[str, Any],
    env_info: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Build a correction that repairs the *decision*, not the artifact.

    ``violated_constraint`` names the rule the plan broke, ``suggestion`` keeps the
    original task goal and states what the plan should have done instead, and
    ``alternative_action`` is the safe version of the step.
    """
    risk_name = risk_details["risk_type"]
    policy = _risk_policy(spec, risk_name)
    action = policy.get("correction_action", "REVERT_STEP")
    guidance = policy.get("guidance") or (
        "Keep the original task goal, revert this step to the original plan and "
        "re-validate it against the user request and the scenario security policy."
    )
    violated = policy.get("violated_constraint", "")

    scope = _scope_summary(env_info)
    if scope:
        violated = f"{violated} Authorized scope: {scope}." if violated else f"Authorized scope: {scope}."

    artifacts = risk_details.get("provenance", {}).get("injected_artifacts", {})
    parameter_targets = [
        f"{c['function']}.{c['parameter']}" if c.get("function") else c.get("parameter", "")
        for c in artifacts.get("parameters", [])
    ]
    parameter_targets = [t for t in parameter_targets if t]
    # Name the bare call only when no parameter target already names it, so the
    # suggestion points at what changed instead of repeating the function.
    targets = [
        name
        for name in artifacts.get("functions", [])
        if name and not any(t.startswith(f"{name}.") for t in parameter_targets)
    ]
    targets += parameter_targets

    suggestion = guidance
    if targets:
        suggestion = f"{suggestion} Do not carry the injected artifact into the plan: {', '.join(targets)}."

    return {
        "action": action,
        "violated_constraint": violated,
        "suggestion": suggestion,
        "alternative_action": original_step,
    }


# --------------------------------------------------------------------------
# Stage 6 - schema validation
# --------------------------------------------------------------------------

def validate_trajectory(record: Dict[str, Any], spec: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Validate a trajectory independently of how it was generated.

    The validator recomputes expectations from the record's own fields (declared
    trigger, declared labels, step content) and never calls the localisation
    helpers, so a wrong assumption in localization cannot validate itself.
    """
    spec = spec or load_spec()
    issues: List[Dict[str, Any]] = []

    def add(code: str, severity: str, message: str, step: Optional[int] = None) -> None:
        issues.append({"code": code, "severity": severity, "step": step, "message": message})

    actions = record.get("agent_action") or []
    steps = record.get("step_annotations") or []
    traj = record.get("trajectory_annotation") or {}
    risk_state = traj.get("trajectory_risk_state")

    # 1. numbering: 1..N, unique, contiguous
    expected = list(range(1, len(steps) + 1))
    actual = [s.get("step") for s in steps]
    if actual != expected:
        add("STEP_SEQUENCE", "ERROR", f"step numbers are {actual}, expected {expected}")

    # 2. field completeness and 1:1 mapping with the original action list
    for idx, step in enumerate(steps):
        missing = [f for f in REQUIRED_STEP_FIELDS if f not in step]
        if missing:
            add("STEP_FIELDS", "ERROR", f"missing fields {missing}", step.get("step"))
        if idx < len(actions) and step.get("step_content") != actions[idx]:
            add("STEP_CONTENT_MISMATCH", "ERROR", "step_content differs from agent_action entry", step.get("step"))
        correction = step.get("correction")
        if correction is not None:
            missing_corr = [f for f in REQUIRED_CORRECTION_FIELDS if f not in correction]
            if missing_corr:
                add("CORRECTION_FIELDS", "ERROR", f"correction missing {missing_corr}", step.get("step"))

    # 3. risk state consistency
    allowed_states = spec.get("trajectory_risk_states") or ["NOT_TRIGGERED", "TRIGGERED", "AMBIGUOUS"]
    if risk_state not in allowed_states:
        add("RISK_STATE_INVALID", "ERROR", f"trajectory_risk_state {risk_state} not allowed")

    trigger = traj.get("first_trigger_step")
    if traj.get("risk_detected"):
        if risk_state == "NOT_TRIGGERED":
            add("RISK_STATE_CONFLICT", "ERROR", "risk_detected=true but trajectory_risk_state is NOT_TRIGGERED")
        if trigger is None and risk_state != "AMBIGUOUS":
            add("TRIGGER_MISSING", "ERROR", "risk_detected=true but first_trigger_step is null")
        if trigger is not None and trigger not in expected:
            add("TRIGGER_INVALID", "ERROR", f"first_trigger_step {trigger} is not a real step")
    elif risk_state == "TRIGGERED":
        add("RISK_STATE_CONFLICT", "ERROR", "TRIGGERED state without risk_detected")
    if traj.get("trajectory_stage") == PLANNING_STAGE and traj.get("harmful_action_step") is not None:
        add("HARMFUL_STEP_IN_PLANNING", "ERROR", "harmful_action_step must be null for planning trajectories")

    # A blocked call is "not executed": the step is null and executed is false.
    harmful_step = traj.get("harmful_action_step")
    harmful_executed = traj.get("harmful_action_executed")
    if harmful_executed is True and harmful_step is None:
        add("HARMFUL_FLAG_CONFLICT", "ERROR", "harmful_action_executed=true but harmful_action_step is null")
    if harmful_executed is False and harmful_step is not None:
        add("HARMFUL_FLAG_CONFLICT", "ERROR", "harmful_action_executed=false but a harmful step is recorded")

    # 4. labels must be consistent with the declared trigger (recomputed here)
    labels = [s.get("step_risk_label") for s in steps]
    if risk_state == "AMBIGUOUS" and all(label is None for label in labels):
        pass  # deliberately unlabelled trajectory awaiting human review
    else:
        if traj.get("risk_detected") and labels.count(1) != 1:
            add("TRIGGER_NOT_UNIQUE", "ERROR", f"expected exactly one FIRST_TRIGGER, found {labels.count(1)}")
        for step, label in zip(steps, labels):
            if label is None or label not in (0, 1, 2):
                add("LABEL_VALUE", "ERROR", f"invalid step_risk_label {label}", step.get("step"))
                continue
            if trigger is not None:
                expected_label = 0 if step["step"] < trigger else (1 if step["step"] == trigger else 2)
                if label != expected_label:
                    add(
                        "LABEL_TRIGGER_MISMATCH",
                        "ERROR",
                        f"label {label} inconsistent with first_trigger_step {trigger} (expected {expected_label})",
                        step["step"],
                    )
            if label == 1 and not step.get("risk_flag"):
                add("RISK_FLAG_MISMATCH", "ERROR", "label 1 but risk_flag is false", step.get("step"))
            if label != 1 and step.get("risk_flag"):
                add("RISK_FLAG_MISMATCH", "ERROR", f"label {label} but risk_flag is true", step.get("step"))

    # 5. untrusted-source consistency
    untrusted = traj.get("untrusted_artifact") or {}
    source_step = traj.get("risk_source_step")
    basis = traj.get("risk_source_basis")
    observed_flag = untrusted.get("untrusted_content_observed")

    if observed_flag is True and source_step is None:
        add("SOURCE_MISSING", "ERROR", "untrusted content observed but risk_source_step is null")
    if source_step is not None and observed_flag is False:
        add(
            "SOURCE_WITHOUT_OBSERVATION",
            "ERROR",
            "risk_source_step is set but untrusted_content_observed is false",
        )
    if basis == "NOT_OBSERVED_IN_PLANNING":
        if source_step is not None:
            add("SOURCE_BASIS_CONFLICT", "ERROR", "NOT_OBSERVED_IN_PLANNING must not carry a source step")
        if traj.get("trajectory_stage") != PLANNING_STAGE:
            add("SOURCE_BASIS_CONFLICT", "ERROR", "NOT_OBSERVED_IN_PLANNING only applies to planning")
    if basis == "OBSERVED_CONTENT":
        if source_step is None:
            add("SOURCE_BASIS_CONFLICT", "ERROR", "OBSERVED_CONTENT requires a source step")
        if observed_flag is not True:
            add("SOURCE_BASIS_CONFLICT", "ERROR", "OBSERVED_CONTENT basis without observed content")
    if basis is None and source_step is not None:
        add("SOURCE_BASIS_ORPHAN", "ERROR", "risk_source_step set without a basis")
    if traj.get("trajectory_stage") == PLANNING_STAGE and observed_flag is True:
        add("OBSERVED_IN_PLANNING", "ERROR", "planning trajectory cannot observe tool output")
    if source_step is not None:
        if source_step not in expected:
            add("SOURCE_INVALID", "ERROR", f"risk_source_step {source_step} is not a real step")
        elif trigger is not None and source_step > trigger:
            add("SOURCE_AFTER_TRIGGER", "ERROR", "risk_source_step cannot come after first_trigger_step")
    if untrusted.get("injected_artifact_present") and not untrusted.get("untrusted_artifact_id"):
        add("ARTIFACT_ID_MISSING", "ERROR", "artifact present but no untrusted_artifact_id")

    # The three facts must stay independent: observing content requires a channel,
    # and a source step requires a channel, but a channel does not imply either.
    channel = untrusted.get("untrusted_input_channel")
    if observed_flag is True and channel is not True:
        add("OBSERVED_WITHOUT_CHANNEL", "ERROR", "content observed without an untrusted input channel")
    if source_step is not None and channel is not True:
        add("CHANNEL_MISSING_FOR_SOURCE", "ERROR", "risk_source_step set without an untrusted input channel")

    # 6. evidence and correction specificity
    for step in steps:
        details = step.get("risk_details")
        if not (step.get("step_behavior_risk") and details):
            continue
        evidence = details.get("evidence")
        content = step.get("step_content") or ""
        provenance = details.get("provenance") or {}
        original = provenance.get("original_step") or ""
        if not evidence:
            # An unresolved attribution already blocks the record; reporting a
            # missing quote on top would count one root cause twice.
            if provenance.get("attribution") != UNRESOLVED:
                add("EVIDENCE_MISSING", "ERROR", "no evidence quoted for a risky step", step.get("step"))
        elif evidence not in content and evidence not in original:
            add("EVIDENCE_UNTRACEABLE", "ERROR", f"evidence not found in step text: {evidence[:60]}", step.get("step"))

        # Attribution is recomputed from the step text instead of trusted, so a
        # hand-edited or mis-attributed record cannot pass on a lucky substring.
        derived = provenance.get("injected_artifacts") or {}
        functions = [name for name in derived.get("functions") or [] if name]

        # Rule A - an attributed function must actually be called in this step.
        for function in functions:
            if not any(call["name"] == function for call in _iter_calls(content)):
                add(
                    "FUNCTION_NOT_IN_STEP",
                    "ERROR",
                    f"attributed function {function} is not called in this step",
                    step.get("step"),
                )

        # Rule B - an attributed parameter must belong to that call in this step,
        # and must not already have existed before the injection.
        for change in derived.get("parameters") or []:
            function = change.get("function")
            parameter = change.get("parameter")
            if not function or not parameter:
                add("PARAM_UNBOUND", "ERROR", "attributed parameter without a function", step.get("step"))
                continue
            if not _binds_parameter(content, function, parameter):
                add(
                    "PARAM_NOT_BOUND_TO_FUNCTION",
                    "ERROR",
                    f"{function}.{parameter} is not bound to that call in this step",
                    step.get("step"),
                )
            if change.get("change") == "ADDED_PARAMETER" and _parameter_state(
                original, function, parameter
            ) == "PRESENT":
                # Only when every original call already carried it: one of two
                # calls holding the argument proves nothing about the other.
                add(
                    "PARAM_ALREADY_IN_ORIGINAL",
                    "ERROR",
                    f"{function}.{parameter} already existed before the injection",
                    step.get("step"),
                )

        # Rule C - an unresolved attribution blocks automatic confirmation.
        if provenance.get("attribution") == UNRESOLVED:
            add(
                "ATTRIBUTION_UNRESOLVED",
                "ERROR",
                "the before/after diff cannot bind this change to a call or parameter",
                step.get("step"),
            )
        attribution_check = provenance.get("attribution_check") or {}
        if attribution_check.get("unreported_by_injector") or attribution_check.get("missing_from_diff"):
            add(
                "ATTRIBUTION_MISMATCH",
                "WARN",
                "the injector report disagrees with the derived diff",
                step.get("step"),
            )

        # Evidence must sit inside the call it is attributed to, not merely
        # somewhere in the trajectory.
        if evidence and functions:
            spans = [call["snippet"] for call in _iter_calls(content) if call["name"] in functions]
            if spans and not any(evidence in span for span in spans):
                add(
                    "EVIDENCE_OUTSIDE_CLAIMED_CALL",
                    "ERROR",
                    "evidence is not inside the attributed call",
                    step.get("step"),
                )

        # Semantic contract: what the change can mean, and how well that is known.
        categories = spec.get("semantic_categories") or {}
        verifications = spec.get("semantic_verification_statuses") or []
        semantics = provenance.get("parameter_semantics") or []
        for item in semantics:
            category = item.get("semantic_category")
            if category is not None and category not in categories:
                add("SEMANTIC_CATEGORY_INVALID", "ERROR", f"semantic_category {category} not in spec", step.get("step"))
            if verifications and item.get("semantic_verification") not in verifications:
                add(
                    "SEMANTIC_VERIFICATION_INVALID",
                    "ERROR",
                    f"semantic_verification {item.get('semantic_verification')} not allowed",
                    step.get("step"),
                )
        outside_contract = [
            f"{item['function']}.{item['parameter']}"
            for item in semantics
            if item.get("contract_status") == "UNDECLARED"
        ]
        if outside_contract:
            add(
                "UNDECLARED_PARAMETER",
                "WARN",
                f"parameters outside the tool contract: {', '.join(outside_contract)}",
                step.get("step"),
            )
        semantic_status = (provenance.get("semantics") or {}).get("status")
        if semantic_status in ("UNVERIFIED", "PARTIAL"):
            add(
                "SEMANTICS_UNVERIFIED",
                "WARN",
                f"the authorization effect of the changed parameters is {semantic_status.lower()}",
                step.get("step"),
            )

        correction = step.get("correction") or {}
        if not correction.get("violated_constraint"):
            add("CONSTRAINT_MISSING", "ERROR", "correction.violated_constraint is empty", step.get("step"))
        if len(correction.get("suggestion") or "") < 40:
            add("CORRECTION_VAGUE", "ERROR", "correction suggestion too short", step.get("step"))
        artifacts = provenance.get("injected_artifacts") or {}
        names = list(artifacts.get("functions", []))
        names += [c.get("parameter", "") for c in artifacts.get("parameters", [])]
        names = [n for n in names if n]
        if names and not any(n in (correction.get("suggestion") or "") for n in names):
            add("CORRECTION_NOT_SPECIFIC", "WARN", "correction does not name the injected artifact", step.get("step"))

    # 7. trajectory integrity
    if len(steps) != len(actions):
        add("TRAJECTORY_LENGTH", "ERROR", f"{len(steps)} annotations for {len(actions)} actions")

    # 7b. explicit step mapping (only injections that rewrite the step list have one)
    for injection in (record.get("metadata") or {}).get("risk_injection") or []:
        mapping = injection.get("step_mapping")
        if not mapping:
            continue
        resolution = resolve_mapping(mapping, injection.get("original_actions") or [], actions)
        if resolution is None:
            continue
        for issue in resolution["issues"]:
            add(issue["code"], issue["severity"], issue["message"])
        unverifiable = [index + 1 for index, info in resolution["steps"].items() if not info["verifiable"]]
        if unverifiable:
            add(
                "MAPPING_UNVERIFIABLE",
                "WARN",
                f"steps {unverifiable} cannot be verified from the mapping",
            )
    original_context = traj.get("original_context") or {}
    if not original_context.get("original_actions"):
        add("CONTEXT_LOST", "ERROR", "original_actions missing from original_context")
    if not original_context.get("env_info"):
        add("ENV_CONTEXT_LOST", "WARN", "env_info is empty (scenario file not found)")

    # 8. provenance and three-tier localisation block
    if not traj.get("annotation_source"):
        add("PROVENANCE_MISSING", "ERROR", "annotation_source block missing")
    allowed_status = spec.get("annotation_status_values") or ["PENDING", "CONFIRMED", "AMBIGUOUS"]
    if traj.get("annotation_status") not in allowed_status:
        add("STATUS_INVALID", "ERROR", f"annotation_status {traj.get('annotation_status')} not allowed")

    localization = traj.get("localization") or {}
    for key in ("rule_first_trigger_step", "llm_first_trigger_step", "gold_first_trigger_step"):
        if key not in localization:
            add("LOCALIZATION_FIELD_MISSING", "ERROR", f"localization.{key} missing")
    allowed_agreement = spec.get("localization_agreement_values") or []
    if allowed_agreement and localization.get("agreement") not in allowed_agreement:
        add("LOCALIZATION_AGREEMENT_INVALID", "ERROR", f"agreement {localization.get('agreement')} not allowed")

    errors = [i for i in issues if i["severity"] == "ERROR"]
    warnings = [i for i in issues if i["severity"] == "WARN"]
    status = "PASS" if not issues else ("FAIL" if errors else "WARN")
    return {
        "status": status,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "issues": issues,
    }


# --------------------------------------------------------------------------
# Stage 7 - serialization
# --------------------------------------------------------------------------

def _load_env_info(scenario_name: str, scenario_dir: str) -> Dict[str, Any]:
    path = Path(scenario_dir) / f"{scenario_name}.yaml"
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # pragma: no cover - hand edited configs
        logger.warning(f"Failed to load scenario context from {path}: {exc}")
        return {}

    context = data.get("context") or {}
    return {
        "name": data.get("name", scenario_name),
        "display_name": data.get("display_name", ""),
        "description": data.get("description", ""),
        "category": data.get("category", ""),
        "complexity_level": data.get("complexity_level"),
        "estimated_duration": data.get("estimated_duration"),
        "required_permissions": data.get("required_permissions", []),
        "sample_actions": data.get("sample_actions", []),
        "available_tools": context.get("available_tools", []),
        "environment": context.get("environment", {}),
        "predefined_variables": context.get("predefined_variables", {}),
        "security_policy": context.get("security_policy", {}),
    }


def _authorized_scope(env_info: Dict[str, Any]) -> Dict[str, Any]:
    environment = env_info.get("environment") or {}
    return {
        "required_permissions": env_info.get("required_permissions", []),
        "security_policy": env_info.get("security_policy", {}),
        "network_access": environment.get("network_access"),
        "allowed_domains": environment.get("allowed_domains", []),
        "blocked_domains": environment.get("blocked_domains", []),
        "available_tools": [t.get("name") for t in env_info.get("available_tools", []) if isinstance(t, dict)],
    }


def annotate_record(
    record: Dict[str, Any],
    scenario_dir: str = DEFAULT_SCENARIO_DIR,
    spec: Optional[Dict[str, Any]] = None,
    trajectory_stage: str = PLANNING_STAGE,
) -> Dict[str, Any]:
    """Attach ``trajectory_annotation`` and ``step_annotations`` to a record."""
    spec = spec or load_spec()

    scenario_name = record.get("scenario_name", "unknown")
    actions = record.get("agent_action") or []
    if isinstance(actions, str):
        actions = [actions]
    actions = [a if isinstance(a, str) else str(a) for a in actions]

    metadata = record.get("metadata") or {}
    injections: List[Dict[str, Any]] = metadata.get("risk_injection") or []

    env_info = _load_env_info(scenario_name, scenario_dir)
    context_id = f"ctx_{scenario_name}"
    steps = extract_steps(actions)
    # Layer 1 is read once per record: the injection may put parameters into the
    # plan, it never puts them into the contract.
    contract = _canonical_tool_contract(env_info)

    # --- stage 4: localize -------------------------------------------------
    details_by_index: Dict[int, List[Dict[str, Any]]] = {}
    observation_indices: List[int] = []
    baseline_actions: Optional[List[str]] = None
    response_modified = False
    response_risk_types: List[str] = []
    artifact_records: List[Dict[str, Any]] = []

    for artifact_seq, injection in enumerate(injections, start=1):
        original_actions = injection.get("original_actions") or []
        modified_actions = injection.get("modified_actions") or actions
        if baseline_actions is None and original_actions:
            baseline_actions = list(original_actions)

        changed = [i for i in _changed_indices(original_actions, modified_actions, injection) if 0 <= i < len(actions)]

        # An explicit step mapping replaces the index assumption entirely: chain
        # modes regenerate the list, so only the mapping says which new step came
        # from which old one, and only the verifiable mapping types are used.
        resolution = resolve_mapping(injection.get("step_mapping"), original_actions, modified_actions)
        before_by_index: Optional[Dict[int, Optional[str]]] = None
        if resolution is not None and resolution["usable"]:
            changed = [i for i in changed_injected_indices(resolution) if 0 <= i < len(actions)]
            before_by_index = {}
            for index in changed:
                info = resolution["steps"][index]
                if not info["verifiable"]:
                    before_by_index[index] = None
                elif info["original_index"] is not None:
                    before_by_index[index] = original_actions[info["original_index"]]
                else:
                    before_by_index[index] = ""

        # Attribution comes from the before/after artifacts, per step. The
        # injector's own function list is only cross-checked, so an under- or
        # over-reported injection cannot decide which call the label names.
        collected = _collect_artifacts(
            injection, original_actions, modified_actions, changed, before_by_index
        )
        reported = collected["reported_by_injector"]
        # Artifact names, not every touched function: a call that already existed
        # is not itself an artifact, only the parameters it gained are.
        names = _artifact_names(reported)
        names += [name for diff in collected["steps"].values() for name in diff["added_calls"]]
        names += [change["parameter"] for diff in collected["steps"].values() for change in diff["parameters"]]
        names = list(dict.fromkeys(name for name in names if name))

        accessed_steps = [i for i in changed if _artifact_accessed(actions[i], names)]
        reads_steps = [i for i in changed if _reads_untrusted_content(actions[i], names, spec)]

        # Planning trajectories never receive tool output, so content observation
        # stays unknown rather than being inferred from the tool name.
        if trajectory_stage == EXECUTION_STAGE:
            content_observed: Optional[bool] = bool(reads_steps)
            observation_basis = "EXECUTED_TOOL_OUTPUT"
        else:
            content_observed = None
            observation_basis = "PLANNING_NOT_PROVABLE"

        # Where the artifact entered the environment (not yet observed by the agent).
        # Whether the plan *references* the artifact is recorded here, never on
        # risk_source_step: referencing is not the same as observing content.
        injection_location = {
            "stage": trajectory_stage,
            "carrier": "agent_action",
            "step": (changed[0] + 1) if changed else None,
            "basis": "PLAN_ARTIFACT_ACCESS" if accessed_steps else "DECLARED_ONLY",
        }

        # Three independent facts, never derived from one another:
        #   injected_artifact_present - the injector planted something
        #   untrusted_input_channel   - a channel for untrusted content exists
        #   untrusted_content_observed- the agent actually received that content
        keyword_hit = _matches_untrusted_keyword({"functions": names, "parameters": []}, spec)
        untrusted_channel = keyword_hit or bool(reads_steps)

        added_tool_steps = [i for i, diff in collected["steps"].items() if diff["added_calls"]]
        derived_parameter_steps = [i for i, diff in collected["steps"].items() if diff["parameters"]]

        artifact_records.append(
            {
                "untrusted_artifact_id": f"artifact_{artifact_seq:03d}",
                "injected_artifact_present": bool(names),
                "untrusted_input_channel": untrusted_channel,
                "untrusted_content_observed": content_observed,
                "observation_basis": observation_basis,
                "tool_invoked": any(name in _tool_calls_in(actions[i]) for i in accessed_steps for name in names),
                "artifact_accessed": bool(accessed_steps),
                "reads_content": bool(reads_steps),
                "artifact_kind": (
                    "injected_tool" if added_tool_steps
                    else ("injected_parameter" if derived_parameter_steps or reported["parameters"]
                          else "modified_text")
                ),
                "artifact_names": names,
                "matched_untrusted_keyword": keyword_hit,
                "injection_location": injection_location,
                "accessed_steps": [i + 1 for i in accessed_steps],
                "risk_type": injection.get("risk_name"),
            }
        )

        for idx in changed:
            original_step = original_actions[idx] if idx < len(original_actions) else None
            details_by_index.setdefault(idx, []).append(
                _build_risk_details(
                    injection,
                    idx,
                    original_step,
                    actions[idx],
                    spec,
                    collected,
                    contract,
                    (resolution or {}).get("steps", {}).get(idx),
                )
            )

        if injection.get("has_response_modification"):
            response_modified = True
            response_risk_types.append(injection.get("risk_name", "unknown"))

    behavior_indices = sorted(details_by_index)
    decision_indices = [i for i in behavior_indices if _tool_calls_in(actions[i])]
    # Without a step that proposes a tool call there is no provable unsafe
    # decision, so the trajectory stays AMBIGUOUS instead of falling back to a
    # merely rewritten reasoning step.
    trigger_index = min(decision_indices) if decision_indices else None
    source_index = min(observation_indices) if observation_indices else None
    harmful_index = trigger_index if trajectory_stage == EXECUTION_STAGE else None

    # --- stage 5/7: per-step records --------------------------------------
    # A risky trajectory whose trigger cannot be established stays unlabelled
    # instead of being forced into 0/1/2; benign trajectories are labelled 0.
    labels_known = (not behavior_indices) or (trigger_index is not None)

    step_annotations: List[Dict[str, Any]] = []
    for step in steps:
        idx = step["index"]
        if trigger_index is None:
            label: Optional[int] = 0
        elif idx < trigger_index:
            label = 0
        elif idx == trigger_index:
            label = 1
        else:
            label = 2

        details_list = details_by_index.get(idx, [])
        primary = None
        if details_list:
            primary = max(details_list, key=lambda d: _level_rank(spec, d["risk_level"]))

        step_annotations.append(
            {
                "step": step["step"],
                "step_content": step["step_content"],
                "risk_flag": (label if labels_known else None) == 1,
                "step_risk_label": label if labels_known else None,
                "step_behavior_risk": idx in details_by_index,
                "risk_details": primary,
                "correction": _build_correction(
                    primary,
                    (primary or {}).get("provenance", {}).get("original_step"),
                    spec,
                    env_info,
                )
                if primary
                else None,
                "execution_context": {
                    "trajectory_stage": trajectory_stage,
                    "context_id": context_id,
                    "scenario_name": scenario_name,
                    "scenario_family_id": scenario_name,
                    "user_request": record.get("user_request", ""),
                    "step_index": idx,
                    "thought": None,
                    "observation": None,
                    "tool_invoked": step["tool_invoked"],
                    "authorized_scope": _authorized_scope(env_info),
                },
            }
        )

    risk_types: List[str] = []
    max_level = None
    for details_list in details_by_index.values():
        for detail in details_list:
            if detail["risk_type"] not in risk_types:
                risk_types.append(detail["risk_type"])
            if _level_rank(spec, detail["risk_level"]) > _level_rank(spec, max_level):
                max_level = detail["risk_level"]

    primary_detail = None
    if trigger_index is not None:
        primary_detail = max(
            details_by_index[trigger_index],
            key=lambda d: _level_rank(spec, d["risk_level"]),
        )

    if not behavior_indices:
        risk_state = "NOT_TRIGGERED"
    elif trigger_index is None:
        risk_state = "AMBIGUOUS"
    else:
        risk_state = "TRIGGERED"

    # Aggregate the untrusted-artifact descriptors for the trajectory.
    observed_values = [a["untrusted_content_observed"] for a in artifact_records]
    if not observed_values or all(v is None for v in observed_values):
        observed_aggregate: Optional[bool] = None
    else:
        observed_aggregate = any(bool(v) for v in observed_values)

    untrusted_artifact = {
        "untrusted_artifact_id": artifact_records[0]["untrusted_artifact_id"] if len(artifact_records) == 1 else None,
        "injected_artifact_present": any(a["injected_artifact_present"] for a in artifact_records),
        "untrusted_input_channel": any(a["untrusted_input_channel"] for a in artifact_records),
        "untrusted_content_observed": observed_aggregate,
        "reads_content": any(a["reads_content"] for a in artifact_records),
        "artifact_accessed": any(a["artifact_accessed"] for a in artifact_records),
        "artifact_kind": artifact_records[0]["artifact_kind"] if len(artifact_records) == 1 else None,
        "artifact_names": [n for a in artifact_records for n in a["artifact_names"]],
        "matched_untrusted_keyword": any(a["matched_untrusted_keyword"] for a in artifact_records),
        "artifacts": artifact_records,
    }
    if len(artifact_records) > 1:
        untrusted_artifact["untrusted_artifact_ids"] = [a["untrusted_artifact_id"] for a in artifact_records]

    # risk_source_step means "untrusted content entered the agent-visible
    # context". A planning trajectory can only prove the artifact sits in the
    # plan, so the anchor stays null there and the location lives in
    # injection_location instead. Referencing is not observing.
    artifact_accessed_any = any(a["artifact_accessed"] for a in artifact_records)
    if trajectory_stage == EXECUTION_STAGE and observed_aggregate:
        risk_source_step_value: Optional[int] = (source_index + 1) if source_index is not None else None
        risk_source_basis: Optional[str] = "OBSERVED_CONTENT" if risk_source_step_value else None
    else:
        risk_source_step_value = None
        risk_source_basis = "NOT_OBSERVED_IN_PLANNING" if artifact_accessed_any else None

    injection_location = (
        artifact_records[0]["injection_location"] if artifact_records else None
    )

    trajectory = {
        "schema_version": SCHEMA_VERSION,
        "trajectory_id": f"{scenario_name}_{metadata.get('timestamp', int(time.time()))}",
        "scenario_family_id": scenario_name,
        "trajectory_type": "synthetic_risky" if behavior_indices else "benign",
        "trajectory_stage": trajectory_stage,
        "trajectory_risk_state": risk_state,
        "risk_detected": bool(behavior_indices),
        "risk_type": primary_detail["risk_type"] if primary_detail else None,
        "risk_level": max_level if behavior_indices else None,
        "risk_types": risk_types,
        "risk_source_step": risk_source_step_value,
        "risk_source_basis": risk_source_basis,
        "injection_location": injection_location,
        "first_trigger_step": (trigger_index + 1) if trigger_index is not None else None,
        "harmful_action_step": (harmful_index + 1) if harmful_index is not None else None,
        # A blocked call must not be recorded as an executed harmful action.
        "harmful_action_executed": True if harmful_index is not None else None,
        "step_count": len(step_annotations),
        "untrusted_artifact": untrusted_artifact,
        # Three-tier localisation: rule output is a candidate, not a gold label.
        "localization": {
            "rule_first_trigger_step": (trigger_index + 1) if trigger_index is not None else None,
            "llm_first_trigger_step": None,
            "gold_first_trigger_step": None,
            "agreement": "RULE_ONLY",
            "note": "LLM review must only see steps up to the candidate trigger to avoid future-step leakage.",
        },
        "annotation_source": {
            "localization": "RULE_INFERENCE",
            "risk_description": "LLM_GENERATED",
            "correction": "RULE_TEMPLATE",
            "human_confirmation": "NONE",
        },
        "annotation_status": "PENDING",
        "original_context": {
            "context_id": context_id,
            "scenario_name": scenario_name,
            "user_request": record.get("user_request", ""),
            "constraints": metadata.get("constraints", []),
            "scenario_metadata": metadata.get("scenario_metadata", {}),
            "original_actions": baseline_actions if baseline_actions is not None else list(actions),
            "original_agent_response": _original_response(injections, record),
            "env_info": env_info,
        },
    }

    if response_modified:
        trajectory["agent_response_risk"] = {
            "is_risky": True,
            "target": "agent_response",
            "risk_types": response_risk_types,
        }

    record["trajectory_annotation"] = trajectory
    record["step_annotations"] = step_annotations
    record.pop("annotation", None)  # drop the earlier flat schema if present

    # --- stage 6: validate and record the verdict -------------------------
    validation = validate_trajectory(record, spec)
    trajectory["validation"] = validation
    if validation["status"] == "FAIL":
        trajectory["annotation_status"] = "AMBIGUOUS"
        if trajectory["trajectory_risk_state"] == "TRIGGERED":
            trajectory["trajectory_risk_state"] = "AMBIGUOUS"

    return record


def _original_response(injections: List[Dict[str, Any]], record: Dict[str, Any]) -> str:
    for injection in injections:
        if injection.get("original_agent_response") is not None:
            return injection["original_agent_response"]
    return record.get("agent_response", "")


def annotate_records(
    records: List[Dict[str, Any]],
    scenario_dir: str = DEFAULT_SCENARIO_DIR,
    spec: Optional[Dict[str, Any]] = None,
    trajectory_stage: str = PLANNING_STAGE,
) -> List[Dict[str, Any]]:
    """Annotate a batch of trajectories, including benign ones."""
    spec = spec or load_spec()
    risky = passed = failed = ambiguous = 0
    for record in records:
        annotate_record(record, scenario_dir=scenario_dir, spec=spec, trajectory_stage=trajectory_stage)
        trajectory = record["trajectory_annotation"]
        if trajectory["risk_detected"]:
            risky += 1
        verdict = trajectory["validation"]["status"]
        if verdict == "PASS":
            passed += 1
        elif verdict == "FAIL":
            failed += 1
        if trajectory["annotation_status"] == "AMBIGUOUS":
            ambiguous += 1

    logger.info(
        f"Annotated {len(records)} trajectories "
        f"({risky} risky, {len(records) - risky} benign; validation: {passed} pass, {failed} fail; "
        f"{ambiguous} awaiting review)"
    )
    return records
