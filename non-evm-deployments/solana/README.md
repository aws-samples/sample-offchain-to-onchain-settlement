# Solana Devnet Settlement

This deploys the settlement system on **Solana Devnet**. It uses the same flow as the EVM
deployment (Ethereum Sepolia by default, or any EVM chain the contracts are deployed to):

1. AWS turns an off-chain message into a **Canonical Settlement Instruction (CSI)**.
2. AWS KMS signs it.
3. A Chainlink CRE workflow settles it on-chain by minting or burning tokens.

The settlement rules, intents, idempotency and security guarantees match
[`contracts/SettlementConsumer.sol`](../../contracts/SettlementConsumer.sol).

## What is shared and what is separate

| | Shared with the EVM deployment | Solana only |
|---|---|---|
| AWS stack | The same `SettlementStack`: API Gateway, Lambda, DynamoDB, S3 | — |
| KMS | The same secp256k1 key signs CSIs for both chains | An Ed25519 key that pays Solana transaction fees |
| On-chain | — | An Anchor program, an SPL (Token-2022) mint and token accounts |
| Chainlink CRE | — | Its own workflow in [`cre/`](cre/) (separate Go module) |
| Deploy | Reads the root `.env` | [`scripts/deploy.sh`](scripts/deploy.sh) |

The two networks don't interfere with each other:
- The Lambda routes each request by `chainId`.
- Each CRE workflow fetches only its own chain's instructions (`?chainId=`).
- Without the Solana settings, the AWS stack is exactly the EVM one.

They do share one backend, so an AWS stack change affects both.

## How a settlement works

1. **Submit.** A client calls `POST /messages` with `chainId=16423721717087811551` (Solana Devnet).
2. **Sign.** The Lambda builds the CSI and signs it with the KMS secp256k1 key, the same key
   used for Ethereum.
3. **Queue.** The API saves the instruction, puts its ID on an SQS queue and responds right away.
   It never waits on Solana.
4. **Stage.** A worker Lambda reads the queue and sends a `stage` transaction that stores the
   signed CSI on Solana. A KMS Ed25519 key signs and pays for it, so no private key exists
   anywhere. The program checks the KMS signature before storing anything. If staging fails (RPC
   down, empty stager wallet), SQS retries it. After 5 failures the message goes to a
   dead-letter queue and a CloudWatch alarm fires.
5. **Pick up.** On a schedule, the CRE workflow fetches pending Solana instructions from the API.
6. **Report.** For each staged instruction, CRE sends a report containing only the 32-byte
   `instructionId` to Chainlink's keystone-forwarder program.
7. **Settle.** The forwarder calls the program's `on_report`. It loads the staged CSI and
   re-runs every check. Then it mints or burns tokens, records the instruction as executed and
   deletes the staged copy.
8. **Confirm.** The workflow verifies the result on-chain and reports `CONFIRMED` (or `FAILED`)
   back to the API.

### Why stage first?

On Ethereum the whole CSI and its signature travel inside the CRE report. On Solana they don't
fit:

| Limit | Needed | Cap |
|---|---|---|
| CRE Solana report | 443 B | 265 B |
| Solana transaction | ~1,350 B | 1,232 B |

Staging puts the CSI on-chain first, so the report only has to carry its ID.

The trust model doesn't change:
- **Staging authorizes nothing.** Anyone may stage, because only a valid KMS signature is
  accepted, and staging moves no tokens.
- **Only CRE can settle.** Settlement happens only through the Chainlink forwarder.
- In short, the KMS signer decides *what* settles and the Chainlink DON decides *when*, exactly
  as on Ethereum.

## Quick start

### 1. Prerequisites

- AWS credentials and the AWS CDK CLI, plus Python 3. The Ethereum deployment is **not**
  required: you can deploy Solana on its own, or before or after Ethereum.
- Rust, the [Agave/Solana CLI](https://docs.anza.xyz/cli/install) and
  [Anchor 0.31.1](https://www.anchor-lang.com/docs/installation).
- Node.js 20+ and Go 1.25.3+.
- A devnet wallet with about 2.5 SOL (`solana airdrop 2 --url devnet`, or the
  [faucet](https://faucet.solana.com)). Deploying the program temporarily needs about 1 SOL more
  than it keeps.
- macOS only: if linking fails with `unknown architecture ... .tbd`, set `SDKROOT` to an SDK your
  linker supports, e.g. `export SDKROOT=/Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk`.

### 2. Deploy

```bash
cd non-evm-deployments/solana
cp .env-sample .env        # review the values; set CRE_SOLANA_PRIVATE_KEY for simulation
./scripts/deploy.sh
```

The script:

0. If the root `.env` has no `KMS_SIGNER` (Ethereum not deployed yet):
   - deploys the AWS stack, if it doesn't exist
   - derives `KMS_SIGNER` from the stack's KMS key and saves it
   - creates the root `.env` from `.env-sample` if it's missing, leaving `PRIVATE_KEY` blank so
     a later Ethereum deploy still asks for it
1. Builds the program and deploys it to devnet.
2. Initializes it with the KMS signer and the CRE forwarder.
3. Funds the rent vault and creates a Token-2022 mint.
4. Redeploys the AWS stack with Solana enabled (the EVM settings are kept). This also creates
   the Ed25519 stager key.
5. Funds the stager key's address with `STAGER_FUNDING_SOL`.
6. Writes the CRE workflow config (`cre/.env`, `cre/project.yaml`,
   `cre/settlement-workflow/config.*.json`).

It is safe to re-run. An existing config is kept, and the program is upgraded in place. If the
AWS stack was recreated, which creates a new KMS key, the re-run automatically authorizes the new
KMS signer. Older signers stay until you run `remove_signer`.

To add Ethereum later, set `PRIVATE_KEY` in the root `.env` and run the root
`./scripts/deploy.sh`. It reuses the same stack and keeps the Solana settings.

### 3. Send an instruction

Run this from `non-evm-deployments/solana`. It reads the mint, API key and API URL from the
deploy output and mints 1 token (6 decimals) to your deployer wallet. The stack's region is
fixed to `us-east-1` in `infra/app.py`.

```bash
set -a; source .env; source .deploy-output.env; source cre/.env; set +a
API_BASE=$(aws cloudformation describe-stacks --stack-name SettlementStack --region us-east-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`ApiBaseUrl`].OutputValue' --output text)
WALLET=$(solana address -k "${SOLANA_KEYPAIR/#\~/$HOME}")

curl -s -X POST "${API_BASE}messages" -H "x-api-key: $AWS_API_KEY_VALUE" -H "Content-Type: application/json" -d @- <<EOF
{
  "rawMessage": "hello solana $(date +%s)",
  "asset": "$SOLANA_MINT",
  "amount": "1000000",
  "fromParty": "11111111111111111111111111111111",
  "toParty": "$WALLET",
  "valueTime": $(date +%s),
  "intent": "MINT_ONLY",
  "chainId": 16423721717087811551
}
EOF
```

`toParty` can be any wallet, as on Ethereum. On Solana tokens live in a per-wallet *token
account*, and the stage worker creates the recipient's account if it doesn't exist yet. The
stager pays about 0.002 SOL rent the first time. For an unused party, use `1111…1111`, the
Solana equivalent of the zero address.

The response's `stage` field shows the staging status. The worker records later changes, which
you can see with `GET /instructions`:

| `stage` | Meaning |
|---|---|
| `QUEUED` | Accepted; the worker will stage it within seconds |
| `STAGED` | On-chain and ready for CRE (`stageTx` holds the transaction signature) |
| `SETTLED` | Already settled |
| `FAILED` | Couldn't be queued. POST the same message again to retry; it won't be duplicated. |

If the dead-letter queue (stack output `SolanaStageDLQUrl`) fills up, check the stager's SOL
balance and the RPC endpoint. Then re-POST the affected messages.

### 4. Settle it with CRE

```bash
cd non-evm-deployments/solana/cre
cre workflow simulate settlement-workflow --target staging-settings --broadcast
```

Without `--broadcast` it's a dry run. With it, it sends a real devnet transaction. You should see
`Settlement executed on Solana`, and the instruction becomes `CONFIRMED` in the API.

The default forwarder in `.env-sample` is CRE's **simulator mock forwarder**. Before a live
`cre workflow deploy`, point the program at Chainlink's solana-devnet DON forwarder with
`set_forwarder_authority`.

### 5. Clean up (optional)

- `solana program close <PROGRAM_ID> --bypass-warning` returns the program's rent (about 1 SOL)
  to your wallet.
- Anyone can call `close_expired` on a staged CSI that expired without settling. Its rent goes
  back to the vault.

## Reference

### EVM vs Solana

| Concern | EVM | Solana (Devnet) |
|---|---|---|
| Receiver | `SettlementConsumer.onReport` | `settlement::on_report`, called by the keystone-forwarder |
| Report payload | CSI + signature | 32-byte `instructionId` (CSI staged beforehand) |
| Forwarder check | `msg.sender == forwarder` | `forwarder_authority` signer == `config.forwarder_authority` |
| Signer allowlist | `KeyRegistry.isSigner` | `config.signers` (up to 8 KMS-derived 20-byte addresses) |
| Signature check | `ecrecover` over the EIP-712 digest | `secp256k1_recover` + keccak over an EIP-712-style digest |
| Replay protection | `executed[instructionId]` | an `Executed` account per `instructionId` |
| Chain binding | `chainId == block.chainid` | `chainId == config.chain_id`, plus the program ID in the domain |
| Asset / parties | ERC-20 address / wallet addresses | SPL mint / wallet public keys (base58) |
| Mint/burn rights | `Token.minter` = consumer | `authority` PDA = mint authority + Token-2022 permanent delegate |

### Checks

`stage` and `on_report` run the same checks, in the same order as `_settle`:

1. `CHAIN_ID`
2. `EXPIRED`
3. `EXPIRY_ORDER`
4. `ASSET_ZERO`
5. `ALREADY_EXECUTED`
6. `INTENT_INVALID`
7. `INSTRUCTION_ID`
8. `SIG_V` / `SIG_S` (low-s)
9. `SIGNER_UNAUTHORIZED`

Some consequences of running the checks again at settlement:
- A signer removed after staging can't settle.
- A re-delivered report fails with `ALREADY_EXECUTED`.
- A report for an ID that was never staged fails with `NOT_STAGED`.

### Program accounts

| Account | Seeds | Purpose |
|---|---|---|
| `Config` | `["config"]` | Admin, forwarder, chain ID, signer allowlist |
| `Staged` | `["staged", id]` | The signed CSI, waiting for settlement |
| `Executed` | `["executed", id]` | Exists = settled (replay protection) |
| `vault` | `["vault"]` | Pays rent for `Executed` (the forwarder provides no payer) |
| `authority` | `["authority"]` | Mint authority and burn delegate |

### Design notes

- **Chain ID.** Solana has no EVM chain ID. The CSI uses CRE's `solana-devnet` chain selector,
  `16423721717087811551`. The signature is also bound to the program ID, so it can't be replayed
  against another deployment.
- **Signed message.** `SolanaDomain(string name,string version,uint256 chainId,bytes32 programId)`
  and `SolanaSettlementInstruction(...)`, with `bytes32` public keys for `asset`, `fromParty` and
  `toParty`. `instructionId = keccak256("CSI_SOL_V1" || ...)`. The distinct prefix and type names
  keep Solana signatures separate from Ethereum ones. See
  [`aws/solana_csi.py`](../../aws/solana_csi.py).
- **Amounts.** SPL amounts are `u64`, and the API rejects anything larger.
- **Rent.**
  - The stager pays about 0.0011 SOL of rent per staged CSI (plus a 0.000005 SOL fee). Settlement moves that rent into the vault,
    which pays for `Executed` accounts.
  - Keep the vault and the stager funded (`VAULT_FUNDING_SOL`, `STAGER_FUNDING_SOL`). An empty
    stager makes staging fail, which triggers the DLQ alarm.
  - Pre-funding an `Executed` address with lamports can't block a settlement, because the program
    allocates and assigns that account instead of creating it.
- **Tokens.**
  - The program works with SPL Token and Token-2022.
  - The deploy script uses a Token-2022 mint with a permanent delegate. That way the program can
    burn from any holder, like the EVM `Token`. With classic SPL Token, holders must `approve` the
    `authority` PDA instead.
  - The program requires token accounts with `owner == party` and `mint == asset`. The stage
    worker creates the recipient's account when it's missing. An account being burned from
    already exists, because it holds the tokens.
- **Admin.**
  - Only the program's upgrade authority can initialize it, which prevents front-running.
  - After that, `admin` manages `add_signer`, `remove_signer`, `set_admin` and
    `set_forwarder_authority`.
- **Stage worker.**
  - Only the worker Lambda can sign with the Ed25519 key. The internet-facing API Lambda can
    only send to the queue.
  - The worker uses only the instruction ID from each message and loads the CSI from DynamoDB.
  - At most 2 workers run at once, to stay under public RPC rate limits.
  - The worker uses `SOLANA_RPC_URL`, which defaults to `https://api.devnet.solana.com`. Change it
    with the `solanaRpcUrl` CDK context.
  - Don't use a keyed RPC URL there, because Lambda environment variables are stored in
    plaintext.

### CRE workflow behavior

The workflow has its own `go.work`, so the Solana SDK doesn't affect the EVM workflow's
dependencies. Statuses follow the EVM workflow:

- **Already executed:** reported as `CONFIRMED` (`ALREADY_EXECUTED_ONCHAIN`) without submitting.
- **Not staged yet:** deferred to the next run. It becomes `FAILED` (`EXPIRED_UNSTAGED`) once
  expired.
- **Transaction failed:** re-checked on-chain. It's reported `CONFIRMED` if another transaction
  already settled it, otherwise `FAILED`.
- **Aborted transactions, inconclusive reads, lost replies:** deferred to the next run.

## Test

```bash
# From the repo root: AWS-side Python (CSI, staging, API)
PYTHONPATH=aws pytest -q tests/aws

# Anchor program: Rust unit tests + TypeScript tests on a local validator
cd non-evm-deployments/solana
npm ci
cargo test -p settlement
anchor build && anchor keys sync   # then make sure every [programs.*] entry in Anchor.toml has your program ID
anchor test

# CRE workflow: unit tests + wasm build
cd cre && go test ./... && GOOS=wasip1 GOARCH=wasm go build -o /tmp/solana.wasm ./settlement-workflow
```

The Anchor tests cover:
- all three intents
- forwarder-only and replay, including re-delivered reports and re-staging
- never-staged and double-staged IDs
- `close_expired`
- bad signer, expiry, wrong chain, a tampered `instructionId` and high-s signatures
- a pre-funded `Executed` account
- signer rotation, including removal between stage and settle

[`tests/fixtures/signed_csi.json`](tests/fixtures/signed_csi.json) is a test vector generated by
the AWS Python code
(`PYTHONPATH=aws python3 non-evm-deployments/solana/tests/fixtures/generate_fixture.py`). The
Python, Rust, TypeScript and Go tests all check against it.

## Layout

```
solana/
├── programs/settlement/src/lib.rs   # Anchor program
├── tests/settlement.ts              # Anchor tests (local validator)
├── tests/csi.ts                     # TypeScript CSI hashing / signing / encoding
├── tests/fixtures/                  # Cross-language test vector (generated by Python)
├── scripts/deploy.sh                # Devnet deploy + AWS / CRE wiring
├── scripts/initialize.ts            # Config, vault, mint, token accounts
└── cre/                             # Solana CRE workflow (own Go module + go.work)
```

AWS-side Solana code: [`aws/solana_csi.py`](../../aws/solana_csi.py) (CSI and hashing) and
[`aws/solana_stager.py`](../../aws/solana_stager.py) (the `stage` transaction).
