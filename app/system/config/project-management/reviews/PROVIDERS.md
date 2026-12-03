# Providers review report

Module: the governed LLM provider executors — Claude Code CLI (`executors/claude_cli.py`) and Codex CLI
(`executors/codex_cli.py`). Index and status legend: [README](README.md).

## 2026-12-02 — fitness for Claude Code 2.1.334 and Codex 0.172.0 / 0.173.0

Milestone `MS-REVIEW-20261202`. State: reviewed, with live probes.

### Live probes

Each probe was a trivial arithmetic question with a JSON output schema, run with SAGE's exact governed
flags from an empty scratch directory with SAGE's minimized environment, asking the model to list the
tools and any extra context it could see. Tool lists are the model's own report; the token counts
(printed by Codex) corroborate them.

| Probe | Result |
|---|---|
| Claude Code 2.1.334, `claude-haiku-5-5`, SAGE `governed_args` | Every flag accepted. `structured_output` returned; `modelUsage` named only the routed model; `num_turns` was 2 under `--max-turns 1` (the StructuredOutput call) and the run still succeeded. Only tool: StructuredOutput. Claude Code still added a system reminder carrying the account e-mail and an environment block (working directory, platform, date). |
| Codex 0.172.0, SAGE flags before this review | The model was offered about 25 tools, including `exec_command` (shell), `web__run` (web), `spawn_agent` and other sub-agent tools, `image_gen`, `request_plugin_install`, MCP and connector tools, plus a skills catalog. 17,958 tokens. |
| Codex 0.172.0, plus `--config web_search="disabled"` only | `web__run` gone; shell, image and view tools still offered. 15,280 tokens. |
| Codex 0.172.0, plus `web_search="disabled"` and `--disable` for the 11 features in PRV-1 | Shell, web, image, plugin-install and goal tools gone. 10,981 tokens. Still offered: `functions.exec`, `collaboration.*` (sub-agents), `apply_patch`, MCP-resource readers, bundled system skills (imagegen, openai-docs, skill-creator, skill-installer). Adding `--disable code_mode_host` and `--disable skill_search` changed nothing. |
| Codex 0.173.0, through the modified `CodexCLIExecutor` (`status()` then `execute_prevalidated`) | Ready; all 11 switches listed and passed; correct answer; same reduced tool list as the previous row. |
| `codex --disable not_a_real_feature features list` | Exit 1, "Unknown feature flag". |

### Findings

| ID | Status | Finding |
|---|---|---|
| PRV-1 | DONE (`IMP-20261202-001`) | **Codex governed calls were not sealed.** `--sandbox read-only` stops writes, not tools: the model could browse the web (hosted search runs on OpenAI's side, outside the sandbox), run read-only shell commands anywhere on disk, spawn sub-agents and call connectors, so SAGE's local-evidence boundary was instruction-only, and each call carried about 18K tokens of tool definitions. Fixed: `status()` runs `codex features list`; every governed call passes `--config web_search="disabled"` and `--disable` for each of `shell_tool`, `unified_exec`, `apps`, `plugins`, `image_generation`, `multi_agent`, `goals`, `hooks`, `view_image`, `browser_use`, `computer_use` that the CLI lists; a CLI that cannot list features, or lists none of them, is not ready; `execute_prevalidated` refuses a snapshot without the switches. |
| PRV-2 | ACCEPTED (`TODO-20261203-010`) | **Codex tools no flag removes.** `functions.exec`, sub-agent tools, `apply_patch`, MCP-resource readers and the bundled system skills remain, with about 11K tokens of harness overhead per call; the read-only sandbox is the only guard for them. Investigate whether Codex offers a supported way to replace its base instructions and tool set for a non-agent call (the analogue of Claude's `--system-prompt` and `--tools ""`). |
| PRV-3 | ACCEPTED (`TODO-20261203-010`) | **Codex updates itself in the background.** The CLI went from 0.172.0 to 0.173.0 during this review. SAGE sets `DISABLE_AUTOUPDATER=1` for Claude Code so the binary cannot change between the readiness check and a call, and does nothing equivalent for Codex. If an update removed a feature name after readiness, that call would fail visibly ("Unknown feature flag") rather than run unsealed. |
| PRV-4 | ACCEPTED (`TODO-20261203-010`) | **User-level `~/.codex/AGENTS.md` may reach governed calls.** `--ignore-user-config` skips only `config.toml`. Whether a non-empty global `AGENTS.md` is injected into a governed call is untested (the reviewer's file is empty, and the probes reported no AGENTS.md content). |
| PRV-5 | ACCEPTED (`TODO-20261203-012`) | **Codex token usage is not recorded.** Claude responses record input, output and cache tokens; Codex runs without `--json`, so its usage (printed to stderr) is lost. |
| PRV-6 | ACCEPTED (`TODO-20261203-009`) | **The Claude model catalog is out of date.** `data/claude-catalog.json` (reviewed 2026-10-22) lists `claude-fable-5-1`; the current Fable model is `claude-fable-5-2`. A model absent from the catalog is not routable. |
| PRV-7 | NO ACTION | **Claude Code adds host context to every governed call** (account e-mail, working directory, platform, date). Only `--bare` removes it, and `--bare` requires API-key authentication, which SAGE forbids. "Sealed" for Claude means no tools, settings, MCP servers or session state, not zero host context; documentation should say so. |
| PRV-8 | ACCEPTED (`TODO-20261203-011`) | **Claude `--max-turns 1` leaves no headroom.** A successful structured-output run already reports 2 turns. Whether Claude Code retries an invalid StructuredOutput call within the turn budget is unverified; if it does, a higher limit would turn some failures into successes, and with `--tools ""` the only possible extra turns are structured-output retries. |
| PRV-9 | ACCEPTED (`TODO-20261203-011`) | **Add `--disable-slash-commands` to Claude's governed flags** as defense in depth: it disables skills and commands outright, and user-level skills exist on maintainer machines. Low risk; needs one live check. |
