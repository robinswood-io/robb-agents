# Architecture Spine — Piste 4A Sovereign Data Client OSS Migration

## Contrats & types partagés
- `RbwSovereignDataClient`: config env-only (`ORION_ENTERPRISE_API_URL`, `ORION_ENTERPRISE_API_TOKEN`/`ORION_MCP_TOKEN`, `RBW_CORE_DATABASE_URL`/`ORION_DATABASE_URL`, `S3_ENDPOINT`/`RBW_STREAMHOUSE_S3_ENDPOINT`, `RBW_S3_FILES_BUCKET`, `RBW_S3_WORM_BUCKET`).
- `search_artifacts`: `POST /v1/enterprise/search` puis fallback MCP JSON-RPC `orion_enterprise_search` sur `:4103/mcp`.
- `list_email_artifacts`: PG19 `search.enterprise_artifacts` (`acl_visibility <> 'personal_vault'`) sinon API `:4103`.
- `upsert_artifact_and_outbox`: respect strict de `search_enterprise_artifacts_vault_no_plaintext` + `orion.orion_streamhouse_outbox` assaini.
- `should_persist_binary_s3`: politique OCR-first (`rbw-worm-evidence` si probatoire, `rbw-files-raw` si client et texte < 40 car, sinon `None`).
- `put_s3_object`: SigV4 stdlib vers SeaweedFS.

## Cartographie Données (Règle 56)
- OLTP / recherche unifiée : PostgreSQL 19 `search.enterprise_artifacts`, `search.blob_objects`.
- Événements / analytique : `orion.orion_streamhouse_outbox` -> DuckLake `plaud_transcripts`.
- Objets / preuves : SeaweedFS `rbw-files-raw` et `rbw-worm-evidence` via SigV4.
- Zéro SQLite introduit.

## Audit coexistence legacy (Règle 52)
- `RBW_ALLOW_LEGACY_GMAIL_READ=0` par défaut : zéro lecture Gmail externe directe.
- `RBW_LEGACY_MANIFEST_MIRROR=0` par défaut : `manifest.json` devient uniquement un miroir optionnel.
- Écritures Gmail approuvées isolées dans `lib/approved_gmail_send.py`.

## Découpage disjoint des stories
- `S1-sovereign-oss-4a` (`backend`) : bibliothèque souveraine + migration audio/email + tests unitaires Piste 4A.
