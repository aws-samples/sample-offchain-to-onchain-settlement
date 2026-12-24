"""Solana variant of the Canonical Settlement Instruction (CSI).

Mirrors csi.py but uses 32-byte Solana pubkeys (base58) for asset (SPL mint)
and parties (wallet owners), and binds the signature to the Solana program ID.
Hashing stays keccak256/EIP-712-style so the same KMS secp256k1 key signs both
chains; the Anchor program verifies with the secp256k1_recover syscall.
"""
from typing import Dict

from crypto import keccak256

DOMAIN_NAME = "SettlementInstruction"
DOMAIN_VERSION = "1"

SOLANA_DOMAIN_TYPE = "SolanaDomain(string name,string version,uint256 chainId,bytes32 programId)"
SOLANA_CSI_TYPE = (
    "SolanaSettlementInstruction(bytes32 instructionId,bytes32 messageDigest,bytes32 asset,"
    "uint256 amount,bytes32 fromParty,bytes32 toParty,uint64 valueTime,uint64 createdAt,uint64 expiry,"
    "uint8 intent,uint256 chainId,bytes32 nonce)"
)

U64_MAX = (1 << 64) - 1

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {c: i for i, c in enumerate(_B58_ALPHABET)}


def b58encode(data: bytes) -> str:
    num = int.from_bytes(data, "big")
    out = ""
    while num > 0:
        num, rem = divmod(num, 58)
        out = _B58_ALPHABET[rem] + out
    pad = len(data) - len(data.lstrip(b"\x00"))
    return "1" * pad + out


def b58decode(value: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise ValueError("invalid base58")
    num = 0
    for ch in value:
        if ch not in _B58_INDEX:
            raise ValueError("invalid base58")
        num = num * 58 + _B58_INDEX[ch]
    body = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    pad = len(value) - len(value.lstrip("1"))
    return b"\x00" * pad + body


def decode_pubkey(value: str, field: str) -> bytes:
    try:
        raw = b58decode(value)
    except ValueError:
        raise ValueError(f"{field} must be a base58 Solana public key")
    if len(raw) != 32:
        raise ValueError(f"{field} must be a base58 Solana public key")
    return raw


def _u256(value: int) -> bytes:
    if value < 0 or value >= 1 << 256:
        raise ValueError("uint256 out of range")
    return value.to_bytes(32, "big")


def _b32(value: bytes) -> bytes:
    if len(value) != 32:
        raise ValueError("bytes32 must be 32 bytes")
    return value


def derive_instruction_id_solana(
    message_digest: bytes,
    asset: bytes,
    amount: int,
    from_party: bytes,
    to_party: bytes,
    value_time: int,
    intent: int,
    chain_id: int,
    created_at: int,
    expiry: int,
    nonce: bytes,
) -> bytes:
    packed = (
        b"CSI_SOL_V1"
        + _b32(message_digest)
        + _b32(asset)
        + _u256(amount)
        + _b32(from_party)
        + _b32(to_party)
        + value_time.to_bytes(8, "big")
        + intent.to_bytes(1, "big")
        + _u256(chain_id)
        + created_at.to_bytes(8, "big")
        + expiry.to_bytes(8, "big")
        + _b32(nonce)
    )
    return keccak256(packed)


def solana_domain_separator(chain_id: int, program_id: bytes) -> bytes:
    return keccak256(
        keccak256(SOLANA_DOMAIN_TYPE.encode("utf-8"))
        + keccak256(DOMAIN_NAME.encode("utf-8"))
        + keccak256(DOMAIN_VERSION.encode("utf-8"))
        + _u256(chain_id)
        + _b32(program_id)
    )


def hash_csi_solana(f: Dict) -> bytes:
    return keccak256(
        keccak256(SOLANA_CSI_TYPE.encode("utf-8"))
        + _b32(f["instruction_id"])
        + _b32(f["message_digest"])
        + _b32(f["asset"])
        + _u256(f["amount"])
        + _b32(f["from_party"])
        + _b32(f["to_party"])
        + _u256(f["value_time"])
        + _u256(f["created_at"])
        + _u256(f["expiry"])
        + _u256(f["intent"])
        + _u256(f["chain_id"])
        + _b32(f["nonce"])
    )


def hash_typed_data_solana(f: Dict, program_id: bytes) -> bytes:
    return keccak256(b"\x19\x01" + solana_domain_separator(f["chain_id"], program_id) + hash_csi_solana(f))


def to_dict_solana(f: Dict, intent_name: str) -> Dict:
    return {
        "instructionId": "0x" + f["instruction_id"].hex(),
        "messageDigest": "0x" + f["message_digest"].hex(),
        "asset": b58encode(f["asset"]),
        "amount": str(f["amount"]),
        "fromParty": b58encode(f["from_party"]),
        "toParty": b58encode(f["to_party"]),
        "valueTime": f["value_time"],
        "createdAt": f["created_at"],
        "expiry": f["expiry"],
        "intent": intent_name,
        "chainId": f["chain_id"],
        "nonce": "0x" + f["nonce"].hex(),
    }


def typed_data_payload_solana(f: Dict, program_id: bytes) -> Dict:
    message = to_dict_solana(f, "")
    message["intent"] = f["intent"]
    return {
        "types": {
            "SolanaDomain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "programId", "type": "bytes32"},
            ],
            "SolanaSettlementInstruction": [
                {"name": "instructionId", "type": "bytes32"},
                {"name": "messageDigest", "type": "bytes32"},
                {"name": "asset", "type": "bytes32"},
                {"name": "amount", "type": "uint256"},
                {"name": "fromParty", "type": "bytes32"},
                {"name": "toParty", "type": "bytes32"},
                {"name": "valueTime", "type": "uint64"},
                {"name": "createdAt", "type": "uint64"},
                {"name": "expiry", "type": "uint64"},
                {"name": "intent", "type": "uint8"},
                {"name": "chainId", "type": "uint256"},
                {"name": "nonce", "type": "bytes32"},
            ],
        },
        "primaryType": "SolanaSettlementInstruction",
        "domain": {
            "name": DOMAIN_NAME,
            "version": DOMAIN_VERSION,
            "chainId": f["chain_id"],
            "programId": b58encode(program_id),
        },
        "message": message,
    }
