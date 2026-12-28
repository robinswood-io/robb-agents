"""Tests property-based déterministes (porte crypto) pour Piste 4A."""

from __future__ import annotations

import random
import string
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

OSS_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = str(OSS_ROOT / "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from lib.rbw_sovereign_crypto import sanitize_outbox_payload, sign_s3_sigv4
from lib.rbw_sovereign_data_client import RbwSovereignDataClient, SovereignDataError


def _rand_token(rng: random.Random, min_len: int, max_len: int) -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(min_len, max_len)))


class TestSovereignDataProperty(unittest.TestCase):
    def test_sigv4_determinism_and_uniqueness_across_payloads(self) -> None:
        rng = random.Random(42_004)
        fixed_ts = datetime(2026, 12, 28, 9, 0, 0, tzinfo=UTC)
        url = urlsplit("http://127.0.0.1:8333/rbw-files-raw/audio/sample.m4a")
        for _ in range(40):
            body = _rand_token(rng, 1, 64).encode()
            ak = f"AK{_rand_token(rng, 6, 10).upper()}"
            sk = f"SK{_rand_token(rng, 12, 20)}"
            first = sign_s3_sigv4(
                method="PUT",
                url=url,
                headers={"Content-Type": "audio/mp4"},
                body=body,
                region="eu-west-3",
                access_key_id=ak,
                secret_access_key=sk,
                timestamp=fixed_ts,
            )
            second = sign_s3_sigv4(
                method="PUT",
                url=url,
                headers={"Content-Type": "audio/mp4"},
                body=body,
                region="eu-west-3",
                access_key_id=ak,
                secret_access_key=sk,
                timestamp=fixed_ts,
            )
            self.assertEqual(first["authorization"], second["authorization"])
            altered = sign_s3_sigv4(
                method="PUT",
                url=url,
                headers={"Content-Type": "audio/mp4"},
                body=body + b"!",
                region="eu-west-3",
                access_key_id=ak,
                secret_access_key=sk,
                timestamp=fixed_ts,
            )
            self.assertNotEqual(first["authorization"], altered["authorization"])

    def test_unsafe_s3_keys_always_rejected(self) -> None:
        rng = random.Random(42_005)
        client = RbwSovereignDataClient(
            s3_endpoint="http://127.0.0.1:8333",
            s3_access_key_id="AKTEST",
            s3_secret_access_key="SKTEST",
        )
        for _ in range(30):
            prefix = _rand_token(rng, 2, 8)
            for bad_key in (f"/{prefix}", f"{prefix}/../escape", f"../{prefix}"):
                with self.assertRaises(SovereignDataError):
                    client.put_s3_object("rbw-files-raw", bad_key, b"data")

    def test_vault_outbox_never_leaks_plaintext_email_or_title(self) -> None:
        rng = random.Random(42_006)
        for _ in range(40):
            secret_title = f"CONFIDENTIEL-{_rand_token(rng, 8, 16)}"
            secret_email = f"{_rand_token(rng, 5, 9)}@example.org"
            out = sanitize_outbox_payload(
                {
                    "title": secret_title,
                    "sender": secret_email,
                    "actorRef": secret_email,
                    "full_text": secret_title,
                    "token": secret_title,
                },
                is_vault=True,
            )
            self.assertEqual(out["title"], "[personal_vault]")
            self.assertEqual(out["sender"], "[personal_vault]")
            self.assertEqual(out["actorRef"], "[personal_vault]")
            self.assertNotIn("full_text", out)
            self.assertNotIn("token", out)
            self.assertTrue(out["isEncrypted"])

    def test_ocr_first_policy_monotonicity(self) -> None:
        rng = random.Random(42_007)
        client = RbwSovereignDataClient()
        for _ in range(50):
            threshold = rng.randint(10, 200)
            text_len = rng.randint(0, 250)
            is_client = rng.choice([True, False])
            worm = rng.choice([True, False])
            bucket = client.should_persist_binary_s3(
                is_client_related=is_client,
                extracted_text_len=text_len,
                is_probative_worm=worm,
                min_text_chars=threshold,
            )
            if worm:
                self.assertEqual(bucket, "rbw-worm-evidence")
            elif is_client and text_len < threshold:
                self.assertEqual(bucket, "rbw-files-raw")
            else:
                self.assertIsNone(bucket)


if __name__ == "__main__":
    unittest.main()
