# Local Patch Inventory

- Baseline: upstream tag `v1.0.0`, peeled `2e0157dd930767521e3f9ed1a7f61a7b59a0576d`
- Published branch: `execreations`
- Previous published tip: `653737dc0f3f1fdf2b522828aa4c88294b073bdc` on `backup/pre-v100-execreations-20261223`
- Running gateway: separate worktree still checked out at `0318d7e8139ea62aa0e262291619204042ed8d61`. Its three repaired source files match the commits below, but that worktree is not those commits. Restart is required before the live process loads them.
- Last refreshed: 2026-12-23

## Active carries above v1.0.0

These are the local commits on the published line. Retire a carry only when the same behavior passes on pristine `v1.0.0`. A failure that also fails there is not a local regression.

- `c2fbe1630c1` feat(display): label researcher_research as Researching
- `3a6054e7d72` fix(plugins): forward execution_timeout from register_tool

- `63c787816e4` fix: carry memory wording, title fallback, and fresh-turn stale reset
- `36e880e4d8d` fix(session): forward worker display_metadata on api-content writes
- `f352e5d8463` fix(email): retain aligned transient DKIM retry beside the new sender gate
- `e7da581fc98` build(email): pin DKIM re-verification packages in the messaging extra
- `94a4ea6d907` feat(vault): keep opt-in unattended Bitwarden behind native origin checks
- `827a0977e81` Bind unattended Bitwarden fill to one item read
- `af6abd77abd` fix(memory): keep independent lanes and fail-closed session fences
- `5ab7879a301` fix(memory): prove assembled chat recall without leaking the origin marker
- `4b8b57377c9` fix(session): persist auto-recall counters on the worker store
- `fe6b4caf2d2` fix(codex): keep session history out of developer instructions
- `99583f44008` fix(session): project auto-recall counters through the v1 session record
- `c18beab3021` fix(codex): preserve ACK-bound replay through both v1 store paths
- `8d09e3678b2` fix(session): bound direct auto-recall telemetry writes
- `d726de41bf7` test(sqlite): port local writer lock audits to v1 owners
- `d185de2c983` fix(sqlite): recognize v0.23 fork layouts during page salvage
- `d07fbaeab87` test(sqlite): reject duplicate writer-lock import bindings
- `afba9d60208` fix(session): keep bounded telemetry on its authoritative store
- `5b6dbfe82ca` fix(session): round-trip auto-recall statistics through archival exports and imports
- `0318d7e8139` chore: freeze reviewed v1.0.0 package candidate
- `3053f71cea9` test(vault): let the locked double decline unattended unlock

## 2026-12-23 focused check

Compared the export helpers, maintenance contract, portability parity, unanswered vault prompts, and `test_concurrent_quarantine_no_clobber` on `0318d7e8139` and pristine `2e0157dd`.

- Export contract and the concurrent quarantine case passed on both trees. The old 67-versus-73 export gap is closed. The earlier candidate-only quarantine failure did not reproduce.
- Two vault prompt cases failed only on the patched tree. The locked test double had no `try_unattended_unlock`, so the carried path reported `unlock_failed` before the prompt. `3053f71cea9` makes that double return false. The file then passed, 6 tests. The fail-closed product path is unchanged.

## Researcher handoff, 2026-12-23

`researcher-handoff` 1.2.0 passes `execution_timeout` into `PluginContext.register_tool()`. v1.0.0 and v1.0.8 (`a6a705983d`) reject that keyword, so the plugin fails to load and both `researcher_research` and `researcher_status` stay missing.

- Required carry: `3a6054e7d72`. It forwards the existing registry field. Do not drop the plugin keyword; that restores the 420-second caller cutoff. The plugin declares 1300 seconds for research and 15 seconds for status.
- Display carry: `c2fbe1630c1`. Telegram progress becomes `Researching` plus the query, not the raw tool name. Other languages fall back to the English catalog.
- Upstream [#141862](https://github.com/NousResearch/hermes-agent/issues/141862) and [#142056](https://github.com/NousResearch/hermes-agent/pull/142056) are still open. The PR targets the old `hermes_cli/plugins.py` layout, so do not cherry-pick it onto v1.0.8. Port these two commits instead.
- The telescope icon is a plugin-only edit at `/home/hermes/.local/share/hermes-plugins/researcher-handoff/__init__.py`. That directory is not a Git repo and is not part of these commits. `researcher_status` keeps the microscope icon.
- Focused tests passed: 2 timeout tests and 1 label test. The live process has not been restarted.

## Not in this repo

The Hindsight plugin series is a separate ledger. This file does not republish the old v0.23.0 inventory. That tip remains on `backup/pre-v100-execreations-20261223`.
