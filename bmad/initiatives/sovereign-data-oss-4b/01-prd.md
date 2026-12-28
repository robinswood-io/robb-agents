# PRD — Piste 4B : Migration SQLite (×6), JSON plats & `data-architecture-policy.json`

## Objectif
Éliminer les usages applicatifs `sqlite3` et persistances JSON plates dans les scripts de campagnes et le runtime Temporal/télémétrie de `ops/rbw-agents-oss/`, au profit de PostgreSQL 19 (`orion.*`), de l'outbox Streamhouse (`orion.orion_streamhouse_outbox`) et de `RbwSovereignDataClient` (`RBW_ALLOW_LEGACY_GMAIL_READ=0` par défaut).

## Matrice 1-pour-1 (Règle 52)
1. `ops/rbw-agents-oss/scripts/lib/rbw_pg_state_store.py` : DDL idempotent pour les 5 tables `orion.*` + client PG19 (`psycopg` v3 / `psycopg2` fallback) + `InMemoryPgStateStore` réservé aux tests / `RBW_STATE_STORE_MODE=memory` + helper import lecture seule `RBW_LEGACY_SQLITE_READ_IMPORT=1`.
2. `ops/rbw-agents-oss/scripts/lib/rbw_campaign_pg_adapter.py` : adaptateur typé `CampaignStateStore` (`orion.campaign_state_touches`) et lecture Gmail souveraine via `RbwSovereignDataClient`.
3. `ops/rbw-agents-oss/scripts/outbound_sender_guard.py` : zéro `sqlite3`, journalisation PG19, lectures `sent_messages`/`reconcile` via `RbwSovereignDataClient` derrière `RBW_ALLOW_LEGACY_GMAIL_READ=0`, envoi sortant inchangé.
4. `ops/rbw-agents-oss/scripts/robinswood_evergreen_audit.py` : lecture messages via `RbwSovereignDataClient` derrière `RBW_ALLOW_LEGACY_GMAIL_READ=0`.
5. `robinswood_evergreen_france.py`, `scotland_executive_conference_october.py`, `scotland_conference_marketing.py`, `evergreen_queue_continuity.py`, `evergreen_sender_pilot.py` : zéro `sqlite3` applicatif, persistance PG19 (`orion.campaign_state_touches`), lectures Gmail routées vers `RbwSovereignDataClient` par défaut.
6. `runtime_v2_bridge.py`, `event_bridge.py`, `telemetry.py` : persistance `orion.oss_runtime_reports`, `orion.oss_event_bridge_dedupe` et outbox Streamhouse sans PII ; miroir JSON/JSONL uniquement si `RBW_LEGACY_JSON_MIRROR=1`.
7. DDL idempotent appliqué sur `dev_postgres` / `robinswood_core` (`orion.*`) avec droits `rbw_orion`.
8. `bmad/data-architecture-policy.json` mis à jour au schéma v1 compatible `130-893d9a0fb313` et v1.1.
9. `ops/rbw-agents-oss/tests/test_pg_state_store_migration.py` (zéro `Any`) + vérifications `py_compile`, `unittest`, `ruff check`, `data-check`.

## Hors périmètre
- Fichiers de la Piste 4A (non modifiés).
- `git commit` (réservé au coordinateur).
