import base64
import json
import os
import unittest
from unittest import mock

import solana_stager
from solana_csi import b58decode, b58encode
from solana_stager import (
    SolanaStager,
    build_stage_message,
    encode_stage_args,
    find_program_address,
)

FIXTURE = json.load(
    open(
        os.path.join(
            os.path.dirname(__file__), "..", "..", "non-evm-deployments", "solana", "tests", "fixtures", "signed_csi.json"
        )
    )
)
PROGRAM = b58decode(FIXTURE["programId"])

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
except ImportError:  # optional locally; not in aws/requirements.txt
    Ed25519PrivateKey = None


class StageEncodingTest(unittest.TestCase):
    def test_pda_vectors_match_go_and_ts(self):
        self.assertEqual(
            b58encode(find_program_address([b"config"], PROGRAM)[0]), "5Nr6ncTL5KPnBP9U7sK7CFCXvbsZ4A8rxQbWCCCBrepG"
        )
        iid = bytes.fromhex(FIXTURE["csi"]["instructionId"][2:])
        self.assertEqual(
            b58encode(find_program_address([b"executed", iid], PROGRAM)[0]),
            "ASVK32bikHeSJYC17o6oSmjnqaZDbyBajb9fUD75CFXW",
        )

    def test_stage_args_match_fixture_borsh(self):
        self.assertEqual("0x" + encode_stage_args(FIXTURE["csi"], FIXTURE["signature"]).hex(), FIXTURE["borshReport"])

    def test_message_layout(self):
        payer = bytes(range(32))
        msg = build_stage_message(payer, PROGRAM, FIXTURE["csi"], FIXTURE["signature"], bytes(32))
        self.assertEqual(msg[:4], bytes([1, 0, 4, 6]))  # header + 6 keys
        keys = [msg[4 + 32 * i : 36 + 32 * i] for i in range(6)]
        self.assertEqual(keys[0], payer)
        self.assertEqual(keys[5], PROGRAM)
        self.assertEqual(keys[2], find_program_address([b"config"], PROGRAM)[0])
        data = msg[-(8 + 298) :]
        self.assertEqual(data[:8], solana_stager.STAGE_DISCRIMINATOR)
        self.assertLess(len(msg) + 65, 1232)  # fits a Solana tx


class FakeKms:
    def __init__(self):
        self.key = Ed25519PrivateKey.generate()
        self.signed = []

    def get_public_key(self, KeyId):
        raw = self.key.public_key().public_bytes_raw()
        return {"PublicKey": bytes.fromhex("302a300506032b6570032100") + raw}

    def sign(self, KeyId, Message, MessageType, SigningAlgorithm):
        assert (MessageType, SigningAlgorithm) == ("RAW", "ED25519_SHA_512")
        self.signed.append(Message)
        return {"Signature": self.key.sign(Message)}


@unittest.skipIf(Ed25519PrivateKey is None, "cryptography not installed")
class StagerTest(unittest.TestCase):
    def _stager(self, accounts):
        kms = FakeKms()
        stager = SolanaStager("key", "https://rpc.invalid", FIXTURE["programId"], kms_client=kms)
        sent = []

        def rpc(method, params):
            if method == "getAccountInfo":
                owner = accounts.get(params[0])
                return {"value": {"owner": owner} if owner else None}
            if method == "getLatestBlockhash":
                return {"value": {"blockhash": b58encode(bytes([7]) * 32)}}
            if method == "sendTransaction":
                sent.append(base64.b64decode(params[0]))
                return "txsig"
            raise AssertionError(method)

        stager._rpc = rpc
        return stager, kms, sent

    def test_submits_kms_signed_stage_tx(self):
        stager, kms, sent = self._stager({})
        out = stager.ensure_staged(FIXTURE["csi"], FIXTURE["signature"])
        self.assertEqual(out, {"stage": "SUBMITTED", "stageTx": "txsig"})
        tx = sent[0]
        self.assertEqual(tx[0], 1)
        sig, message = tx[1:65], tx[65:]
        self.assertEqual(message, kms.signed[0])
        Ed25519PublicKey.from_public_bytes(stager.payer).verify(sig, message)  # valid Solana signature
        self.assertEqual(message[4:36], stager.payer)  # KMS key is the fee payer

    def test_idempotent_when_staged_or_settled(self):
        iid = FIXTURE["csi"]["instructionId"]
        program = FIXTURE["programId"]
        for seed, state in ((b"staged", "STAGED"), (b"executed", "SETTLED")):
            addr = b58encode(find_program_address([seed, bytes.fromhex(iid[2:])], PROGRAM)[0])
            stager, _, sent = self._stager({addr: program})
            self.assertEqual(stager.ensure_staged(FIXTURE["csi"], FIXTURE["signature"]), {"stage": state})
            self.assertEqual(sent, [])


class AppStagingTest(unittest.TestCase):
    def test_stage_failure_keeps_instruction(self):
        import importlib

        os.environ.update(
            {
                "INSTRUCTIONS_TABLE": "i", "IDEMPOTENCY_TABLE": "d", "AUDIT_TABLE": "a", "RAW_BUCKET": "b",
                "KMS_KEY_ID": "k", "ALLOWED_CHAIN_ID": "11155111", "AWS_DEFAULT_REGION": "us-east-1",
                "SOLANA_CHAIN_ID": "16423721717087811551", "SOLANA_PROGRAM_ID": FIXTURE["programId"],
                "SOLANA_STAGER_KEY_ID": "stager",
            }
        )
        app = importlib.reload(importlib.import_module("app"))
        try:
            created = {"status": "PENDING", "instruction": FIXTURE["csi"], "signature": FIXTURE["signature"]}
            broken = mock.Mock()
            broken.ensure_staged.side_effect = RuntimeError("rpc down")
            with mock.patch.object(app, "_create_solana_instruction", return_value=dict(created)), mock.patch.object(
                app, "_get_stager", return_value=broken
            ):
                self.assertEqual(app._post_messages_solana({})["stage"], "FAILED")
            ok = mock.Mock()
            ok.ensure_staged.return_value = {"stage": "SUBMITTED", "stageTx": "sig"}
            with mock.patch.object(app, "_create_solana_instruction", return_value=dict(created)), mock.patch.object(
                app, "_get_stager", return_value=ok
            ):
                self.assertEqual(app._post_messages_solana({})["stageTx"], "sig")
        finally:
            os.environ["SOLANA_STAGER_KEY_ID"] = ""
            importlib.reload(app)


if __name__ == "__main__":
    unittest.main()
