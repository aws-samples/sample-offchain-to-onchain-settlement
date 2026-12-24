import * as anchor from "@coral-xyz/anchor";
import { Program } from "@coral-xyz/anchor";
import {
  ExtensionType,
  TOKEN_2022_PROGRAM_ID,
  createAssociatedTokenAccountIdempotent,
  createInitializeMintInstruction,
  createInitializePermanentDelegateInstruction,
  getAccount,
  getAssociatedTokenAddressSync,
  getMintLen,
} from "@solana/spl-token";
import {
  ComputeBudgetProgram,
  Keypair,
  PublicKey,
  SystemProgram,
  Transaction,
  TransactionInstruction,
} from "@solana/web3.js";
import { expect } from "chai";
import fixture from "./fixtures/signed_csi.json";
import { Settlement } from "../target/types/settlement";
import {
  Csi,
  INTENT,
  SOLANA_DEVNET_CHAIN_ID,
  buildCsi,
  deriveInstructionId,
  encodeReport,
  ethAddress,
  hashTypedData,
  sign,
  structHash,
} from "./csi";

const BPF_UPGRADEABLE_LOADER = new PublicKey("BPFLoaderUpgradeab1e11111111111111111111111");
const SECP256K1_N = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141n;

describe("settlement", () => {
  const env = anchor.AnchorProvider.env();
  // "confirmed" avoids read-after-write lag and stale blockhashes on the local validator.
  const provider = new anchor.AnchorProvider(env.connection, env.wallet, {
    commitment: "confirmed",
    preflightCommitment: "confirmed",
  });
  anchor.setProvider(provider);
  const program = anchor.workspace.Settlement as Program<Settlement>;
  const conn = provider.connection;
  const payer = (provider.wallet as anchor.Wallet).payer;

  const signerKey = fixture.signerPrivateKey;
  const forwarderAuthority = Keypair.generate();
  const forwarderState = Keypair.generate().publicKey;
  const alice = Keypair.generate();
  const bob = Keypair.generate();
  const mint = Keypair.generate();

  const pda = (...seeds: Buffer[]) => PublicKey.findProgramAddressSync(seeds, program.programId)[0];
  const config = pda(Buffer.from("config"));
  const vault = pda(Buffer.from("vault"));
  const authority = pda(Buffer.from("authority"));
  const executedPda = (id: Buffer) => pda(Buffer.from("executed"), id);
  const stagedPda = (id: Buffer) => pda(Buffer.from("staged"), id);
  const ata = (owner: PublicKey) => getAssociatedTokenAddressSync(mint.publicKey, owner, false, TOKEN_2022_PROGRAM_ID);
  const balance = async (owner: PublicKey) =>
    (await getAccount(conn, ata(owner), "confirmed", TOKEN_2022_PROGRAM_ID)).amount;

  let cuNonce = 0;
  const stageDiscriminator = Buffer.from(program.idl.instructions.find((i) => i.name === "stage")!.discriminator);

  // Same bytes the AWS Lambda sends: discriminator || Borsh(csi, signature).
  async function stage(csi: Csi, signature: Buffer) {
    const ix = new TransactionInstruction({
      programId: program.programId,
      keys: [
        { pubkey: payer.publicKey, isSigner: true, isWritable: true },
        { pubkey: config, isSigner: false, isWritable: false },
        { pubkey: stagedPda(csi.instructionId), isSigner: false, isWritable: true },
        { pubkey: executedPda(csi.instructionId), isSigner: false, isWritable: false },
        { pubkey: SystemProgram.programId, isSigner: false, isWritable: false },
      ],
      data: Buffer.concat([stageDiscriminator, encodeReport(csi, signature)]),
    });
    return provider.sendAndConfirm(
      new Transaction().add(ComputeBudgetProgram.setComputeUnitLimit({ units: 200_000 + cuNonce++ }), ix),
    );
  }

  // The CRE report is just the 32-byte instruction ID.
  async function report(csi: Csi, fa: Keypair = forwarderAuthority) {
    const needsFrom = csi.intent !== INTENT.MINT_ONLY;
    const needsTo = csi.intent !== INTENT.BURN_ONLY;
    return program.methods
      .onReport(Buffer.alloc(0), csi.instructionId)
      .accountsPartial({
        forwarderState,
        forwarderAuthority: fa.publicKey,
        config,
        staged: stagedPda(csi.instructionId),
        executed: executedPda(csi.instructionId),
        vault,
        mint: mint.publicKey,
        authority,
        fromToken: needsFrom ? ata(csi.fromParty) : null,
        toToken: needsTo ? ata(csi.toParty) : null,
        tokenProgram: TOKEN_2022_PROGRAM_ID,
        systemProgram: SystemProgram.programId,
      })
      // Unique CU limit per call so resubmissions are distinct transactions.
      // CRE caps Solana writes at 300k CU; unique limit per call keeps resubmissions distinct.
      .preInstructions([ComputeBudgetProgram.setComputeUnitLimit({ units: 299_000 + cuNonce++ })])
      .signers([fa])
      .rpc({ commitment: "confirmed" }); // balances are read at "confirmed"
  }

  async function submit(csi: Csi, signature: Buffer, fa: Keypair = forwarderAuthority) {
    await stage(csi, signature);
    return report(csi, fa);
  }

  const signFor = (csi: Csi, key = signerKey) => sign(hashTypedData(csi, program.programId), key);

  async function expectError(p: Promise<unknown>, code: string) {
    try {
      await p;
    } catch (e) {
      expect(String(e) + JSON.stringify((e as { logs?: string[] }).logs ?? [])).to.contain(code);
      return;
    }
    expect.fail(`expected ${code}`);
  }

  const mintCsi = (reference: string, amount = 1_000n, extra: Partial<Parameters<typeof buildCsi>[0]> = {}) =>
    buildCsi({
      asset: mint.publicKey,
      amount,
      fromParty: PublicKey.default,
      toParty: alice.publicKey,
      intent: INTENT.MINT_ONLY,
      reference,
      ...extra,
    });

  before(async () => {
    const programData = PublicKey.findProgramAddressSync([program.programId.toBuffer()], BPF_UPGRADEABLE_LOADER)[0];
    await program.methods
      .initialize(new anchor.BN(SOLANA_DEVNET_CHAIN_ID.toString()), forwarderAuthority.publicKey, [
        ...ethAddress(signerKey),
      ])
      .accountsPartial({ config, vault, authority, admin: payer.publicKey, program: program.programId, programData })
      .rpc();

    // Fund the rent vault (pays for Executed PDAs).
    await provider.sendAndConfirm(
      new Transaction().add(SystemProgram.transfer({ fromPubkey: payer.publicKey, toPubkey: vault, lamports: 1e9 })),
    );

    // Token-2022 mint: authority PDA is mint authority AND permanent delegate (burn from any holder,
    // matching the EVM Token where the SettlementConsumer minter can burn).
    const space = getMintLen([ExtensionType.PermanentDelegate]);
    await provider.sendAndConfirm(
      new Transaction().add(
        SystemProgram.createAccount({
          fromPubkey: payer.publicKey,
          newAccountPubkey: mint.publicKey,
          space,
          lamports: await conn.getMinimumBalanceForRentExemption(space),
          programId: TOKEN_2022_PROGRAM_ID,
        }),
        createInitializePermanentDelegateInstruction(mint.publicKey, authority, TOKEN_2022_PROGRAM_ID),
        createInitializeMintInstruction(mint.publicKey, 6, authority, null, TOKEN_2022_PROGRAM_ID),
      ),
      [mint],
    );
    for (const owner of [alice.publicKey, bob.publicKey]) {
      await createAssociatedTokenAccountIdempotent(conn, payer, mint.publicKey, owner, {}, TOKEN_2022_PROGRAM_ID);
    }
  });

  it("matches the AWS (Python) golden vector", () => {
    const c = fixture.csi;
    const csi: Csi = {
      instructionId: Buffer.from(c.instructionId.slice(2), "hex"),
      messageDigest: Buffer.from(c.messageDigest.slice(2), "hex"),
      asset: new PublicKey(c.asset),
      amount: BigInt(c.amount),
      fromParty: new PublicKey(c.fromParty),
      toParty: new PublicKey(c.toParty),
      valueTime: BigInt(c.valueTime),
      createdAt: BigInt(c.createdAt),
      expiry: BigInt(c.expiry),
      intent: INTENT.BURN_AND_MINT,
      chainId: BigInt(c.chainId),
      nonce: Buffer.from(c.nonce.slice(2), "hex"),
    };
    expect("0x" + deriveInstructionId(csi).toString("hex")).to.equal(c.instructionId);
    expect("0x" + structHash(csi).toString("hex")).to.equal(fixture.structHash);
    expect("0x" + hashTypedData(csi, new PublicKey(fixture.programId)).toString("hex")).to.equal(fixture.digest);
    expect("0x" + encodeReport(csi, Buffer.from(fixture.signature.slice(2), "hex")).toString("hex")).to.equal(
      fixture.borshReport,
    );
    expect("0x" + ethAddress(signerKey).toString("hex")).to.equal(fixture.signerAddress);
  });

  it("MINT_ONLY mints to toParty and records execution", async () => {
    const csi = mintCsi("mint-1", 5_000n);
    await submit(csi, signFor(csi));
    expect(await balance(alice.publicKey)).to.equal(5_000n);
    // Same check as the CRE workflow: Executed PDA exists and is program-owned.
    const executed = await conn.getAccountInfo(executedPda(csi.instructionId), "confirmed");
    expect(executed?.owner.equals(program.programId)).to.equal(true);
    expect(executed!.data.subarray(8, 40).equals(csi.instructionId)).to.equal(true);
    // Staged rent was reclaimed into the vault.
    expect(await conn.getAccountInfo(stagedPda(csi.instructionId), "confirmed")).to.equal(null);
  });

  it("BURN_AND_MINT moves value from fromParty to toParty", async () => {
    const csi = buildCsi({
      asset: mint.publicKey,
      amount: 2_000n,
      fromParty: alice.publicKey,
      toParty: bob.publicKey,
      intent: INTENT.BURN_AND_MINT,
      reference: "transfer-1",
    });
    await submit(csi, signFor(csi));
    expect(await balance(alice.publicKey)).to.equal(3_000n);
    expect(await balance(bob.publicKey)).to.equal(2_000n);
  });

  it("BURN_ONLY burns from fromParty", async () => {
    const csi = buildCsi({
      asset: mint.publicKey,
      amount: 500n,
      fromParty: bob.publicKey,
      toParty: PublicKey.default,
      intent: INTENT.BURN_ONLY,
      reference: "burn-1",
    });
    await submit(csi, signFor(csi));
    expect(await balance(bob.publicKey)).to.equal(1_500n);
  });

  it("replay_reverts", async () => {
    const csi = mintCsi("replay-1");
    const sig = signFor(csi);
    await submit(csi, sig);
    await expectError(report(csi), "AlreadyExecuted"); // re-delivered CRE report
    await expectError(stage(csi, sig), "AlreadyExecuted"); // re-staging an executed CSI
    expect(await balance(alice.publicKey)).to.equal(4_000n);
  });

  it("on_report fails for an instruction that was never staged", async () => {
    await expectError(report(mintCsi("unstaged-1")), "NotStaged");
  });

  it("stage is idempotent per instruction ID (second stage fails, first still settles)", async () => {
    const csi = mintCsi("double-stage-1", 3n);
    const sig = signFor(csi);
    await stage(csi, sig);
    await expectError(stage(csi, sig), "already in use");
    await report(csi);
    expect(await balance(alice.publicKey)).to.equal(4_003n);
  });

  it("close_expired reclaims a stale staged CSI only after expiry", async () => {
    const now = BigInt(Math.floor(Date.now() / 1000));
    const csi = mintCsi("stale-1", 1n, { createdAt: now - 10n, expiry: now + 2n });
    await stage(csi, signFor(csi));
    const close = () =>
      program.methods.closeExpired().accountsPartial({ config, staged: stagedPda(csi.instructionId), vault }).rpc();
    await expectError(close(), "NotExpired");
    // The validator clock trails wall time slightly; retry until it passes expiry.
    for (let i = 0; ; i++) {
      await new Promise((r) => setTimeout(r, 2_000));
      try {
        await close();
        break;
      } catch (e) {
        if (i >= 15 || !String(JSON.stringify((e as { logs?: string[] }).logs ?? [])).includes("NotExpired")) throw e;
      }
    }
    expect(await conn.getAccountInfo(stagedPda(csi.instructionId), "confirmed")).to.equal(null);
  });

  it("forwarder_only", async () => {
    const csi = mintCsi("forwarder-1");
    await expectError(submit(csi, signFor(csi), Keypair.generate()), "ForwarderOnly");
  });

  it("bad_signer_reverts", async () => {
    const csi = mintCsi("bad-signer-1");
    const rogue = "0x" + Buffer.from(Keypair.generate().secretKey.slice(0, 32)).toString("hex");
    await expectError(submit(csi, signFor(csi, rogue)), "SignerUnauthorized");
  });

  it("expired_reverts", async () => {
    const csi = mintCsi("expired-1", 1n, { createdAt: 1_000n, expiry: 1_001n });
    await expectError(submit(csi, signFor(csi)), "Expired");
  });

  it("rejects a CSI for another chain", async () => {
    const csi = mintCsi("chain-1", 1n, { chainId: 11155111n });
    await expectError(submit(csi, signFor(csi)), "ChainId");
  });

  it("rejects an instructionId that does not match content", async () => {
    const csi = mintCsi("tamper-1");
    const tampered = { ...csi, amount: 999_999n };
    await expectError(submit(tampered, signFor(tampered)), "InstructionId");
  });

  it("rejects high-s signatures", async () => {
    const csi = mintCsi("high-s-1");
    const sig = signFor(csi);
    const s = BigInt("0x" + sig.subarray(32, 64).toString("hex"));
    const highS = Buffer.from((SECP256K1_N - s).toString(16).padStart(64, "0"), "hex");
    const malleated = Buffer.concat([sig.subarray(0, 32), highS, Buffer.from([sig[64] === 27 ? 28 : 27])]);
    await expectError(submit(csi, malleated), "SigS");
  });

  it("settles even if the Executed PDA was pre-funded (griefing)", async () => {
    const csi = mintCsi("prefund-1", 7n);
    // Rent-exempt minimum for a 0-byte account (the runtime rejects non-exempt balances).
    const lamports = await conn.getMinimumBalanceForRentExemption(0);
    await provider.sendAndConfirm(
      new Transaction().add(
        SystemProgram.transfer({ fromPubkey: payer.publicKey, toPubkey: executedPda(csi.instructionId), lamports }),
      ),
    );
    await submit(csi, signFor(csi));
    expect(await balance(alice.publicKey)).to.equal(4_010n);
  });

  it("supports signer rotation (admin only)", async () => {
    const newKey = "0x" + "11".repeat(32);
    const newAddr = [...ethAddress(newKey)];
    const stranger = Keypair.generate();
    await expectError(
      program.methods.addSigner(newAddr).accountsPartial({ config, admin: stranger.publicKey }).signers([stranger]).rpc(),
      "AdminOnly",
    );

    await program.methods.addSigner(newAddr).accountsPartial({ config, admin: payer.publicKey }).rpc();
    const rotated = mintCsi("rotate-1", 1n);
    await submit(rotated, signFor(rotated, newKey));

    // Staged before removal, settled after: the removal is honored at settlement.
    const pending = mintCsi("rotate-pending", 1n);
    await stage(pending, signFor(pending, newKey));

    await program.methods.removeSigner(newAddr).accountsPartial({ config, admin: payer.publicKey }).rpc();
    await expectError(report(pending), "SignerUnauthorized");
    const after = mintCsi("rotate-2", 1n);
    await expectError(submit(after, signFor(after, newKey)), "SignerUnauthorized");
  });
});
