# Shared Skill references

These are process-control references, not an executable workflow or model route. RTC, STC, BIC, and the parked RTC helpers declare them in `system/config/skills.json` with exact hashes. The controller checks those hashes when it seals a task; the files are not sent to the model. The rules a model must apply reach it only through the task's Process brief (`act_render.py`).

Local content evidence, linguistic competence, index provenance, stream separation, and read-only analysis execution apply across these Skills. Each owning Skill still defines its own authority: RTC compares WIP with REFERENCE and conditionally adjudicates source questions; STC compares WIP directly with testament-correct original-language Scripture. Shared rules never give STC a Reference dependency or broaden RTC source access.

BIC retains its existing protected Skill contracts. NCA retains its specialized number extraction and correspondence contracts. Only BIC's `PROTECTED-REWRITE-DETAIL-RULES.md` and NCA's two extraction contracts are sent to a model, verbatim.
