// TypeScript mirror of aws/solana_csi.py and programs/settlement (hashing, signing, Borsh).
import { secp256k1 } from "@noble/curves/secp256k1";
import { keccak_256 } from "@noble/hashes/sha3";
import { PublicKey } from "@solana/web3.js";

export const INTENT = { MINT_ONLY: 0, BURN_AND_MINT: 1, BURN_ONLY: 2 } as const;
export const SOLANA_DEVNET_CHAIN_ID = 16423721717087811551n;

const DOMAIN_TYPE = "SolanaDomain(string name,string version,uint256 chainId,bytes32 programId)";
const CSI_TYPE =
  "SolanaSettlementInstruction(bytes32 instructionId,bytes32 messageDigest,bytes32 asset,uint256 amount," +
  "bytes32 fromParty,bytes32 toParty,uint64 valueTime,uint64 createdAt,uint64 expiry,uint8 intent," +
  "uint256 chainId,bytes32 nonce)";

export interface Csi {
  instructionId: Buffer;
  messageDigest: Buffer;
  asset: PublicKey;
  amount: bigint;
  fromParty: PublicKey;
  toParty: PublicKey;
  valueTime: bigint;
  createdAt: bigint;
  expiry: bigint;
  intent: number;
  chainId: bigint;
  nonce: Buffer;
}

export const keccak = (...parts: Uint8Array[]): Buffer => Buffer.from(keccak_256(Buffer.concat(parts)));

const be = (v: bigint, len: number): Buffer => Buffer.from(v.toString(16).padStart(len * 2, "0"), "hex");
const le64 = (v: bigint): Buffer => {
  const b = Buffer.alloc(8);
  b.writeBigUInt64LE(v);
  return b;
};
const u256 = (v: bigint) => be(v, 32);
const str = (s: string) => keccak(Buffer.from(s, "utf8"));

export function deriveInstructionId(c: Omit<Csi, "instructionId">): Buffer {
  return keccak(
    Buffer.from("CSI_SOL_V1"),
    c.messageDigest,
    c.asset.toBuffer(),
    u256(c.amount),
    c.fromParty.toBuffer(),
    c.toParty.toBuffer(),
    be(c.valueTime, 8),
    Buffer.from([c.intent]),
    u256(c.chainId),
    be(c.createdAt, 8),
    be(c.expiry, 8),
    c.nonce,
  );
}

export function structHash(c: Csi): Buffer {
  return keccak(
    str(CSI_TYPE),
    c.instructionId,
    c.messageDigest,
    c.asset.toBuffer(),
    u256(c.amount),
    c.fromParty.toBuffer(),
    c.toParty.toBuffer(),
    u256(c.valueTime),
    u256(c.createdAt),
    u256(c.expiry),
    u256(BigInt(c.intent)),
    u256(c.chainId),
    c.nonce,
  );
}

export function hashTypedData(c: Csi, programId: PublicKey): Buffer {
  const domain = keccak(str(DOMAIN_TYPE), str("SettlementInstruction"), str("1"), u256(c.chainId), programId.toBuffer());
  return keccak(Buffer.from([0x19, 0x01]), domain, structHash(c));
}

/** 65-byte r||s||v (v = 27/28), low-s — same shape as aws/kms_signer.py output. */
export function sign(digest: Buffer, privateKeyHex: string): Buffer {
  const sig = secp256k1.sign(digest, privateKeyHex.replace(/^0x/, ""), { lowS: true });
  return Buffer.concat([be(sig.r, 32), be(sig.s, 32), Buffer.from([27 + sig.recovery])]);
}

export function ethAddress(privateKeyHex: string): Buffer {
  const pub = secp256k1.getPublicKey(privateKeyHex.replace(/^0x/, ""), false);
  return keccak(pub.slice(1)).subarray(12);
}

export function encodeReport(c: Csi, signature: Buffer): Buffer {
  return Buffer.concat([
    c.instructionId,
    c.messageDigest,
    c.asset.toBuffer(),
    le64(c.amount),
    c.fromParty.toBuffer(),
    c.toParty.toBuffer(),
    le64(c.valueTime),
    le64(c.createdAt),
    le64(c.expiry),
    Buffer.from([c.intent]),
    le64(c.chainId),
    c.nonce,
    signature,
  ]);
}

export function buildCsi(p: {
  asset: PublicKey;
  amount: bigint;
  fromParty: PublicKey;
  toParty: PublicKey;
  intent: number;
  reference: string;
  chainId?: bigint;
  createdAt?: bigint;
  expiry?: bigint;
}): Csi {
  const now = BigInt(Math.floor(Date.now() / 1000));
  const base = {
    messageDigest: keccak(Buffer.from(`raw:${p.reference}`)),
    asset: p.asset,
    amount: p.amount,
    fromParty: p.fromParty,
    toParty: p.toParty,
    valueTime: now,
    createdAt: p.createdAt ?? now,
    expiry: p.expiry ?? now + 3600n,
    intent: p.intent,
    chainId: p.chainId ?? SOLANA_DEVNET_CHAIN_ID,
    nonce: keccak(Buffer.from(p.reference)),
  };
  return { instructionId: deriveInstructionId(base), ...base };
}
