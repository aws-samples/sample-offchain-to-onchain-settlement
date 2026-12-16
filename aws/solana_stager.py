"""Stages KMS-signed Solana CSIs on-chain (see non-evm-deployments/solana).

A CSI + signature (298 bytes) does not fit in a CRE Solana report, so the
stage worker Lambda (solana_stage_worker.py, fed by SQS) stores it in the program's Staged PDA with a `stage` transaction. The
fee payer is an AWS KMS Ed25519 key (ECC_NIST_EDWARDS25519): no private key
exists outside KMS. Staging moves no value; the program re-verifies the
secp256k1 CSI signature, and only a CRE report can settle.

Pure Python (no Solana SDK) to keep the Lambda dependency-free.
"""
import base64
import hashlib
import json
import struct
import urllib.request
from typing import Dict, List, Tuple

import boto3

from solana_csi import b58decode, b58encode

SYSTEM_PROGRAM = bytes(32)
INTENTS = {"MINT_ONLY": 0, "BURN_AND_MINT": 1, "BURN_ONLY": 2}
STAGE_DISCRIMINATOR = hashlib.sha256(b"global:stage").digest()[:8]

# --- Ed25519 point check (for PDA derivation: PDAs must be off-curve) ---
_P = 2**255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def _on_curve(point: bytes) -> bool:
    """Matches curve25519-dalek CompressedEdwardsY::decompress().is_some()."""
    y = (int.from_bytes(point, "little") & ((1 << 255) - 1)) % _P
    y2 = y * y % _P
    x2 = (y2 - 1) * pow(_D * y2 + 1, _P - 2, _P) % _P
    return x2 == 0 or pow(x2, (_P - 1) // 2, _P) == 1  # x^2 must be a square


def find_program_address(seeds: List[bytes], program_id: bytes) -> Tuple[bytes, int]:
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + program_id + b"ProgramDerivedAddress").digest()
        if not _on_curve(h):
            return h, bump
    raise ValueError("no viable PDA bump")


# --- Encoding ---
def _shortvec(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _hex(value: str, size: int, field: str) -> bytes:
    raw = bytes.fromhex(value[2:] if value.startswith("0x") else value)
    if len(raw) != size:
        raise ValueError(f"invalid {field}")
    return raw


def encode_stage_args(instruction: Dict, signature_hex: str) -> bytes:
    """Borsh(SolanaCsi, [u8;65]) from the stored instruction map (to_dict_solana)."""
    u64 = lambda v: struct.pack("<Q", int(v))  # noqa: E731
    return b"".join(
        [
            _hex(instruction["instructionId"], 32, "instructionId"),
            _hex(instruction["messageDigest"], 32, "messageDigest"),
            b58decode(instruction["asset"]),
            u64(instruction["amount"]),
            b58decode(instruction["fromParty"]),
            b58decode(instruction["toParty"]),
            u64(instruction["valueTime"]),
            u64(instruction["createdAt"]),
            u64(instruction["expiry"]),
            bytes([INTENTS[instruction["intent"]]]),
            u64(instruction["chainId"]),
            _hex(instruction["nonce"], 32, "nonce"),
            _hex(signature_hex, 65, "signature"),
        ]
    )


def build_stage_message(payer: bytes, program_id: bytes, instruction: Dict, signature_hex: str, blockhash: bytes) -> bytes:
    """Legacy message for `stage`. Account order matches `Stage` in lib.rs."""
    instruction_id = _hex(instruction["instructionId"], 32, "instructionId")
    config, _ = find_program_address([b"config"], program_id)
    staged, _ = find_program_address([b"staged", instruction_id], program_id)
    executed, _ = find_program_address([b"executed", instruction_id], program_id)
    # Keys sorted as the runtime requires: writable signer, writable, readonly.
    keys = [payer, staged, config, executed, SYSTEM_PROGRAM, program_id]
    header = bytes([1, 0, 4])  # 1 signature, 0 readonly signed, 4 readonly unsigned
    ix_accounts = bytes([0, 2, 1, 3, 4])  # payer, config, staged, executed, system_program
    data = STAGE_DISCRIMINATOR + encode_stage_args(instruction, signature_hex)
    ix = bytes([5]) + _shortvec(len(ix_accounts)) + ix_accounts + _shortvec(len(data)) + data
    return header + _shortvec(len(keys)) + b"".join(keys) + blockhash + _shortvec(1) + ix


def staged_address(program_id: bytes, instruction_id_hex: str) -> bytes:
    return find_program_address([b"staged", _hex(instruction_id_hex, 32, "instructionId")], program_id)[0]


def executed_address(program_id: bytes, instruction_id_hex: str) -> bytes:
    return find_program_address([b"executed", _hex(instruction_id_hex, 32, "instructionId")], program_id)[0]


class SolanaStager:
    def __init__(self, key_id: str, rpc_url: str, program_id: str, kms_client=None) -> None:
        self._key_id = key_id
        self._rpc_url = rpc_url
        self._program_id = b58decode(program_id)
        self._kms = kms_client or boto3.client("kms")
        self._payer = None

    @property
    def payer(self) -> bytes:
        if self._payer is None:
            spki = self._kms.get_public_key(KeyId=self._key_id)["PublicKey"]
            self._payer = bytes(spki)[-32:]  # Ed25519 SPKI ends with the raw 32-byte key
        return self._payer

    def _rpc(self, method: str, params: list):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(self._rpc_url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310 - fixed https RPC URL from config
            out = json.loads(resp.read())
        if "error" in out:
            raise RuntimeError(f"solana rpc {method}: {out['error'].get('message')}")
        return out["result"]

    def _program_owned(self, address: bytes) -> bool:
        info = self._rpc("getAccountInfo", [b58encode(address), {"encoding": "base64", "commitment": "confirmed"}])
        value = info.get("value")
        return bool(value) and value.get("owner") == b58encode(self._program_id)

    def is_staged(self, instruction_id_hex: str) -> bool:
        return self._program_owned(staged_address(self._program_id, instruction_id_hex))

    def ensure_staged(self, instruction: Dict, signature_hex: str) -> Dict[str, str]:
        """Idempotent: no-op if already staged or settled. Returns {"stage": state, "stageTx": sig?}."""
        iid = instruction["instructionId"]
        if self._program_owned(executed_address(self._program_id, iid)):
            return {"stage": "SETTLED"}
        if self._program_owned(staged_address(self._program_id, iid)):
            return {"stage": "STAGED"}

        blockhash = self._rpc("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"]
        message = build_stage_message(self.payer, self._program_id, instruction, signature_hex, b58decode(blockhash))
        sig = self._kms.sign(
            KeyId=self._key_id, Message=message, MessageType="RAW", SigningAlgorithm="ED25519_SHA_512"
        )["Signature"]
        if len(sig) != 64:
            raise ValueError("unexpected Ed25519 signature length")
        tx = _shortvec(1) + bytes(sig) + message
        tx_sig = self._rpc(
            "sendTransaction",
            [base64.b64encode(tx).decode(), {"encoding": "base64", "preflightCommitment": "confirmed"}],
        )
        return {"stage": "SUBMITTED", "stageTx": tx_sig}
