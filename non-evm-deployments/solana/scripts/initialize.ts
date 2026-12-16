// Initializes the settlement program on Solana (devnet by default):
// config (KMS signer allowlist + CRE forwarder authority), rent vault,
// Token-2022 mint (authority PDA = mint authority + permanent delegate), demo ATAs.
// Idempotent: safe to re-run. Writes results to .deploy-output.env.
import * as anchor from "@coral-xyz/anchor";
import {
  ExtensionType,
  TOKEN_2022_PROGRAM_ID,
  createAssociatedTokenAccountIdempotent,
  createInitializeMintInstruction,
  createInitializePermanentDelegateInstruction,
  getMintLen,
} from "@solana/spl-token";
import { Connection, Keypair, LAMPORTS_PER_SOL, PublicKey, SystemProgram, Transaction } from "@solana/web3.js";
import fs from "fs";
import os from "os";
import path from "path";

const env = (k: string, d?: string) => {
  const v = process.env[k] ?? d;
  if (v === undefined || v === "") throw new Error(`${k} is required`);
  return v;
};
const BPF_UPGRADEABLE_LOADER = new PublicKey("BPFLoaderUpgradeab1e11111111111111111111111");

async function main() {
  const root = path.resolve(__dirname, "..");
  const idl = JSON.parse(fs.readFileSync(path.join(root, "target/idl/settlement.json"), "utf8"));
  const walletPath = env("SOLANA_KEYPAIR", path.join(os.homedir(), ".config/solana/id.json")).replace(/^~/, os.homedir());
  const payer = Keypair.fromSecretKey(Uint8Array.from(JSON.parse(fs.readFileSync(walletPath, "utf8"))));
  const connection = new Connection(env("SOLANA_RPC_URL", "https://api.devnet.solana.com"), "confirmed");
  const provider = new anchor.AnchorProvider(connection, new anchor.Wallet(payer), { commitment: "confirmed" });
  const program = new anchor.Program(idl, provider);
  const programId = program.programId;

  const kmsSigner = Buffer.from(env("KMS_SIGNER").replace(/^0x/, ""), "hex");
  if (kmsSigner.length !== 20) throw new Error("KMS_SIGNER must be a 20-byte hex address");
  const chainId = new anchor.BN(env("SOLANA_CHAIN_ID", "16423721717087811551"));
  const forwarderProgram = new PublicKey(env("SOLANA_FORWARDER_PROGRAM"));
  const forwarderState = new PublicKey(env("SOLANA_FORWARDER_STATE"));
  const forwarderAuthority = PublicKey.findProgramAddressSync(
    [Buffer.from("forwarder"), forwarderState.toBuffer(), programId.toBuffer()],
    forwarderProgram,
  )[0];

  const pda = (s: string) => PublicKey.findProgramAddressSync([Buffer.from(s)], programId)[0];
  const [config, vault, authority] = [pda("config"), pda("vault"), pda("authority")];

  if (!(await connection.getAccountInfo(config))) {
    const programData = PublicKey.findProgramAddressSync([programId.toBuffer()], BPF_UPGRADEABLE_LOADER)[0];
    await program.methods
      .initialize(chainId, forwarderAuthority, [...kmsSigner])
      .accountsPartial({ config, vault, authority, admin: payer.publicKey, program: programId, programData })
      .rpc();
    console.error(`Initialized config ${config.toBase58()}`);
  } else {
    // Re-run (e.g. the AWS stack was recreated with a new KMS key): trust the current KMS signer.
    // Other signers are left as-is; remove stale ones with `remove_signer` if needed.
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    const state = await (program.account as any).config.fetch(config);
    const signers: Buffer[] = state.signers.map((s: number[]) => Buffer.from(s));
    if (signers.some((s) => s.equals(kmsSigner))) {
      console.error("Config already initialized; KMS signer already authorized");
    } else if (!state.admin.equals(payer.publicKey)) {
      throw new Error(`KMS signer 0x${kmsSigner.toString("hex")} is not authorized and ${payer.publicKey.toBase58()} is not the admin`);
    } else {
      await program.methods.addSigner([...kmsSigner]).accountsPartial({ config, admin: payer.publicKey }).rpc();
      console.error(`Added KMS signer 0x${kmsSigner.toString("hex")} (existing: ${signers.map((s) => "0x" + s.toString("hex")).join(", ") || "none"})`);
    }
    if (!state.forwarderAuthority.equals(forwarderAuthority)) {
      console.error(`Note: on-chain forwarder ${state.forwarderAuthority.toBase58()} differs from .env; rotate with set_forwarder_authority if intended`);
    }
  }

  // Keep the rent vault funded: each Executed PDA costs ~0.001 SOL of rent.
  const target = Number(env("VAULT_FUNDING_SOL", "0.5")) * LAMPORTS_PER_SOL;
  const current = await connection.getBalance(vault);
  if (current < target) {
    await provider.sendAndConfirm(
      new Transaction().add(SystemProgram.transfer({ fromPubkey: payer.publicKey, toPubkey: vault, lamports: target - current })),
    );
  }

  let mint: PublicKey;
  if (process.env.SOLANA_MINT) {
    mint = new PublicKey(process.env.SOLANA_MINT);
  } else {
    const mintKp = Keypair.generate();
    const space = getMintLen([ExtensionType.PermanentDelegate]);
    await provider.sendAndConfirm(
      new Transaction().add(
        SystemProgram.createAccount({
          fromPubkey: payer.publicKey,
          newAccountPubkey: mintKp.publicKey,
          space,
          lamports: await connection.getMinimumBalanceForRentExemption(space),
          programId: TOKEN_2022_PROGRAM_ID,
        }),
        createInitializePermanentDelegateInstruction(mintKp.publicKey, authority, TOKEN_2022_PROGRAM_ID),
        createInitializeMintInstruction(mintKp.publicKey, Number(env("SOLANA_MINT_DECIMALS", "6")), authority, null, TOKEN_2022_PROGRAM_ID),
      ),
      [mintKp],
    );
    mint = mintKp.publicKey;
    console.error(`Created Token-2022 mint ${mint.toBase58()}`);
  }

  // Parties must hold a token account for the mint before settlement (the receiver has no payer).
  for (const owner of (process.env.SOLANA_DEMO_OWNERS || payer.publicKey.toBase58()).split(",").filter(Boolean)) {
    await createAssociatedTokenAccountIdempotent(connection, payer, mint, new PublicKey(owner.trim()), {}, TOKEN_2022_PROGRAM_ID);
  }

  const out = {
    SOLANA_PROGRAM_ID: programId.toBase58(),
    SOLANA_MINT: mint.toBase58(),
    SOLANA_FORWARDER_AUTHORITY: forwarderAuthority.toBase58(),
    SOLANA_CONFIG_PDA: config.toBase58(),
    SOLANA_VAULT_PDA: vault.toBase58(),
    SOLANA_AUTHORITY_PDA: authority.toBase58(),
  };
  fs.writeFileSync(
    path.join(root, ".deploy-output.env"),
    Object.entries(out).map(([k, v]) => `${k}=${v}`).join("\n") + "\n",
  );
  console.log(JSON.stringify(out, null, 2));
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
