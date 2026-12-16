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

    def test_creates_recipient_token_account_first(self):
        payer = bytes(range(32))
        token_2022 = b58decode("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
        plain = build_stage_message(payer, PROGRAM, FIXTURE["csi"], FIXTURE["signature"], bytes(32))
        msg = build_stage_message(payer, PROGRAM, FIXTURE["csi"], FIXTURE["signature"], bytes(32), token_2022)
        n_keys = msg[3]
        keys = [msg[4 + 32 * i : 36 + 32 * i] for i in range(n_keys)]
        ata = solana_stager.associated_token_address(b58decode(FIXTURE["csi"]["toParty"]), b58decode(FIXTURE["csi"]["asset"]), token_2022)
        self.assertEqual(msg[:3], bytes([1, 0, n_keys - 3]))  # payer, staged, ATA are the writable keys
        staged = find_program_address([b"staged", bytes.fromhex(FIXTURE["csi"]["instructionId"][2:])], PROGRAM)[0]
        self.assertEqual(set(keys[1:3]), {staged, ata})
        self.assertIn(solana_stager.ATA_PROGRAM, keys)
        body = msg[4 + 32 * n_keys + 32 :]
        self.assertEqual(body[0], 2)  # two instructions
        self.assertEqual(keys[body[1]], solana_stager.ATA_PROGRAM)  # ATA CreateIdempotent runs first
        self.assertTrue(msg.endswith(plain[-(8 + 298):]))  # stage data unchanged
        self.assertLess(len(msg) + 65, 1232)

    def test_no_token_account_for_burn_only(self):
        payer = bytes(range(32))
        token_2022 = b58decode("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
        burn = {**FIXTURE["csi"], "intent": "BURN_ONLY"}
        self.assertEqual(
            build_stage_message(payer, PROGRAM, burn, FIXTURE["signature"], bytes(32), token_2022),
            build_stage_message(payer, PROGRAM, burn, FIXTURE["signature"], bytes(32)),
        )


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
    def _stager(self, accounts, mint_owner=None):
        kms = FakeKms()
        stager = SolanaStager("key", "https://rpc.invalid", FIXTURE["programId"], kms_client=kms)
        sent = []

        def rpc(method, params):
            if method == "getAccountInfo":
                owner = mint_owner if params[0] == FIXTURE["csi"]["asset"] else accounts.get(params[0])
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

    def test_stage_tx_includes_token_account_for_token_mint(self):
        stager, kms, sent = self._stager({}, mint_owner="TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
        stager.ensure_staged(FIXTURE["csi"], FIXTURE["signature"])
        message = sent[0][65:]
        self.assertIn(solana_stager.ATA_PROGRAM, [message[4 + 32 * i : 36 + 32 * i] for i in range(message[3])])
        Ed25519PublicKey.from_public_bytes(stager.payer).verify(sent[0][1:65], message)

    def test_idempotent_when_staged_or_settled(self):
        iid = FIXTURE["csi"]["instructionId"]
        program = FIXTURE["programId"]
        for seed, state in ((b"staged", "STAGED"), (b"executed", "SETTLED")):
            addr = b58encode(find_program_address([seed, bytes.fromhex(iid[2:])], PROGRAM)[0])
            stager, _, sent = self._stager({addr: program})
            self.assertEqual(stager.ensure_staged(FIXTURE["csi"], FIXTURE["signature"]), {"stage": state})
            self.assertEqual(sent, [])


def _solana_env(**extra):
    os.environ.update(
        {
            "INSTRUCTIONS_TABLE": "i", "IDEMPOTENCY_TABLE": "d", "AUDIT_TABLE": "a", "RAW_BUCKET": "b",
            "KMS_KEY_ID": "k", "ALLOWED_CHAIN_ID": "11155111", "AWS_DEFAULT_REGION": "us-east-1",
            "SOLANA_CHAIN_ID": "16423721717087811551", "SOLANA_PROGRAM_ID": FIXTURE["programId"],
            **extra,
        }
    )


class AppEnqueueTest(unittest.TestCase):
    def setUp(self):
        import importlib

        _solana_env(SOLANA_STAGE_QUEUE_URL="https://sqs.invalid/q")
        self.app = importlib.reload(importlib.import_module("app"))
        self.created = {"status": "PENDING", "instruction": FIXTURE["csi"], "signature": FIXTURE["signature"]}

    def tearDown(self):
        import importlib

        os.environ["SOLANA_STAGE_QUEUE_URL"] = ""
        importlib.reload(self.app)

    def _post(self, sqs, created=None):
        with mock.patch.object(self.app, "_create_solana_instruction", return_value=dict(created or self.created)), \
                mock.patch.object(self.app, "_get_sqs", return_value=sqs):
            return self.app._post_messages_solana({})

    def test_enqueues_only_the_instruction_id(self):
        sqs = mock.Mock()
        self.assertEqual(self._post(sqs)["stage"], "QUEUED")
        body = json.loads(sqs.send_message.call_args.kwargs["MessageBody"])
        self.assertEqual(body, {"instructionId": FIXTURE["csi"]["instructionId"]})

    def test_enqueue_failure_keeps_instruction(self):
        sqs = mock.Mock()
        sqs.send_message.side_effect = RuntimeError("sqs down")
        self.assertEqual(self._post(sqs)["stage"], "FAILED")

    def test_replay_keeps_known_stage_and_skips_settled(self):
        sqs = mock.Mock()
        self.assertEqual(self._post(sqs, {**self.created, "stage": "STAGED"})["stage"], "STAGED")
        sqs.reset_mock()
        self.assertNotIn("stage", self._post(sqs, {**self.created, "status": "CONFIRMED"}))
        sqs.send_message.assert_not_called()


class StageWorkerTest(unittest.TestCase):
    def setUp(self):
        import importlib

        _solana_env(SOLANA_STAGER_KEY_ID="stager")
        self.worker = importlib.reload(importlib.import_module("solana_stage_worker"))
        self.table = mock.Mock()
        self.stager = mock.Mock()
        self.worker._table, self.worker._stager = self.table, self.stager
        self.iid = FIXTURE["csi"]["instructionId"]

    def _event(self, *bodies):
        return {"Records": [{"messageId": f"m{i}", "body": json.dumps(b)} for i, b in enumerate(bodies)]}

    def _record(self, **over):
        return {"Item": {"status": "PENDING", "instruction": FIXTURE["csi"], "signature": FIXTURE["signature"], **over}}

    def test_stages_and_records_status(self):
        self.table.get_item.return_value = self._record()
        self.stager.ensure_staged.return_value = {"stage": "SUBMITTED", "stageTx": "sig"}
        self.stager.is_staged.return_value = True
        self.assertEqual(self.worker.handler(self._event({"instructionId": self.iid}), None), {"batchItemFailures": []})
        values = self.table.update_item.call_args.kwargs["ExpressionAttributeValues"]
        self.assertEqual((values[":s"], values[":t"]), ("STAGED", "sig"))

    def test_unconfirmed_stage_is_retried(self):
        self.table.get_item.return_value = self._record()
        self.stager.ensure_staged.return_value = {"stage": "SUBMITTED", "stageTx": "sig"}
        self.stager.is_staged.return_value = False
        with mock.patch.object(self.worker, "CONFIRM_TIMEOUT_S", 0), mock.patch.object(self.worker.time, "sleep"):
            out = self.worker.handler(self._event({"instructionId": self.iid}), None)
        self.assertEqual(out, {"batchItemFailures": [{"itemIdentifier": "m0"}]})

    def test_untrusted_messages_are_ignored(self):
        self.table.get_item.side_effect = [{}, self._record(status="CONFIRMED"), self._record(
            instruction={**FIXTURE["csi"], "chainId": 11155111})]
        out = self.worker.handler(
            self._event({"instructionId": "nope"}, {"instructionId": "0x" + "ab" * 32},
                        {"instructionId": self.iid}, {"instructionId": self.iid}),
            None,
        )
        self.assertEqual(out, {"batchItemFailures": []})
        self.stager.ensure_staged.assert_not_called()

    def test_rpc_failure_reports_only_that_message(self):
        self.table.get_item.return_value = self._record()
        self.stager.ensure_staged.side_effect = [RuntimeError("rpc down"), {"stage": "STAGED"}]
        out = self.worker.handler(self._event({"instructionId": self.iid}, {"instructionId": self.iid}), None)
        self.assertEqual(out, {"batchItemFailures": [{"itemIdentifier": "m0"}]})


if __name__ == "__main__":
    unittest.main()
