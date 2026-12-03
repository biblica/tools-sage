from pathlib import Path

import yaml

from sage_sqs.evaluation.packs import load_pack_catalog

GRAMMAR = {
    "meaning_preservation", "negation_scope", "participant_reference",
    "morphology_syntax_agreement", "clause_relationship_ambiguity", "zero_finding",
}
REWRITE = {
    "proposition_participant_preservation", "authorized_fix_only", "protected_content",
    "register_constraints", "no_introduced_claims_omissions", "no_change",
}


def root():
    return Path(__file__).resolve().parents[1]


def test_all_twenty_profiles_have_both_exact_packs():
    profiles = {p.stem for p in (root() / "seed" / "languages").glob("*.yml")}
    catalog = load_pack_catalog(root() / "config" / "evaluation-packs")
    assert len(profiles) == 20
    assert len(catalog) == 40
    for profile_id in profiles:
        assert (profile_id, "GRAMMAR_ANALYSIS") in catalog
        assert (profile_id, "SEMANTIC_REWRITE") in catalog


def test_each_pack_has_complete_diagnostic_coverage_and_repeatability():
    catalog = load_pack_catalog(root() / "config" / "evaluation-packs")
    for (_, capability), pack in catalog.items():
        expected = GRAMMAR if capability == "GRAMMAR_ANALYSIS" else REWRITE
        assert {case.diagnostic_class for case in pack.cases} == expected
        assert len(pack.cases) == 6
        assert any(case.critical for case in pack.cases)
        assert len(pack.confirmation_cases()) >= 2
        assert pack.repeat_confirmation_cases >= 2
        assert pack.review_state == "READY"


def test_punjabi_scripts_are_separate_exact_pack_identities():
    catalog = load_pack_catalog(root() / "config" / "evaluation-packs")
    assert catalog[("pa-Guru-IN", "GRAMMAR_ANALYSIS")].profile_id == "pa-Guru-IN"
    assert catalog[("pa-Arab-PK", "GRAMMAR_ANALYSIS")].profile_id == "pa-Arab-PK"
    assert catalog[("pa-Guru-IN", "GRAMMAR_ANALYSIS")].pack_id != catalog[("pa-Arab-PK", "GRAMMAR_ANALYSIS")].pack_id


def test_seed_catalog_declares_pack_state_ready():
    for path in (root() / "seed" / "languages").glob("*.yml"):
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert payload["profile_build"]["evaluation_pack_state"] == "READY"


def test_committed_packs_match_their_seeds():
    """The packs are generated: an edited seed or pack must be regenerated, never hand-edited."""
    from sage_sqs.evaluation.pack_builder import main

    assert main(["--root", str(root()), "--check"]) == 0


def test_no_prompt_gives_away_its_answer():
    """Review finding SQS-2: a model must read the text, not the prompt, to answer.

    Within a pack every prompt is the same template; only the sentence(s) under review differ. So the
    diagnostic class and the expected answer cannot be read off the instructions.
    """
    catalog = load_pack_catalog(root() / "config" / "evaluation-packs")
    text_lines = ("TARGET TEXT", "ORIGINAL:", "CANDIDATE:", "AUTHORIZED CHANGE:")
    for pack in catalog.values():
        templates = {
            "\n".join(line for line in case.prompt.splitlines() if not line.startswith(text_lines))
            for case in pack.cases
        }
        assert len(templates) == 1, pack.pack_id
        if pack.capability == "SEMANTIC_REWRITE":
            assert not any(case.diagnostic_class in case.prompt for case in pack.cases), pack.pack_id


def test_every_case_carries_text_in_its_profile_language():
    """Each case shows the profile's own sentence; the expected answers differ within a pack."""
    from sage_sqs.evaluation.pack_builder import CONTENT_PROVENANCE, SEED_FIELDS

    catalog = load_pack_catalog(root() / "config" / "evaluation-packs")
    for (profile_id, _), pack in catalog.items():
        seed = yaml.safe_load((root() / "config" / "evaluation-seeds" / f"{profile_id}.yml").read_text(encoding="utf-8"))
        assert pack.revision == 2
        sentences = [seed[name] for name in SEED_FIELDS[:6]] + [seed["faithful"].replace("3", "7")]
        assert all(any(sentence in case.prompt for sentence in sentences) for case in pack.cases), pack.pack_id
        assert len({tuple(sorted(case.expected.items())) for case in pack.cases}) >= 3, pack.pack_id
    raw = yaml.safe_load(next((root() / "config" / "evaluation-packs").glob("*.yml")).read_text(encoding="utf-8"))
    assert raw["content_provenance"] == CONTENT_PROVENANCE
