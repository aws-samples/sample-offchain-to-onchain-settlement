import importlib
import json
import os
import sys
import unittest
from unittest import mock

from crypto import recover_address
from solana_csi import b58decode, b58encode, decode_pubkey

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
FIXTURE_DIR = os.path.join(ROOT, "non-evm-deployments", "solana", "tests", "fixtures")
sys.path.insert(0, FIXTURE_DIR)

import generate_fixture  # noqa: E402

SOLANA_CHAIN_ID = "16423721717087811551"
PROGRAM_ID = generate_fixture.PROGRAM_ID


def _load_app(solana: bool):
    os.environ.update(
        {
            "INSTRUCTIONS_TABLE": "instructions",
            "IDEMPOTENCY_TABLE": "idempotency",
            "AUDIT_TABLE": "audit",
            "RAW_BUCKET": "raw-bucket",
            "KMS_KEY_ID": "kms-key-id",
            "ALLOWED_CHAIN_ID": "11155111",
            "AWS_DEFAULT_REGION": "us-east-1",
            "SOLANA_CHAIN_ID": SOLANA_CHAIN_ID if solana else "",
            "SOLANA_PROGRAM_ID": PROGRAM_ID if solana else "",
        }
    )
    return importlib.reload(importlib.import_module("app"))


def _event(body):
    return {"httpMethod": "POST", "path": "/messages", "body": json.dumps(body)}


def _solana_body(**overrides):
    body = {
        "rawMessage": "hello",
        "asset": "4LTksEDzHp7X2keAjU8kumFHtydEDkX2td43xx9w8B3G",
        "amount": "1",
        "fromParty": "11111111111111111111111111111111",
        "toParty": "H1DYHLLaC7XVSgyew9PjLcfa59myrZCfjiHeXGG4145g",
        "valueTime": 1700000000,
        "intent": "MINT_ONLY",
        "chainId": int(SOLANA_CHAIN_ID),
    }
    body.update(overrides)
    return body


class TestBase58(unittest.TestCase):
    def test_roundtrip(self):
        for raw in (b"\x00" * 32, b"\x00\x01" + b"\xff" * 30, bytes(range(32))):
            self.assertEqual(b58decode(b58encode(raw)), raw)

    def test_system_program_is_zero_pubkey(self):
        self.assertEqual(decode_pubkey("11111111111111111111111111111111", "x"), b"\x00" * 32)

    def test_rejects_bad_pubkey(self):
        with self.assertRaises(ValueError):
            decode_pubkey("0OIl", "asset")
        with self.assertRaises(ValueError):
            decode_pubkey("abc", "asset")


class TestGoldenVector(unittest.TestCase):
    def test_committed_fixture_is_current(self):
        with open(os.path.join(FIXTURE_DIR, "signed_csi.json")) as fh:
            committed = json.load(fh)
        self.assertEqual(committed, generate_fixture.build_fixture())

    def test_signature_recovers_signer(self):
        fx = generate_fixture.build_fixture()
        digest = bytes.fromhex(fx["digest"][2:])
        sig = bytes.fromhex(fx["signature"][2:])
        r, s, v = int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:64], "big"), sig[64]
        self.assertEqual(recover_address(digest, r, s, v - 27), fx["signerAddress"])


class TestSolanaApiValidation(unittest.TestCase):
    def test_rejects_evm_address_on_solana(self):
        app = _load_app(solana=True)
        resp = app.handler(_event(_solana_body(asset="0x" + "22" * 20)), None)
        self.assertEqual(resp["statusCode"], 400)
        self.assertIn("asset must be a base58 Solana public key", resp["body"])

    def test_rejects_amount_over_u64(self):
        app = _load_app(solana=True)
        resp = app.handler(_event(_solana_body(amount=str(1 << 64))), None)
        self.assertEqual(resp["statusCode"], 400)
        self.assertIn("amount exceeds u64", resp["body"])

    def test_solana_chain_rejected_when_not_configured(self):
        app = _load_app(solana=False)
        resp = app.handler(_event(_solana_body()), None)
        self.assertEqual(resp["statusCode"], 400)

    def test_solana_signs_solana_digest(self):
        app = _load_app(solana=True)
        captured = {}

        def fake_sign(digest):
            captured["digest"] = digest
            return {"signature": "0x" + "00" * 65, "signer": "0x" + "11" * 20}

        with mock.patch.object(app, "_fetch_existing_by_idempotency", return_value=None), \
                mock.patch.object(app._signer, "sign_digest", side_effect=fake_sign), \
                mock.patch.object(app, "_s3"), mock.patch.object(app, "_ddb_client"):
            resp = app.handler(_event(_solana_body(createdAt=1700000000, expiry=1700003600)), None)
        self.assertEqual(resp["statusCode"], 201, resp["body"])
        body = json.loads(resp["body"])
        self.assertEqual(body["typedData"]["primaryType"], "SolanaSettlementInstruction")
        self.assertEqual(body["instruction"]["toParty"], "H1DYHLLaC7XVSgyew9PjLcfa59myrZCfjiHeXGG4145g")
        self.assertEqual(len(captured["digest"]), 32)

    def test_pending_filters_by_chain(self):
        app = _load_app(solana=True)
        with mock.patch.object(app._instructions_table, "query", return_value={"Items": []}) as q:
            resp = app.handler(
                {"httpMethod": "GET", "path": "/instructions/pending",
                 "queryStringParameters": {"chainId": SOLANA_CHAIN_ID}},
                None,
            )
        self.assertEqual(resp["statusCode"], 200)
        self.assertIn("FilterExpression", q.call_args.kwargs)

    def test_pending_without_filter_unchanged(self):
        app = _load_app(solana=True)
        with mock.patch.object(app._instructions_table, "query", return_value={"Items": []}) as q:
            app.handler({"httpMethod": "GET", "path": "/instructions/pending"}, None)
        self.assertNotIn("FilterExpression", q.call_args.kwargs)

    def test_pending_rejects_bad_chain_filter(self):
        app = _load_app(solana=True)
        resp = app.handler(
            {"httpMethod": "GET", "path": "/instructions/pending", "queryStringParameters": {"chainId": "x"}},
            None,
        )
        self.assertEqual(resp["statusCode"], 400)


if __name__ == "__main__":
    unittest.main()
