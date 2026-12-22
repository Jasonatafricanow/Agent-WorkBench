# Agent WorkBench Contributor & Agent Instructions

Authority order: current source code -> executable tests & `pyproject.toml` -> [ARCHITECTURE.md](ARCHITECTURE.md) & `docs/ADR-*.md` -> historical notes.

## Single Source of Truth & Concurrency Invariants

- **SQL schema SSOT**: `src/workdesk/_resources/db/` (`schema.sql` + `migrations/`) is the sole schema source. Never recreate a duplicate root `db/` directory or ship divergent SQL files.
- **Single write path & DB invariants**: Agent/user task mutations go through `SqliteTaskService.apply` (idempotency key + `expected_version`); direct internal writers must bump `version`. Enforce concurrency rules in SQL constraints/savepoints (`ADR-0004`), never via SQLite's process lock.
- **Zero model/network calls in transactions**: Webhooks, timers, and sub-agent write-backs only enqueue `wake_events`; expired leases become `unknown`, never silent retries.

## Zero-Carve-Out Privacy Hygiene

- **Absolute hygiene law**: `tests/test_deploy_packaging_hygiene.py` scans `src/`, `deploy/`, `host/`, `docs/`, `dev/`, `scripts/`, and `Dockerfile*` with zero exemptions. Never commit private IPs, NAS paths, personal identifiers, preview demos, or weaken hygiene assertions.

## Information Density & Anti-Entropy Ratchets

- **Untrusted boundaries**: HTTP API & dashboards (`http_api.py`, `dashboard.py`, `owner_ui.py`), MCP bridges (`host/coding-progress/agent_mcp.py`, `bridge.py`), SQLite reads (`storage.py`), and inbox/outbox/external bridges (`outboxes.py`, `outbox_dispatcher.py`, `runtime_bridge.py`, `memory_bridge.py`, `statebar_bridge.py`). Derive actors from server-side membership; never trust roles/IDs in tool arguments; parse once at the boundary and keep core domain zero-swallow.
- **Static ratchet**: `scripts/check_ruff_baseline.py` enforces monotonic ceilings for `E, F, I, UP, B, BLE001, C901` (`src/`, `tests/`, `scripts/`, `host/coding-progress/`) plus `SLF001` (`src/`). Existing debt may only shrink; `F821` is forbidden.
- **No internal private mocks**: Prefer real SQLite databases and boundary fakes over patching private `_methods` on core stores/services.
- **Net-LOC discipline**: Bugfixes and refactors must review `Net LOC` (prefer shrinking or neutral diff); new features must minimize abstraction layers and keep core domain zero-swallow.
