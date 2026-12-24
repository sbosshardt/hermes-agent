# Local Patch Inventory

- Baseline: upstream tag `v1.0.8`, `a6a705983d77be85fa50121eb5f7768f4f6c321d`
- Candidate branch: `execreations-v108` (not published; `execreations` stays `ba5fbc4eee79901f49bc4c4cdec1125b6204dfb8`)
- Candidate checkout: `/home/hermes/.hermes/runtime/v108-candidate-20261223/src`
- Last refreshed: 2026-12-23 20:05 PST

## Measured rehearsal (Task 6, 2026-12-23 19:53–19:56 PST)

- Live `~/.hermes/state.db` copied with Python's `sqlite3` backup API: 64.1 s, 5,456,953,344 bytes.
- Candidate open of the copy: 1.13 s. Schema stayed 35; 73 `sessions` columns identical to live; 2,036 sessions, 212,557 messages.
- Old runtime (`0318d7e8`) opened the same copy: 0.63 s; old runtime wrote a rehearsal session in 0.01 s and the candidate read it back.
- Live file was never opened by the candidate. The rehearsal copy was removed after measuring.

## Active carries above v1.0.8

### `f63f08b5d1b` — fix: refuse an unsupported managed-worker wire before provider recovery
- Files: `agent/codex_runtime.py`, `agent/conversation_loop.py`, `agent/managed_route.py`, `tests/agent/test_managed_route_exclusion.py`
- Why: a managed worker on a wire outside the four supported modes must fail before retry, fallback or app-server dispatch. `require_worker_mode` is called only when the resolved mode is a string; `None` stays unresolved.
- v1.0.8 overlap: none; v1.0.8 resolves the wire after adoption.
- Retirement: when v1.0.8's adoption path refuses unsupported wires before provider recovery.
- Validation: `tests/agent/test_managed_route_exclusion.py` (7 passed).

### `2f25e68cf80` — fix: settle a known worker refusal before adoption
- Files: `agent/managed_worker.py`, `gateway/session_managed_worker.py`, `gateway/session_preadopt_refusal.py`, `gateway/session_results.py`, `gateway/session_settlement_recovery.py`, `hermes_cli/kanban_owner_recovery.py`, `persistence/authority/admissions.py`, `persistence/sqlite/authority/_admission_store.py`, `persistence/sqlite/authority/admissions.py`, reference writes, `tests/gateway/test_owner_preadopt_settlement.py`
- Why: a known refusal (`credential_quota`, `credential_relogin`, `managed_route_unsupported`) while the reservation is `registered` settles `failed`, retires the reservation and stores `kanban_preadopt_v1` in one owner write. Stale lease refuses and leaves `started`; an adopted (`running`) reservation cannot use this path. Uses v1.0.8's stored adoption digest (`admission_fingerprint`), not a raw secret.
- v1.0.8 overlap: none.
- Retirement: when v1.0.8 has a pre-adoption refusal settlement.
- Validation: `tests/gateway/test_owner_preadopt_settlement.py` (8 passed) with `tests/agent/test_managed_route_exclusion.py`.

### `5e7c6317c12` — fix: read a pre-adoption refusal from the kanban submitter
- Files: `gateway/session_kanban.py`, `hermes_cli/kanban_worker_client.py`, `tests/gateway/test_owner_preadopt_settlement.py`
- Why: `worker_result` returns the pre-adoption exit code when there is no `worker_result` event; an unreadable board raises `PreadoptReceiptUnreadable` rather than exit 1. Submitter waits up to 5 s and returns no trailer if still unreadable.
- v1.0.8 overlap: none.
- Retirement: when the submitter reads the pre-adoption receipt itself.
- Validation: settlement file plus kanban result tests (40 passed).

### `d6b22c8073a` — fix(plugins): forward execution_timeout from register_tool
- Files: `hermes_cli/plugins_context.py`, `tests/hermes_cli/test_plugin_tool_execution_timeout.py`
- Why: `researcher-handoff` 1.2.0 passes `execution_timeout`; v1.0.8 rejects the keyword and the plugin fails to load. Do not drop the plugin keyword (420 s cutoff restored); the plugin declares 1300 s / 15 s.
- v1.0.8 overlap: none. Upstream #141862 and #142056 are open; #142056 targets the old layout and was not cherry-picked.
- Retirement: when upstream forwards `execution_timeout` from `register_tool`.
- Validation: `tests/hermes_cli/test_plugin_tool_execution_timeout.py`.

### `603e7acd6c0` — feat(display): label researcher_research as Researching
- Files: `agent/display.py`, `locales/en.yaml`, `tests/agent/test_researcher_research_label.py`
- Why: Telegram progress shows `Researching` plus the query instead of the raw tool name; other languages fall back to the English catalog. The microscope icon is unchanged.
- v1.0.8 overlap: none.
- Retirement: when upstream has the display label.
- Validation: `tests/agent/test_researcher_research_label.py`.

### `852563c170b` — fix: fall back a conversational title to the typed first clause
- Files: `agent/title_generator.py`, `tests/agent/test_title_topic_fallback.py`
- Why: conversational/emoji titles fall back to the typed first clause.
- v1.0.8 overlap: none.
- Retirement: when title generation has the fallback.
- Validation: `tests/agent/test_title_topic_fallback.py`.

### `dad0aac075e` — fix: clear a latched stale streak at each fresh user turn
- Files: `agent/conversation_loop.py`, `tests/agent/test_stream_stale_breaker_reset.py`
- Why: a latched stale streak clears at the start of each fresh user turn; retries inside that turn still count.
- v1.0.8 overlap: none.
- Retirement: when the stale breaker resets per fresh turn.
- Validation: `tests/agent/test_stream_stale_breaker_reset.py`.

### `29a9a1d3a3d` — fix: treat recalled memory as background and drop malformed context
- Files: `agent/memory_context.py`, `agent/turn_context.py`, `tests/agent/test_memory_optional_context_boundary.py`
- Why: recalled memory is informational background; a non-string prefetch or plugin context is dropped instead of stringified.
- v1.0.8 overlap: none.
- Retirement: when upstream composes context this way.
- Validation: `tests/agent/test_memory_optional_context_boundary.py`.

### `299b453827c` — fix(session): forward worker display_metadata on api-content writes
- Files: `agent/runtime_session_lifecycle.py`, `persistence/sqlite/workers/_lifecycle.py`, `persistence/sqlite/workers/executions.py`, `persistence/workers/sessions.py`, `tests/persistence_sqlite/workers/test_runtime_worker_metadata.py`
- Why: worker api-content writers merge optional `display_metadata` and do not clear `api_content`.
- v1.0.8 overlap: none.
- Retirement: when worker writes accept `display_metadata`.
- Validation: `tests/persistence_sqlite/workers/test_runtime_worker_metadata.py`.

### `455495ed903` — fix(email): retain aligned transient DKIM retry beside the sender gate
- Files: `plugins/platforms/email/adapter.py`, `plugins/platforms/email/auth_retry.py`, `tests/plugins/platforms/email/test_auth_retry.py`
- Why: an aligned DKIM temperror is fetched with `BODY.PEEK` and fenced by mailbox UIDVALIDITY. The v1.0.8 sender gate was not re-applied.
- v1.0.8 overlap: the sender gate is already in v1.0.8.
- Retirement: when upstream carries this retry beside the sender gate.
- Validation: `tests/plugins/platforms/email/test_auth_retry.py` (2 passed).
- Pins: `dkimpy==1.1.8` and `dnspython==2.8.0` are in the `messaging` extra as of `b7d5b5ec08e`.

### `b7d5b5ec08e` — build: pin the DKIM re-verifier in the messaging extra
- Files: `pyproject.toml`, `uv.lock`
- Why: v1.0.8's `messaging` extra dropped `dkimpy==1.1.8` and `dnspython==2.8.0`, so the ported transient-DKIM retry had no verifier and treated every aligned temperror as unverifiable. Pins restored exactly as on the live v1.0.0 line (`[messaging]` only, not `[all]`).
- v1.0.8 overlap: v1.0.8 has no DKIM verifier dependency; the retry code arrived in `455495ed903`.
- Retirement: when upstream includes the verifier pins in its messaging extra.
- Validation: `uv lock --check` passes with the pinned `uv` 0.13.5 (337 packages; 26-line lock diff, only the two package blocks and the project deps). Both packages are installed in the candidate venv and `_verify_temporary_dkim` runs (junk signature reports `DKIM re-verification failed`).

### `b4c2bd054fd` — feat(vault): keep opt-in unattended Bitwarden behind native origin checks
- Files: `agent/vault_backends/base.py`, `agent/vault_backends/bitwarden.py`, `agent/vault_backends/unattended.py`, `hermes_cli/config_defaults.py`, `tools/browser_vault_tool.py`, `tests/agent/test_local_vault_unattended_carry.py`
- Why: unattended Bitwarden is off unless the profile sets a private password file, expected account and appdata directory; a path outside the profile is refused; saving a second Hermes login copy is refused while that mode is on.
- v1.0.8 overlap: none.
- Retirement: when upstream gates unattended vault reads the same way.
- Validation: `tests/agent/test_local_vault_unattended_carry.py`.

### `591b29ee31c` — fix(vault): bind an unattended Bitwarden fill to one item read
- Files: `agent/vault_backends/bitwarden.py`, `tests/agent/test_local_vault_unattended_carry.py`
- Why: an unattended fill reads one item and uses that same record for the password and the TOTP; a later CLI read is not used.
- v1.0.8 overlap: none.
- Retirement: same as `b4c2bd054fd`.
- Validation: `tests/agent/test_local_vault_unattended_carry.py`.

### `dc33a242927` — test(vault): let the locked double decline unattended unlock
- Files: `tests/tui_gateway/test_vault_prompt_unanswered.py`
- Why: the locked test double had no `try_unattended_unlock`, so the carried path reported `unlock_failed` before the prompt. Product path unchanged.
- v1.0.8 overlap: n/a (test-only).
- Retirement: same as `b4c2bd054fd`.
- Validation: `tests/tui_gateway/test_vault_prompt_unanswered.py` (6 passed).

### `c88fc69b413` — fix(memory): keep independent lanes and fail-closed session fences
- Files: `agent/memory_manager.py`, `tests/agent/test_local_memory_lane_fences.py`
- Why: memory writes and prefetch use separate lanes; a failed session rebind blocks new turn memory. The v1.0.8 history session-id write is kept.
- v1.0.8 overlap: none.
- Retirement: when upstream splits the lanes and fails closed.
- Validation: `tests/agent/test_local_memory_lane_fences.py`.

### `112b622ab80` — fix(memory): prove assembled chat recall without leaking the origin marker
- Files: `agent/auto_recall_observation.py`, `agent/conversation_loop.py`, `agent/transports/chat_completions.py`, `agent/turn_api_request.py`, `agent/turn_context.py`, `tests/agent/test_local_chat_recall_*`, `tests/agent/test_local_recall_prefetch_observation.py`
- Why: selected chat recall is proven on the current user row; the origin marker is gone before cache warming, hooks, dumps and the provider payload.
- v1.0.8 overlap: none.
- Retirement: when upstream proves recall without a leaked marker.
- Validation: the four local recall observer test files.

### `21d7907c72a` — fix(session): persist auto-recall counters on the worker store
- Files: `agent/runtime_session_lifecycle.py`, `persistence/conversation/sessions.py`, `persistence/sqlite/_schema_ddl.py`, `persistence/sqlite/admin/_schema_history.py`, `persistence/sqlite/workers/_lifecycle.py`, `tests/persistence_sqlite/workers/test_local_auto_recall_metrics.py`
- Why: six `auto_recall_*` columns (schema-history event 35, after `project_id`); worker metric writes update an existing session only and do not create one.
- v1.0.8 overlap: none.
- Retirement: when upstream persists worker auto-recall counters.
- Validation: worker metric and schema-history tests (4 passed).

### `e5d7b58a108` — fix(session): project auto-recall counters through the session record
- Files: `persistence/conversation/sessions.py`, `persistence/sqlite/conversation/sessions.py`, `tests/contracts/_records.py`, `tests/contracts/conversation/test_session_row_projection_contract.py`, worker metric test
- Why: the six counters project through `SessionRecord`.
- v1.0.8 overlap: none.
- Retirement: same as `21d7907c72a`.
- Validation: projection contract plus worker test.

### `80a6d8418b9` — fix(session): bound direct auto-recall telemetry writes
- Files: `agent/turn_context.py`, `persistence/sqlite/_backend.py`, `persistence/sqlite/_holder.py`, `persistence/sqlite/conversation/_store/recall_telemetry.py`, `persistence/sqlite/conversation/sessions.py`, `tests/persistence_sqlite/core/test_local_recall_telemetry.py`, worker metric test
- Why: a direct counter write is one bounded transaction on the open holder and does not reopen the profile or run transcript repair.
- v1.0.8 overlap: none.
- Retirement: same as `21d7907c72a`.
- Validation: `tests/persistence_sqlite/core/test_local_recall_telemetry.py`.

### `9da40658fec` — fix(session): keep bounded telemetry on its authoritative store
- Files: `agent/turn_context.py`, `persistence/sqlite/_backend.py`, `persistence/sqlite/_holder.py`, `persistence/sqlite/_state/dbfile.py`, `persistence/sqlite/_state/health.py`, `persistence/sqlite/conversation/sessions.py`, local telemetry and worker metric tests
- Why: a worker receipt stays authoritative beside a writable handle; optional writes pin the open holder and probe health nonblocking before SQL.
- v1.0.8 overlap: none.
- Retirement: same as `21d7907c72a`.
- Validation: local telemetry and worker metric tests.

### `499752df812` — fix(session): round-trip auto-recall statistics through archival exports
- Files: `persistence/housekeeping/maintenance.py`, `persistence/sqlite/housekeeping/_portability.py`, `session_rules/imports.py`, reference sessions/maintenance, `tests/contracts/housekeeping/test_maintenance_contract.py`, `test_session_export_helpers.py`
- Why: export/import round-trip the counters; import fills legacy defaults and refuses a bad atom before either backend writes.
- v1.0.8 overlap: none.
- Retirement: same as `21d7907c72a`.
- Validation: 102 passed in the housekeeping contract files.

### `17b19aee98a` — fix(codex): keep recovered history out of developer instructions
- Files: `agent/codex_runtime.py`, `agent/codex_runtime_history_seed.py`, `agent/conversation_loop.py`, `agent/session_persistence.py`, `agent/transports/codex_app_server_session.py`, `agent/turn_context.py`, message repository/store writers, worker lifecycle, and the `tests/agent/test_codex_local_*` suite plus `test_codex_runtime_history_seed.py`, `test_codex_runtime_prompt_handoff.py`, `tests/e2e/core/providers/test_native_codex_app_server.py`
- Why: recovered history is lower-trust user input on a fresh thread only, after a verifiable `turn/start` id. The sidecar is stored only when the acknowledged input matches the exact submitted text; a managed worker still cannot use the app-server transport.
- v1.0.8 overlap: none (v1.0.8 rode history in `developerInstructions`).
- Retirement: when upstream delivers recovered history as lower-trust input behind the ACK.
- Validation: the local Codex suite plus a consolidated 398-test focused run (32 files) over the ported areas (test run 2026-12-23 20:04–20:10 PST, 398 passed, `nice -n 10`). The managed-worker native test targets the owner store because v1.0.8 refuses the app-server transport in a worker.

### `41a5a10c19e` — fix(sqlite): recognize v0.23 fork layouts during page salvage
- Files: `persistence/sqlite/admin/_lost_and_found.py`, `_recovery.py`, `_schema_history.py`, `tests/persistence_sqlite/admin/test_fork_page_salvage.py`, `test_session_id_recognition_recovery.py`
- Why: a plausible v0.23 fork column order is recognized during salvage; ambiguous non-NULL fields are not guessed.
- v1.0.8 overlap: none.
- Retirement: when salvage learns the fork layout upstream.
- Validation: 52 passed across the salvage, recognition and schema-history tests.

### `15108d1def2` — test(sqlite): port local writer lock audits to v1 owners
- Files: `tests/persistence_sqlite/core/_local_writer_lock_audit.py`, `test_local_state_writer_lexical_audit.py`, `test_local_writer_lock_mutations.py`, `test_local_writer_lock_owner_runtime.py`
- Why: the local audit runs on this tree's owners (`StoreHolder`, `SQLiteCoordinationRepository`). The two upstream v1.0.8 sites that hold `self._lock` directly — `_read_ctx_gen` read fallback and `_try_wal_checkpoint` PASSIVE checkpoint — are allow-listed with exact counts; the plain-lock mutation test targets `_write_generation`.
- v1.0.8 overlap: n/a (local test-only invariant).
- Retirement: when upstream has an equivalent ownership audit.
- Validation: 72 passed.

### `fb6c63fed7e` — fix(worker): fence a retained journal to the reviewed write vocabulary
- Files: `agent/runtime_session_store.py`, `tests/agent/test_worker_journal_fence.py`
- Why: a pending receipt's verb, shape and sidecar keys are checked on load, adopt and append before reconciliation or replay. `tool.dispatch` and `receipt.annotations` are reviewed additions for this tree; a retained `codex_thread_id` sidecar is refused because no managed worker may run the app-server turn.
- v1.0.8 overlap: none.
- Retirement: when upstream validates the journal before replay.
- Validation: `tests/agent/test_worker_journal_fence.py` (4 passed); included in the consolidated 398-pass run.

### `bb05b1b205f` — fix(gateway): refuse a retained worker outbox before the spawn
- Files: `gateway/session_managed_worker.py`, `tests/gateway/test_managed_outbox_admission.py`
- Why: a fresh admission mints a new claim, so an existing outbox directory is not its work. Refuse without spawning. `FRESH_ADMISSION` is not carried as a store sentinel: this flow adopts before the store exists, behind the same owner fence.
- v1.0.8 overlap: none.
- Retirement: when upstream refuses a retained outbox pre-spawn.
- Validation: `tests/gateway/test_managed_outbox_admission.py` (2 passed); included in the consolidated 398-pass run with `test_owner_preadopt_settlement.py`, `test_session_authority_preadopt_stop.py`, `test_managed_unstarted_cancel.py`, `test_managed_spawn_cancellation.py` (15 passed separately).

## Not replayed

- `a09008bd7e7` (v1.0.0 inventory doc), `5e05608414c`, `ba5fbc4eee7` — published-line commits; not replayed.
- Email sender gate — already in v1.0.8.
- PR #142056 — not cherry-picked (targets the old plugin layout).
- `prepare_worker_route` / `PreparedWorkerRoute` — retired; v1.0.8 replaces it with `AIAgent._apply_client_headers_for_base_url` (headers rebind per endpoint; user headers do not inherit across an endpoint swap).
- Already present in v1.0.8 (retired): unsupported-wire refusal call sites in `conversation_loop.py` / `codex_runtime.py`; `_provider_model_requires_responses_api` on the agent (`route_mode.py` is not a second implementation); `unsafe_outbox` in `runtime_session_store.py`; `nous_api_mode` and `declared_custom_key_for_base_url` (freeze's `config=` argument not re-applied); `worker_claim_is_live` (do not add `claim_rows_live`); `kanban_db.py` reclaim `owner_reclaim_blocked`.
- Do not port `require_worker_mode(None)` from `auxiliary_client.py` or `runtime_provider_custom.py`.
- `FRESH_ADMISSION` (store sentinel) — retired; see `bb05b1b205f`.

## Refresh commands

```bash
git -C /home/hermes/.hermes/runtime/v108-candidate-20261223/src log --oneline a6a705983d77be85fa50121eb5f7768f4f6c321d..HEAD
git -C /home/hermes/.hermes/runtime/v108-candidate-20261223/src diff --name-only a6a705983d77be85fa50121eb5f7768f4f6c321d...HEAD
```
