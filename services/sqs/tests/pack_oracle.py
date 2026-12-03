"""Test-only oracle: answers a pack case from its hidden expectation, as a capable model would.

The revision-2 packs no longer name the answer in the prompt (review finding SQS-2), so fake providers
look the case up by its exact provider prompt instead of reading the class name out of it.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from sage_sqs.evaluation.packs import load_pack_catalog

PACK_DIR = Path(__file__).resolve().parents[1] / "config" / "evaluation-packs"


@lru_cache(maxsize=1)
def _expectations() -> dict[str, dict[str, Any]]:
    """Map every committed case's provider prompt to its expected dotted-path answers."""
    return {
        case.provider_prompt(): dict(case.expected)
        for pack in load_pack_catalog(PACK_DIR).values()
        for case in pack.cases
    }


def answer(prompt: str, *, correct: bool) -> dict[str, Any]:
    """Return the nested JSON answer for `prompt`: the expected one, or a wrong one when not `correct`."""
    expected = _expectations()[prompt]
    payload: dict[str, Any] = {}
    for path, value in expected.items():
        if not correct:
            value = (not value) if isinstance(value, bool) else "other"
        node = payload
        *parents, leaf = path.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = value
    return payload
