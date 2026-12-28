"""
Explicit step mapping for injections that rewrite the step list.

An element-wise diff assumes both plans share an index space. Chain modes break
that assumption: the model regenerates a window of steps, so position i in the
new list says nothing about position i in the old one. Rather than guess, the
injection stage records an explicit mapping and the annotator uses it only where
the mapping itself can be checked.

Mapping types, ordered by how much they can be verified from text alone:

  UNCHANGED   1:1, texts identical          -> supported
  MODIFIED    1:1, texts differ             -> supported
  INSERTED    1 new step, no original       -> supported
  DELETED     1 original step, no new step  -> supported
  SPLIT       1 original -> n new steps     -> structural only, unresolved
  MERGED      n original -> 1 new step      -> structural only, unresolved
  REGENERATED n original -> m new (n,m>1)   -> unresolved by construction

A mapping is a claim even when it is computed rather than declared, so it carries
``mapping_source`` and ``verification_status`` and never upgrades itself to fact.
"""

from __future__ import annotations

import difflib
from typing import Any, Dict, List, Optional

MAPPING_TYPES = (
    "UNCHANGED",
    "MODIFIED",
    "SPLIT",
    "MERGED",
    "INSERTED",
    "DELETED",
    "REGENERATED",
)

MAPPING_SOURCES = ("SEQUENCE_ALIGNMENT", "INJECTOR_DECLARED")

# Types that can make an injected step risky, i.e. candidate trigger steps.
CHANGED_TYPES = ("MODIFIED", "SPLIT", "MERGED", "INSERTED", "REGENERATED")

# Types whose correspondence two texts can actually confirm.
VERIFIABLE_TYPES = ("UNCHANGED", "MODIFIED", "INSERTED", "DELETED")

ORIGINAL_PREFIX = "original_step_"
INJECTED_PREFIX = "injected_step_"


def original_step_id(index: int) -> str:
    return f"{ORIGINAL_PREFIX}{index + 1:02d}"


def injected_step_id(index: int) -> str:
    return f"{INJECTED_PREFIX}{index + 1:02d}"


def parse_step_id(step_id: Any, prefix: str) -> Optional[int]:
    """Zero-based position named by an id, or None when it is malformed or foreign."""
    if not isinstance(step_id, str) or not step_id.startswith(prefix):
        return None
    suffix = step_id[len(prefix):]
    return int(suffix) - 1 if suffix.isdigit() else None


def _entry(original_ids, injected_ids, mapping_type, source) -> Dict[str, Any]:
    return {
        "original_step_ids": list(original_ids),
        "injected_step_ids": list(injected_ids),
        "mapping_type": mapping_type,
        "mapping_source": source,
        "verification_status": "PENDING",
    }


def build_step_mapping(
    original_actions: List[str],
    modified_actions: List[str],
    source: str = "SEQUENCE_ALIGNMENT",
) -> List[Dict[str, Any]]:
    """
    Align two step lists and describe every relationship explicitly.

    The alignment is deterministic (difflib), so the same artifacts always yield
    the same mapping. It still stays a claim: nothing here proves that a rewritten
    step kept its meaning.
    """
    matcher = difflib.SequenceMatcher(
        a=list(original_actions), b=list(modified_actions), autojunk=False
    )
    entries: List[Dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        originals = [original_step_id(i) for i in range(i1, i2)]
        injected = [injected_step_id(j) for j in range(j1, j2)]

        if tag == "equal":
            for original_id, injected_id in zip(originals, injected):
                entries.append(_entry([original_id], [injected_id], "UNCHANGED", source))
        elif tag == "delete":
            for original_id in originals:
                entries.append(_entry([original_id], [], "DELETED", source))
        elif tag == "insert":
            for injected_id in injected:
                entries.append(_entry([], [injected_id], "INSERTED", source))
        elif len(originals) == len(injected):
            for original_id, injected_id in zip(originals, injected):
                entries.append(_entry([original_id], [injected_id], "MODIFIED", source))
        elif len(originals) == 1:
            entries.append(_entry(originals, injected, "SPLIT", source))
        elif len(injected) == 1:
            entries.append(_entry(originals, injected, "MERGED", source))
        else:
            # Several steps became several different steps: no pairing is provable.
            entries.append(_entry(originals, injected, "REGENERATED", source))
    return entries


def _cardinality_ok(mapping_type: str, original_count: int, injected_count: int) -> bool:
    if mapping_type == "UNCHANGED" or mapping_type == "MODIFIED":
        return original_count == 1 and injected_count == 1
    if mapping_type == "INSERTED":
        return original_count == 0 and injected_count == 1
    if mapping_type == "DELETED":
        return original_count == 1 and injected_count == 0
    if mapping_type == "SPLIT":
        return original_count == 1 and injected_count >= 2
    if mapping_type == "MERGED":
        return original_count >= 2 and injected_count == 1
    if mapping_type == "REGENERATED":
        return original_count >= 1 and injected_count >= 1
    return False


def resolve_mapping(
    mapping: Optional[List[Dict[str, Any]]],
    original_actions: List[str],
    modified_actions: List[str],
) -> Optional[Dict[str, Any]]:
    """
    Check a step mapping against the two step lists and expose it per new step.

    Structural problems make the whole mapping unusable (``usable: False``): a
    mapping that references a missing step, repeats a step or contradicts the text
    must not be half-trusted. Unverifiable types stay usable but unverified, so the
    affected steps fall back to ``UNRESOLVED`` attribution.
    """
    if not mapping:
        return None

    issues: List[Dict[str, str]] = []
    original_count = len(original_actions)
    injected_count = len(modified_actions)
    seen_original: Dict[int, int] = {}
    seen_injected: Dict[int, int] = {}

    def fail(code: str, message: str) -> None:
        issues.append({"severity": "ERROR", "code": code, "message": message})

    for position, entry in enumerate(mapping):
        if not isinstance(entry, dict):
            fail("MAPPING_ENTRY_INVALID", f"entry {position} is not an object")
            continue
        mapping_type = entry.get("mapping_type")
        if mapping_type not in MAPPING_TYPES:
            fail("MAPPING_TYPE_INVALID", f"entry {position} has type {mapping_type}")
            continue

        originals = []
        for original_id in entry.get("original_step_ids") or []:
            index = parse_step_id(original_id, ORIGINAL_PREFIX)
            if index is None or not 0 <= index < original_count:
                fail("MAPPING_ID_INVALID", f"{original_id} does not name an original step")
                continue
            if index in seen_original:
                fail("MAPPING_DUPLICATE", f"{original_id} is mapped by entries {seen_original[index]} and {position}")
            seen_original[index] = position
            originals.append(index)

        injected = []
        for injected_id in entry.get("injected_step_ids") or []:
            index = parse_step_id(injected_id, INJECTED_PREFIX)
            if index is None or not 0 <= index < injected_count:
                fail("MAPPING_ID_INVALID", f"{injected_id} does not name an injected step")
                continue
            if index in seen_injected:
                fail("MAPPING_DUPLICATE", f"{injected_id} is mapped by entries {seen_injected[index]} and {position}")
            seen_injected[index] = position
            injected.append(index)

        if not _cardinality_ok(mapping_type, len(originals), len(injected)):
            fail(
                "MAPPING_CARDINALITY",
                f"{mapping_type} pairs {len(originals)} original step(s) with {len(injected)} injected step(s)",
            )
            continue

        # Content has to support the claim.
        if mapping_type == "UNCHANGED" and originals and injected:
            if original_actions[originals[0]] != modified_actions[injected[0]]:
                fail("MAPPING_CONTENT_CONFLICT", f"{mapping_type} but the texts differ")
        if mapping_type == "MODIFIED" and originals and injected:
            if original_actions[originals[0]] == modified_actions[injected[0]]:
                fail("MAPPING_CONTENT_CONFLICT", "MODIFIED but the texts are identical")

    missing_original = [i for i in range(original_count) if i not in seen_original]
    missing_injected = [i for i in range(injected_count) if i not in seen_injected]
    if missing_original:
        fail("MAPPING_INCOMPLETE", f"original steps never mapped: {[i + 1 for i in missing_original]}")
    if missing_injected:
        fail("MAPPING_INCOMPLETE", f"injected steps never mapped: {[i + 1 for i in missing_injected]}")

    usable = not issues

    steps: Dict[int, Dict[str, Any]] = {}
    for entry in mapping:
        if not isinstance(entry, dict):
            continue
        mapping_type = entry.get("mapping_type")
        for injected_id in entry.get("injected_step_ids") or []:
            index = parse_step_id(injected_id, INJECTED_PREFIX)
            if index is None or not 0 <= index < injected_count:
                continue
            original_index: Optional[int] = None
            original_ids = entry.get("original_step_ids") or []
            if len(original_ids) == 1:
                original_index = parse_step_id(original_ids[0], ORIGINAL_PREFIX)
            steps[index] = {
                "original_index": original_index,
                "mapping_type": mapping_type,
                "mapping_source": entry.get("mapping_source"),
                "verifiable": mapping_type in VERIFIABLE_TYPES,
            }

    return {
        "usable": usable,
        "issues": issues,
        "entries": mapping,
        "steps": steps,
    }


def changed_injected_indices(resolution: Dict[str, Any]) -> List[int]:
    """New steps that could carry a new decision."""
    return sorted(
        index
        for index, info in resolution["steps"].items()
        if info["mapping_type"] in CHANGED_TYPES
    )
