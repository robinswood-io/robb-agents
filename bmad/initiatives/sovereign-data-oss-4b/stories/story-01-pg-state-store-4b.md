# story-01-pg-state-store-4b — Migration SQLite x6, JSON plats et policy PG19

- **Initiative** : `sovereign-data-oss-4b`
- **Persona** : `backend-chain`
- **Marqueur sous-agent obligatoire** : `[RBW-SHARD:sovereign-data-oss-4b:story-01-pg-state-store-4b]`
- **Périmètre d'écriture exclusif (`paths`)** : `ops/rbw-agents-oss/scripts/lib/rbw_pg_state_store.py`, `ops/rbw-agents-oss/scripts/lib/rbw_campaign_pg_adapter.py`, `ops/rbw-agents-oss/scripts/outbound_sender_guard.py`, `ops/rbw-agents-oss/scripts/robinswood_evergreen_audit.py`, `ops/rbw-agents-oss/scripts/robinswood_evergreen_france.py`, `ops/rbw-agents-oss/scripts/scotland_executive_conference_october.py`, `ops/rbw-agents-oss/scripts/scotland_conference_marketing.py`, `ops/rbw-agents-oss/scripts/evergreen_queue_continuity.py`, `ops/rbw-agents-oss/scripts/evergreen_sender_pilot.py`, `ops/rbw-agents-oss/apps/orchestrator-temporal/runtime_v2_bridge.py`, `ops/rbw-agents-oss/apps/orchestrator-temporal/event_bridge.py`, `ops/rbw-agents-oss/packages/rbw_agent_runtime/telemetry.py`, `ops/rbw-agents-oss/tests/test_pg_state_store_migration.py`, `bmad/data-architecture-policy.json`
- **Interfaces lues (`reads`)** : `ops/rbw-agents-oss/scripts/lib/rbw_sovereign_data_client.py`, `ops/rbw-agents-oss/scripts/lib/rbw_sovereign_crypto.py`
- **Ressources exclusives** : (aucune)

## Critères d’acceptation
- [ ] Implémentation conforme au contrat R50/R52 et tests ciblés verts

## Clôture obligatoire
Exécuter `rtk bun scripts/bmad/rbw.mts shard handoff . --slug sovereign-data-oss-4b --story story-01-pg-state-store-4b --status ready --summary "<= 250 tokens"` puis retourner uniquement ce résumé au Coordinateur.
