# story-01-sovereign-oss-4a — Bibliothèque souveraine Python et migration scripts OSS audio/email

- **Initiative** : `sovereign-data-oss-4a`
- **Persona** : `backend-chain`
- **Marqueur sous-agent obligatoire** : `[RBW-SHARD:sovereign-data-oss-4a:story-01-sovereign-oss-4a]`
- **Périmètre d'écriture exclusif (`paths`)** : `ops/rbw-agents-oss/scripts/lib/rbw_sovereign_crypto.py`, `ops/rbw-agents-oss/scripts/lib/rbw_sovereign_data_client.py`, `ops/rbw-agents-oss/scripts/lib/sovereign_audio_ingest.py`, `ops/rbw-agents-oss/scripts/lib/approved_gmail_send.py`, `ops/rbw-agents-oss/scripts/lib/inbound_mail_gmail.py`, `ops/rbw-agents-oss/scripts/lib/inbound_mail_investigator.py`, `ops/rbw-agents-oss/scripts/drive_audio_transcription_autopilot.py`, `ops/rbw-agents-oss/scripts/drive_audio_transcription_autopilot.original.py`, `ops/rbw-agents-oss/scripts/inbound_mail_autonomy_engine.py`, `ops/rbw-agents-oss/scripts/triage_emails_real.py`, `ops/rbw-agents-oss/scripts/orion_next_missions_runner.py`, `ops/rbw-agents-oss/scripts/supplier_evidence_watcher.py`, `ops/rbw-agents-oss/scripts/robinswood_flow_reply_router.py`, `ops/rbw-agents-oss/scripts/robinswood_pme_hdf_reply_unsubscribe_loop.py`, `ops/rbw-agents-oss/scripts/inbound_email_sellsy_task_sync.mjs`, `ops/rbw-agents-oss/scripts/mail_autonomy_guard.py`, `ops/rbw-agents-oss/tests/test_sovereign_data_client.py`
- **Interfaces lues (`reads`)** : (aucune)
- **Ressources exclusives** : (aucune)

## Critères d’acceptation
- [ ] Implémentation conforme au contrat R50/R52 et tests ciblés verts

## Clôture obligatoire
Exécuter `rtk bun scripts/bmad/rbw.mts shard handoff . --slug sovereign-data-oss-4a --story story-01-sovereign-oss-4a --status ready --summary "<= 250 tokens"` puis retourner uniquement ce résumé au Coordinateur.
