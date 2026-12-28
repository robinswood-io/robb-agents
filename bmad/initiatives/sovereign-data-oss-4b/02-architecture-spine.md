# Architecture Spine — Piste 4B

## Cartographie Données & Frontière d'Ingestion (Règle 56)
- **OLTP souverain (`dev_postgres` / `robinswood_core`, schéma `orion`)** :
  - `orion.outbound_sender_guard_effects (operation PK, campaign, created_at, state, raw, thread, gmail_id, checks_json)`
  - `orion.outbound_sender_metadata (id PK, payload_json)`
  - `orion.campaign_state_touches (id PK, campaign, recipient_sha256, state, payload_json, updated_at)`
  - `orion.oss_runtime_reports (capability_id PK, status, ok, generated_at, report_json)`
  - `orion.oss_event_bridge_dedupe (event_key PK, trigger_type, legacy_id, status, workflow_id, ts_unix)`
- **Streamhouse Outbox** : `orion.orion_streamhouse_outbox` alimenté via `sanitize_outbox_payload` (zéro PII / zéro corps / zéro secret).
- **Frontière de lecture externe** : `RbwSovereignDataClient` par défaut ; `RBW_ALLOW_LEGACY_GMAIL_READ=0` (opt-in explicite `=1`).
- **Import SQLite legacy** : strictement lecture seule (`?mode=ro` via `importlib.import_module("sqlite3")`) derrière `RBW_LEGACY_SQLITE_READ_IMPORT=1`.
- **Miroirs JSON plats** : désactivés par défaut ; opt-in explicite `RBW_LEGACY_JSON_MIRROR=1`.
- **Compatibilité tests offline** : `InMemoryPgStateStore` réservé aux tests unitaires ou mode explicite `RBW_STATE_STORE_MODE=memory`.
