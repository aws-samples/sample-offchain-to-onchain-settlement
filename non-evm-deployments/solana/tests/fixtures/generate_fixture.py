"""Generate the cross-language golden vector for the Solana CSI.

Run from the repo root:  PYTHONPATH=aws python3 non-evm-deployments/solana/tests/fixtures/generate_fixture.py
The Python test (tests/aws/test_solana_csi.py), the Anchor TS test and the Go
CRE test all assert against signed_csi.json, proving AWS, the program and the
workflow agree on IDs, digests and Borsh encoding.
"""
import json
import os
import struct

from crypto import keccak256, pubkey_to_address, secp256k1_pubkey, secp256k1_sign, signature_to_bytes
from solana_csi import b58decode, b58encode, derive_instruction_id_solana, hash_csi_solana, hash_typed_data_solana

# Well-known public test key (web3 docs). Never use for real funds.
TEST_PRIVATE_KEY = 0x4C0883A69102937D6231471B5DBB6204FE5129617082792AE468D01A3F362318
PROGRAM_ID = "DHZYTqZ45hvHcjxiw51Wsh44MACkiRfNaWHR5LmuUm3q"
CHAIN_ID = 16423721717087811551  # CRE solana-devnet chain selector


def build_fixture() -> dict:
    f = {
        "message_digest": keccak256(b"SOLANA-FIXTURE"),
        "asset": b58decode("4LTksEDzHp7X2keAjU8kumFHtydEDkX2td43xx9w8B3G"),
        "amount": 1_000_000,
        "from_party": b58decode("8ZEN5t3E3Nkmu2WuwHcGf2DJV34KTSYw6rLWmJ3C4j5Y"),
        "to_party": b58decode("H1DYHLLaC7XVSgyew9PjLcfa59myrZCfjiHeXGG4145g"),
        "value_time": 1_700_000_000,
        "created_at": 1_700_000_000,
        "expiry": 4_102_444_800,
        "intent": 1,
        "chain_id": CHAIN_ID,
        "nonce": keccak256(b"REF-SOL-001"),
    }
    f["instruction_id"] = derive_instruction_id_solana(
        f["message_digest"], f["asset"], f["amount"], f["from_party"], f["to_party"],
        f["value_time"], f["intent"], f["chain_id"], f["created_at"], f["expiry"], f["nonce"],
    )
    program_id = b58decode(PROGRAM_ID)
    digest = hash_typed_data_solana(f, program_id)
    r, s, v = secp256k1_sign(digest, TEST_PRIVATE_KEY)
    signature = signature_to_bytes(r, s, v)

    borsh = (
        f["instruction_id"] + f["message_digest"] + f["asset"] + struct.pack("<Q", f["amount"])
        + f["from_party"] + f["to_party"]
        + struct.pack("<QQQ", f["value_time"], f["created_at"], f["expiry"])
        + bytes([f["intent"]]) + struct.pack("<Q", f["chain_id"]) + f["nonce"] + signature
    )
    return {
        "programId": PROGRAM_ID,
        "signerPrivateKey": hex(TEST_PRIVATE_KEY),
        "signerAddress": pubkey_to_address(secp256k1_pubkey(TEST_PRIVATE_KEY)),
        "csi": {
            "instructionId": "0x" + f["instruction_id"].hex(),
            "messageDigest": "0x" + f["message_digest"].hex(),
            "asset": b58encode(f["asset"]),
            "amount": str(f["amount"]),
            "fromParty": b58encode(f["from_party"]),
            "toParty": b58encode(f["to_party"]),
            "valueTime": f["value_time"],
            "createdAt": f["created_at"],
            "expiry": f["expiry"],
            "intent": "BURN_AND_MINT",
            "chainId": str(f["chain_id"]),  # string: exceeds JS safe-integer range
            "nonce": "0x" + f["nonce"].hex(),
        },
        "structHash": "0x" + hash_csi_solana(f).hex(),
        "digest": "0x" + digest.hex(),
        "signature": "0x" + signature.hex(),
        "borshReport": "0x" + borsh.hex(),
    }


if __name__ == "__main__":
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "signed_csi.json")
    with open(out, "w") as fh:
        json.dump(build_fixture(), fh, indent=2)
        fh.write("\n")
    print(out)
