# Adversarial Report — Piste 4A (`sovereign-data-oss-4a`)

## Portes critiques détectées
- `crypto` : signature AWS SigV4 stdlib pour SeaweedFS (`rbw_sovereign_crypto.py`).
- `multi_tenant` : isolation `tenant_id` et exclusion stricte `acl_visibility <> 'personal_vault'` en lecture et zéro plaintext dans `search.enterprise_artifacts` / `orion_streamhouse_outbox`.

## Vérifications exécutées
- `test_sign_s3_sigv4_and_put_s3_object` : déterminisme SigV4, rejet des clés S3 dangereuses (`../escape.bin`).
- `test_upsert_artifact_enforces_personal_vault_no_plaintext` : erreur si `owner_actor_email` absent sur `personal_vault`, masquage `title`/`snippet`/`full_text` et outbox.
- `test_sanitize_outbox_payload_strips_secrets_and_bodies` : retrait des champs sensibles et rédaction `Bearer ...`.
- `test_zero_direct_gmail_reads_by_default_across_migrated_scripts` : `requests.get` jamais appelé par défaut (`RBW_ALLOW_LEGACY_GMAIL_READ=0`).

## Verdict
PASS
