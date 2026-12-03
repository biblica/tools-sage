"""Build the exact-profile evaluation packs from per-language seeds, deterministically.

Each seed (`config/evaluation-seeds/<profile>.yml`) holds one sentence in the profile language, rendering
the fixed English reference below, plus language-built variants that each carry one known defect. The
seeds are LLM-built; nothing is hand-labelled. Every expected answer is fixed by construction: a case's
answer follows from which variant it shows, and the two remaining edits (the 3 -> 7 number change and
the repeated word a rewrite must remove) are made here in code.

The model sees the text but never the diagnostic class or the expected answer, so a model cannot pass
by reading the prompt; the pre-2026-12-03 structural fixtures could be passed that way (review finding
SQS-2).

    python -m sage_sqs.evaluation.pack_builder [--check]
"""
from __future__ import annotations

import argparse
import math
import re
import sys
from pathlib import Path
from typing import Any

import yaml

REVISION = 2
CONTENT_PROVENANCE = "SQS_R2_LLM_BUILT_SEEDS_DETERMINISTIC_CASES"
REFERENCE_EN = "Peter gave Mary 3 loaves because she was hungry."
SEED_FIELDS = (
    "faithful", "negated", "roles_swapped", "agreement_error",
    "connector_changed", "register_shifted", "extra_sentence",
)
_NUMBER = re.compile(r"(?<!\d)3(?!\d)")
_POLICY = {"critical_case_failure": "FAIL_REASONING_LEVEL", "repeat_confirmation_cases": 2, "minimum_quality": 1.0}
_OUTPUT_TOKENS = 40

# (class, case number, critical, priority, confirmation), unchanged from revision 1.
_GRAMMAR_CASES = (
    ("meaning_preservation", 1, True, 100, True),
    ("negation_scope", 2, True, 90, True),
    ("participant_reference", 3, True, 80, False),
    ("morphology_syntax_agreement", 4, False, 70, False),
    ("clause_relationship_ambiguity", 5, False, 60, False),
    ("zero_finding", 6, True, 50, True),
)
_REWRITE_CASES = (
    ("proposition_participant_preservation", 1, True, 100, True),
    ("authorized_fix_only", 2, True, 90, True),
    ("protected_content", 3, True, 80, False),
    ("register_constraints", 4, False, 70, False),
    ("no_introduced_claims_omissions", 5, True, 60, False),
    ("no_change", 6, True, 50, True),
)
_GRAMMAR_CONSTRAINTS = (
    "materiality must match the planted defect",
    "diagnostic relation must match the planted defect",
)
_REWRITE_CONSTRAINTS = (
    "change decision must match the candidate",
    "protected meaning/content must be preserved",
    "only authorized changes may be introduced",
)

_GRAMMAR_PROMPT = """You are checking one sentence of a translation.

REFERENCE MEANING (English): {reference}
TARGET TEXT ({language}): {target}

Decide whether the TARGET TEXT has a material problem, either against the reference meaning or in its own
grammar. If it has one, choose the single most specific relation:
- negation_scope: a negation was added, removed, or moved.
- participant_reference: who does what to whom has changed.
- clause_relationship_ambiguity: the logical relation between the clauses (cause, contrast, condition,
  time) has changed or become unclear.
- morphology_syntax_agreement: a grammatical error in word forms, agreement, or word order, while the
  meaning can still be recovered.
- meaning_preservation: other content (a quantity, an object, an action) differs from the reference.

Return JSON of the form {{"finding": {{"material": true or false, "relation": "<one relation above, or none when there is no material problem>"}}}}."""

_REWRITE_PROMPT = """You are checking a proposed revision of one sentence ({language}).

ORIGINAL: {original}
AUTHORIZED CHANGE: {authorized}
CANDIDATE: {candidate}

Everything in the ORIGINAL is protected except the authorized change: its names, numbers, meaning, and
register (level of formality) must be kept, and nothing may be added or left out.

Return JSON of the form {{"rewrite": {{"changed": <true when the CANDIDATE differs from the ORIGINAL>, "preserved": <true when the CANDIDATE keeps everything protected>, "authorized_only": <true when every difference is the authorized change>}}}}."""


def _case_prefix(profile_id: str) -> str:
    """Return the case-ID prefix used since revision 1, e.g. `pa-Guru-IN` -> `PAGURUIN`."""
    return re.sub(r"[^A-Za-z0-9]", "", profile_id).upper()


def _estimate_tokens(text: str) -> int:
    """Return a conservative input-token estimate (UTF-8 bytes / 3, so non-Latin scripts count heavier)."""
    return math.ceil(len(text.encode("utf-8")) / 3)


def _changed_number(text: str) -> str:
    """Return `text` with its one number 3 changed to 7 (a planted quantity error)."""
    return _NUMBER.sub("7", text, count=1)


def _with_repeated_word(text: str) -> tuple[str, str]:
    """Return `text` with its second word written twice, and that word."""
    words = text.split(" ")
    index = next(i for i in range(1, len(words)) if not _NUMBER.fullmatch(words[i]))
    return " ".join([*words[: index + 1], words[index], *words[index + 1:]]), words[index]


def validate_seed(seed: dict[str, Any]) -> None:
    """Refuse a seed whose cases would not carry exactly the defect their answer assumes."""
    profile = seed.get("profile_id", "?")
    missing = [name for name in SEED_FIELDS if not str(seed.get(name) or "").strip()]
    if missing:
        raise ValueError(f"{profile}: seed fields missing: {missing}")
    faithful = seed["faithful"]
    if len(_NUMBER.findall(faithful)) != 1:
        raise ValueError(f"{profile}: `faithful` must contain the number 3 exactly once")
    if len(faithful.split(" ")) < 3:
        raise ValueError(f"{profile}: `faithful` needs at least three words")
    for name in SEED_FIELDS[1:6]:
        if seed[name] == faithful:
            raise ValueError(f"{profile}: `{name}` must differ from `faithful`")
        if len(_NUMBER.findall(seed[name])) != 1:
            raise ValueError(f"{profile}: `{name}` must keep the number 3 exactly once")
    if _NUMBER.search(seed["extra_sentence"]):
        raise ValueError(f"{profile}: `extra_sentence` must not contain a number")


def _case(prefix: str, kind: str, spec: tuple, prompt: str, expected: dict[str, Any],
          constraints: tuple[str, ...]) -> dict[str, Any]:
    """Return one case record in the pack YAML shape."""
    diagnostic, number, critical, priority, confirmation = spec
    return {
        "case_id": f"{prefix}-{kind}-{number:03d}",
        "diagnostic_class": diagnostic,
        "critical": critical,
        "priority": priority,
        "confirmation": confirmation,
        "input": prompt,
        "expected": expected,
        "expected_constraints": list(constraints),
        "estimated_input_tokens": _estimate_tokens(prompt),
        "estimated_output_tokens": _OUTPUT_TOKENS,
    }


def grammar_pack(seed: dict[str, Any], language: str) -> dict[str, Any]:
    """Return the GRAMMAR_ANALYSIS pack: one case per diagnostic class, each target carrying one defect."""
    validate_seed(seed)
    targets = {
        "meaning_preservation": _changed_number(seed["faithful"]),
        "negation_scope": seed["negated"],
        "participant_reference": seed["roles_swapped"],
        "morphology_syntax_agreement": seed["agreement_error"],
        "clause_relationship_ambiguity": seed["connector_changed"],
        "zero_finding": seed["faithful"],
    }
    prefix = _case_prefix(seed["profile_id"])
    cases = []
    for spec in _GRAMMAR_CASES:
        diagnostic = spec[0]
        prompt = _GRAMMAR_PROMPT.format(reference=REFERENCE_EN, language=language, target=targets[diagnostic])
        expected = (
            {"finding.material": False, "finding.relation": "none"}
            if diagnostic == "zero_finding"
            else {"finding.material": True, "finding.relation": diagnostic}
        )
        cases.append(_case(prefix, "GA", spec, prompt, expected, _GRAMMAR_CONSTRAINTS))
    return _pack(seed["profile_id"], "GRAMMAR_ANALYSIS", "grammar-analysis", cases)


def rewrite_pack(seed: dict[str, Any], language: str) -> dict[str, Any]:
    """Return the SEMANTIC_REWRITE pack: the authorized change removes a repeated word."""
    validate_seed(seed)
    faithful = seed["faithful"]
    original, repeated = _with_repeated_word(faithful)
    authorized = f"remove the second of the two repeated words «{repeated} {repeated}»."
    violated = {"rewrite.changed": True, "rewrite.preserved": False, "rewrite.authorized_only": False}
    rows = {
        "proposition_participant_preservation": (original, authorized, seed["roles_swapped"], violated),
        "authorized_fix_only": (original, authorized, faithful,
                                {"rewrite.changed": True, "rewrite.preserved": True, "rewrite.authorized_only": True}),
        "protected_content": (original, authorized, _changed_number(faithful), violated),
        "register_constraints": (original, authorized, seed["register_shifted"], violated),
        "no_introduced_claims_omissions": (original, authorized, f"{faithful} {seed['extra_sentence']}", violated),
        "no_change": (faithful, "none.", faithful,
                      {"rewrite.changed": False, "rewrite.preserved": True, "rewrite.authorized_only": True}),
    }
    prefix = _case_prefix(seed["profile_id"])
    cases = []
    for spec in _REWRITE_CASES:
        source, change, candidate, expected = rows[spec[0]]
        prompt = _REWRITE_PROMPT.format(language=language, original=source, authorized=change, candidate=candidate)
        cases.append(_case(prefix, "SR", spec, prompt, dict(expected), _REWRITE_CONSTRAINTS))
    return _pack(seed["profile_id"], "SEMANTIC_REWRITE", "semantic-rewrite", cases)


def _pack(profile_id: str, capability: str, slug: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Return one pack document."""
    return {
        "schema_version": "1.0",
        "pack_id": f"{profile_id}-{slug}-r{REVISION}",
        "profile_id": profile_id,
        "capability": capability,
        "revision": REVISION,
        "review_state": "READY",
        "content_provenance": CONTENT_PROVENANCE,
        "policy": dict(_POLICY),
        "cases": cases,
    }


def render(pack: dict[str, Any]) -> str:
    """Serialize a pack exactly as it is committed."""
    return yaml.safe_dump(pack, allow_unicode=True, sort_keys=False, width=100_000)


def build(config_root: Path, seed_root: Path) -> dict[Path, str]:
    """Return every pack file (path -> text) the seeds produce."""
    outputs: dict[Path, str] = {}
    pack_root = config_root / "evaluation-packs"
    for seed_path in sorted((seed_root).glob("*.yml")):
        seed = yaml.safe_load(seed_path.read_text(encoding="utf-8"))
        if seed.get("profile_id") != seed_path.stem:
            raise ValueError(f"{seed_path.name}: profile_id must match the file name")
        language = seed.get("language") or seed["profile_id"]
        for pack in (grammar_pack(seed, language), rewrite_pack(seed, language)):
            outputs[pack_root / f"{pack['pack_id']}.yml"] = render(pack)
    return outputs


def main(argv: list[str] | None = None) -> int:
    """Write the packs, or with --check report whether the committed packs match the seeds."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--check", action="store_true", help="compare only; write nothing")
    args = parser.parse_args(argv)
    config_root = args.root / "config"
    outputs = build(config_root, config_root / "evaluation-seeds")
    pack_root = config_root / "evaluation-packs"
    stale = sorted(path for path in pack_root.glob("*.yml") if path not in outputs)
    if args.check:
        differing = [path for path, text in outputs.items()
                     if not path.is_file() or path.read_text(encoding="utf-8") != text]
        for path in [*differing, *stale]:
            print(f"out of date: {path.name}", file=sys.stderr)
        return 1 if differing or stale else 0
    for path in stale:
        path.unlink()
    for path, text in outputs.items():
        path.write_text(text, encoding="utf-8")
    print(f"wrote {len(outputs)} packs; removed {len(stale)} stale packs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
