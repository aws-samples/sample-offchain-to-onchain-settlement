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
from typing import Dict, List, Optional, Tuple

import boto3

from solana_csi import b58decode, b58encode

SYSTEM_PROGRAM = bytes(32)
ATA_PROGRAM = b58decode("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
TOKEN_PROGRAMS = {
    b58decode("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"),  # SPL Token
    b58decode("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"),  # Token-2022
}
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


# An instruction: (program_id, [(pubkey, is_signer, is_writable), ...], data)
Ix = Tuple[bytes, List[Tuple[bytes, bool, bool]], bytes]


def compile_message(payer: bytes, instructions: List[Ix], blockhash: bytes) -> bytes:
    """Legacy message with payer as the only signer. Keys are deduplicated (flags merged) and
    ordered as the runtime requires: signer+writable, writable, readonly."""
    flags: Dict[bytes, List[bool]] = {payer: [True, True]}
    for program, metas, _ in instructions:
        for key, signer, writable in metas:
            f = flags.setdefault(key, [False, False])
            f[0], f[1] = f[0] or signer, f[1] or writable
        flags.setdefault(program, [False, False])
    if any(signer for k, (signer, _) in flags.items() if k != payer):
        raise ValueError("only the payer may sign")
    rest = [k for k in flags if k != payer]
    keys = [payer] + [k for k in rest if flags[k][1]] + [k for k in rest if not flags[k][1]]
    index = {k: i for i, k in enumerate(keys)}
    readonly_unsigned = sum(1 for k in rest if not flags[k][1])
    out = bytes([1, 0, readonly_unsigned]) + _shortvec(len(keys)) + b"".join(keys) + blockhash
    out += _shortvec(len(instructions))
    for program, metas, data in instructions:
        out += bytes([index[program]]) + _shortvec(len(metas)) + bytes(index[k] for k, _, _ in metas)
        out += _shortvec(len(data)) + data
    return out


def associated_token_address(owner: bytes, mint: bytes, token_program: bytes) -> bytes:
    return find_program_address([owner, token_program, mint], ATA_PROGRAM)[0]


def create_ata_idempotent(payer: bytes, owner: bytes, mint: bytes, token_program: bytes) -> Ix:
    """Associated Token Account `CreateIdempotent`: no-op if the account already exists."""
    ata = associated_token_address(owner, mint, token_program)
    metas = [
        (payer, True, True),
        (ata, False, True),
        (owner, False, False),
        (mint, False, False),
        (SYSTEM_PROGRAM, False, False),
        (token_program, False, False),
    ]
    return ATA_PROGRAM, metas, bytes([1])


def build_stage_message(
    payer: bytes,
    program_id: bytes,
    instruction: Dict,
    signature_hex: str,
    blockhash: bytes,
    token_program: Optional[bytes] = None,
) -> bytes:
    """`stage` (account order matches `Stage` in lib.rs). With `token_program`, the recipient's
    token account is created first if missing, so any wallet can receive (as on EVM)."""
    instruction_id = _hex(instruction["instructionId"], 32, "instructionId")
    config, _ = find_program_address([b"config"], program_id)
    staged, _ = find_program_address([b"staged", instruction_id], program_id)
    executed, _ = find_program_address([b"executed", instruction_id], program_id)
    stage_ix: Ix = (
        program_id,
        [(payer, True, True), (config, False, False), (staged, False, True), (executed, False, False),
         (SYSTEM_PROGRAM, False, False)],
        STAGE_DISCRIMINATOR + encode_stage_args(instruction, signature_hex),
    )
    instructions = [stage_ix]
    to_party = b58decode(instruction["toParty"])
    if token_program and instruction["intent"] != "BURN_ONLY" and to_party != SYSTEM_PROGRAM:
        instructions.insert(0, create_ata_idempotent(payer, to_party, b58decode(instruction["asset"]), token_program))
    return compile_message(payer, instructions, blockhash)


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
        self._token_programs: Dict[bytes, Optional[bytes]] = {}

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

    def token_program_for(self, mint: bytes) -> Optional[bytes]:
        """The mint's owning token program, or None if it isn't a token mint."""
        if mint not in self._token_programs:
            value = self._rpc("getAccountInfo", [b58encode(mint), {"encoding": "base64", "commitment": "confirmed"}])["value"]
            owner = b58decode(value["owner"]) if value else None
            self._token_programs[mint] = owner if owner in TOKEN_PROGRAMS else None
        return self._token_programs[mint]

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
        token_program = self.token_program_for(b58decode(instruction["asset"]))
        message = build_stage_message(
            self.payer, self._program_id, instruction, signature_hex, b58decode(blockhash), token_program
        )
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
