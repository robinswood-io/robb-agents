# PRD — Piste 4A Sovereign Data Client OSS Migration

## Contexte (chain-context & Bloc 0)
Rapatriement en lecture seule des scripts critiques audio/email depuis `interne-vps:/srv/rbw-agents-oss/scripts/` vers `/srv/workspace/robinswood-agents/ops/rbw-agents-oss/scripts/` (branche `robinswood/main`), création de la bibliothèque Python souveraine `rbw_sovereign_data_client.py` (+ `rbw_sovereign_crypto.py`, `sovereign_audio_ingest.py`) et migration des lecteurs Gmail/audio vers PG19 + Orion `:4103` + SeaweedFS S3 + Outbox Streamhouse.

## Matrice Règle 52
| Exigence | Cible DEV | Preuve |
| --- | --- | --- |
| Client Python souverain strict (0 `Any`, 0 suppression) | `scripts/lib/rbw_sovereign_data_client.py` + `rbw_sovereign_crypto.py` | `py_compile` + `unittest` |
| Rapatriement lecture seule 13 scripts audio/email | `ops/rbw-agents-oss/scripts/` | scan secrets OK |
| Audio -> S3 + PG19 + Outbox DuckLake `plaud_transcripts` | `sovereign_audio_ingest.py`, `drive_audio_transcription_autopilot*.py` | `unittest` |
| Lectures Gmail désactivées par défaut (`RBW_ALLOW_LEGACY_GMAIL_READ=0`) | `inbound_mail_gmail.py`, `inbound_mail_autonomy_engine.py`, `inbound_mail_investigator.py`, `triage_emails_real.py`, `supplier_evidence_watcher.py`, `robinswood_pme_hdf_reply_unsubscribe_loop.py`, `robinswood_flow_reply_router.py`, `orion_next_missions_runner.py` | `unittest` |
| Écritures Gmail isolées | `scripts/lib/approved_gmail_send.py` | `unittest` |
| Tests unitaires stricts | `tests/test_sovereign_data_client.py` | `python3 -m unittest` |

## Critères d’acceptation
- Zéro modification sur `interne-vps`.
- Zéro fichier Piste 4B touché.
- Zéro secret hardcodé.
- Zéro `Any` / `# type: ignore` / `# noqa` dans les nouveaux modules et tests.
- `python3 -m py_compile` et `python3 -m unittest` PASS.

## Hors périmètre
- Fichiers Piste 4B (`outbound_sender_guard.py`, `robinswood_evergreen_*`, `scotland_*`, `evergreen_*`, `apps/orchestrator-temporal/*`, `telemetry.py`, `bmad/data-architecture-policy.json`).
- `git commit` (réservé au coordinateur après convergence 4A+4B).
