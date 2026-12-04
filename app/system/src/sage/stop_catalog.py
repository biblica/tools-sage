"""One catalog of every condition that can stop a SAGE Run, keyed by error code.

The data lives in ``data/run-stop-catalog.json`` (built from the 2026-12-03 Run stop inventory and the
PO answers in ``project-management/reviews/RUN-STOPS-20261203.md``; edit the JSON directly from now on).
Each code has a class:

- ``a`` source problem: reported with its coordinates, never stops the Run or asks the Operator;
  ``retry`` marks model-output defects, which are retried before they are reported;
- ``b`` external problem (provider, sign-in, connection, limits): reported, the Run stops, resumable;
- ``c`` anything else: the Operator chooses Proceed with "[issue]" or Terminate Run; ``proceed``
  names the Proceed family (P1-P7, P7 meaning only Terminate is safe);
- ``n`` setup only: fires before a Run starts.

A code missing from the catalog is treated as class ``c`` with no safe Proceed (``P7``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

CATALOG_PATH = Path(__file__).resolve().parent / "data" / "run-stop-catalog.json"
CLASSES = ("a", "b", "c", "n")
FAMILIES = ("P1", "P2", "P3", "P4", "P5", "P6", "P7")
WHO_FIXES = ("OPERATOR", "DEVELOPER")


@dataclass(frozen=True)
class StopEntry:
    """What SAGE knows about one stop code: its class, who fixes it, and what Proceed would do."""

    code: str
    stop_class: str
    retry: bool
    proceed: str | None
    who_fixes: str
    cause: str
    proceed_label: str | None
    proceed_text: str | None
    known: bool

    @property
    def is_source(self) -> bool:
        """Return whether the condition is a problem in the Scripture or project text (or model output)."""
        return self.stop_class == "a"

    @property
    def is_external(self) -> bool:
        """Return whether the condition is a provider, sign-in, connection or limit problem."""
        return self.stop_class == "b"

    @property
    def safe_proceed(self) -> bool:
        """Return whether a Proceed choice exists (class c, family other than P7)."""
        return self.stop_class == "c" and self.proceed not in {None, "P7"}

    def next_action(self) -> str:
        """Return the Operator-facing next step for this class and family."""
        if self.stop_class == "a":
            return "Correct the text at the reported references in the project; the Run reports them and continues."
        if self.stop_class == "b":
            return (
                "Check the model provider in SAGE Setup / system configuration (sign-in, connection, "
                "usage limits), then continue the Run; finished work is kept."
            )
        if self.stop_class == "n":
            return "Correct the setup or Job configuration named in the message, then start the Run."
        # Class (c). The Run driver asks Proceed / Terminate Run at the stop; this names the repair for
        # the record and for a Run continued later. ``proceed_text`` holds the family's Proceed wording.
        if self.who_fixes == "DEVELOPER":
            return (
                "This is a SAGE fault, not a problem in the project text. Export diagnostics "
                "(Recovery and diagnostics) for the SAGE developers; the Run keeps its finished work."
            )
        if self.proceed == "P1":
            return (
                "Inputs changed after this work was prepared. Restore them and continue, or use "
                "Recovery and diagnostics > Restart active Run to start again from the current inputs; "
                "for RTC, STC, BIC and NCA, finished work whose input is unchanged is reused."
            )
        return "Correct the cause named in the message, then continue the Run; finished work is kept."


def _validate(document: Mapping[str, Any]) -> None:
    """Reject a catalog whose classes, families or who-fixes values are outside the controlled lists."""
    families = document.get("families")
    codes = document.get("codes")
    if not isinstance(families, Mapping) or set(families) != set(FAMILIES):
        raise ValueError("Run stop catalog must define exactly the Proceed families P1-P7")
    if not isinstance(codes, Mapping) or not codes:
        raise ValueError("Run stop catalog has no codes")
    for code, entry in {**codes, "<default>": document.get("default")}.items():
        if not isinstance(entry, Mapping):
            raise ValueError(f"Run stop catalog entry is not an object: {code}")
        stop_class = entry.get("class")
        if stop_class not in CLASSES:
            raise ValueError(f"Run stop catalog class is invalid for {code}: {stop_class}")
        proceed = entry.get("proceed")
        if (stop_class == "c") != (proceed in FAMILIES) or (stop_class != "c" and proceed is not None):
            raise ValueError(f"Run stop catalog Proceed family is invalid for {code}: {proceed}")
        if entry.get("who_fixes") not in WHO_FIXES:
            raise ValueError(f"Run stop catalog who_fixes is invalid for {code}")
        if bool(entry.get("retry")) and stop_class != "a":
            raise ValueError(f"Only source/output codes may be retried: {code}")
        if not str(entry.get("cause") or "").strip():
            raise ValueError(f"Run stop catalog cause is missing for {code}")


@lru_cache(maxsize=1)
def load_catalog(path: str = str(CATALOG_PATH)) -> Mapping[str, Any]:
    """Load and validate the packaged Run stop catalog once per process."""
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    _validate(document)
    return document


def catalog_codes() -> frozenset[str]:
    """Return every code the catalog lists."""
    return frozenset(load_catalog()["codes"])


def stop_entry(code: str | None) -> StopEntry:
    """Return the catalog entry for one error code, or the class-(c), no-safe-Proceed default."""
    document = load_catalog()
    value = str(code or "").strip().upper()
    raw = document["codes"].get(value)
    if raw is None and value.startswith("SAW_"):
        # Legacy SAW codes are rewritten to RTC_/STC_ when recorded (workflow_identity).
        rest = value[len("SAW_"):]
        raw = document["codes"].get(f"RTC_{rest}") or document["codes"].get(f"STC_{rest}")
    known = raw is not None
    entry = raw if known else document["default"]
    family = entry.get("proceed")
    family_row = document["families"].get(family) if family else None
    return StopEntry(
        code=value,
        stop_class=str(entry["class"]),
        retry=bool(entry.get("retry")),
        proceed=family,
        who_fixes=str(entry["who_fixes"]),
        cause=str(entry["cause"]),
        proceed_label=str(family_row["label"]) if family_row else None,
        proceed_text=str(family_row["operator_text"]) if family_row else None,
        known=known,
    )
