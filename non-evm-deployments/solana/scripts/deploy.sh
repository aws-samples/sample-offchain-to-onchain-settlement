#!/bin/bash
# Deploys the Solana Devnet settlement network. Works on its own or alongside the EVM
# deployment (root ./scripts/deploy.sh), in either order. Existing EVM settings in the
# root .env (SETTLEMENT_CONSUMER, CHAIN_ID, ...) are always passed through unchanged.
set -e

SOL_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ROOT_DIR="$(cd "$SOL_DIR/../.." && pwd)"
cd "$SOL_DIR"

for c in anchor solana node npm aws cdk python3; do
  command -v $c >/dev/null 2>&1 || { echo "$c is required"; exit 1; }
done

# Solana-only: create the root .env from its sample with PRIVATE_KEY blank, so a later
# root ./scripts/deploy.sh still stops and asks for the Ethereum deployer key.
if [ ! -f "$ROOT_DIR/.env" ]; then
  sed 's/^PRIVATE_KEY=.*/PRIVATE_KEY=/' "$ROOT_DIR/.env-sample" > "$ROOT_DIR/.env"
  chmod 600 "$ROOT_DIR/.env"
  echo "Created root .env (Ethereum settings unset; Solana-only deployment)"
fi
if [ ! -f .env ]; then
  cp .env-sample .env
  echo "Created $SOL_DIR/.env from .env-sample - review it and re-run"
  exit 1
fi
set -a; source "$ROOT_DIR/.env"; source .env; set +a
SOLANA_KEYPAIR="${SOLANA_KEYPAIR/#\~/$HOME}"
REGION=${AWS_REGION:-us-east-1}

upsert_env() { # file key value (rewrites in place so file permissions are kept)
  grep -v "^$2=" "$1" > "$1.tmp" || true; cat "$1.tmp" > "$1"; rm -f "$1.tmp"; echo "$2=$3" >> "$1"
}
stack_output() {
  aws cloudformation describe-stacks --stack-name SettlementStack \
    --query "Stacks[0].Outputs[?OutputKey==\`$1\`].OutputValue" --output text --region $REGION
}

# KMS_SIGNER (the CSI signer the program will trust) comes from the AWS stack. If the root
# deploy hasn't run, deploy the stack first, exactly as the root script's step 1 does.
if [ -z "$KMS_SIGNER" ]; then
  echo "=== Step 0/4: AWS stack + KMS signer address ==="
  if ! aws cloudformation describe-stacks --stack-name SettlementStack --region $REGION >/dev/null 2>&1; then
    (cd "$ROOT_DIR/infra" && pip install -q -r requirements.txt && { cdk bootstrap --quiet 2>/dev/null || true; } && \
      cdk deploy \
        -c verifyingContract=${SETTLEMENT_CONSUMER:-0x0000000000000000000000000000000000000000} \
        -c chainId=${CHAIN_ID:-11155111} \
        -c solanaChainId=${SOLANA_CHAIN_ID:-} -c solanaProgramId=${SOLANA_PROGRAM_ID:-} \
        --require-approval never)
  fi
  pip install -q -r "$ROOT_DIR/aws/requirements.txt"
  KMS_SIGNER=$(cd "$ROOT_DIR" && PYTHONPATH=. python3 scripts/kms_signer_address.py \
    --key-id "$(stack_output KmsKeyId)" --region $REGION)
  export KMS_SIGNER; upsert_env "$ROOT_DIR/.env" KMS_SIGNER "$KMS_SIGNER"
  echo "KMS_SIGNER=$KMS_SIGNER"
fi

echo "=== Step 1/4: Build + deploy Anchor program to devnet ==="
npm ci --no-audit --no-fund
anchor build
anchor keys sync   # align declare_id!/Anchor.toml with target/deploy/settlement-keypair.json
# keys sync may update only one [programs.*] section; pin all of them to the keypair.
PROGRAM_ID=$(solana-keygen pubkey target/deploy/settlement-keypair.json)
sed -i.bak "s/^settlement = \".*\"/settlement = \"$PROGRAM_ID\"/" Anchor.toml && rm -f Anchor.toml.bak
anchor build
anchor deploy --provider.cluster "$SOLANA_RPC_URL" --provider.wallet "$SOLANA_KEYPAIR"

echo "=== Step 2/4: Initialize config, vault, Token-2022 mint, token accounts ==="
SOLANA_KEYPAIR="$SOLANA_KEYPAIR" npx ts-node scripts/initialize.ts
set -a; source .deploy-output.env; set +a
upsert_env .env SOLANA_MINT "$SOLANA_MINT"
upsert_env "$ROOT_DIR/.env" SOLANA_CHAIN_ID "$SOLANA_CHAIN_ID"
upsert_env "$ROOT_DIR/.env" SOLANA_PROGRAM_ID "$SOLANA_PROGRAM_ID"

echo "=== Step 3/4: Enable Solana signing in the AWS stack (EVM settings preserved) ==="
cd "$ROOT_DIR/infra"
cdk deploy \
  -c verifyingContract=${SETTLEMENT_CONSUMER:-0x0000000000000000000000000000000000000000} \
  -c chainId=${CHAIN_ID:-11155111} \
  -c solanaChainId=$SOLANA_CHAIN_ID -c solanaProgramId=$SOLANA_PROGRAM_ID \
  --require-approval never
cd "$SOL_DIR"

# Fund the KMS Ed25519 fee payer the Lambda uses for `stage` txs (fees + Staged rent).
STAGER_KEY_ID=$(stack_output SolanaStagerKeyId)
STAGER_PUBKEY_B64=$(aws kms get-public-key --key-id "$STAGER_KEY_ID" --query PublicKey --output text --region $REGION)
SOLANA_STAGER_ADDRESS=$(node -e 'const {PublicKey}=require("@solana/web3.js");console.log(new PublicKey(Buffer.from(process.argv[1],"base64").subarray(-32)).toBase58())' "$STAGER_PUBKEY_B64")
STAGER_BALANCE=$(solana balance "$SOLANA_STAGER_ADDRESS" --url "$SOLANA_RPC_URL" | awk '{print $1}')
if awk "BEGIN{exit !($STAGER_BALANCE < ${STAGER_FUNDING_SOL:-0.2})}"; then
  solana transfer --allow-unfunded-recipient --url "$SOLANA_RPC_URL" --keypair "$SOLANA_KEYPAIR" \
    "$SOLANA_STAGER_ADDRESS" "${STAGER_FUNDING_SOL:-0.2}"
fi
upsert_env .deploy-output.env SOLANA_STAGER_ADDRESS "$SOLANA_STAGER_ADDRESS"

echo "=== Step 4/4: Configure Solana CRE workflow ==="
API_BASE=$(stack_output ApiBaseUrl)
API_KEY_ID=$(stack_output ApiKeyId)
AWS_API_KEY=$(aws apigateway get-api-key --api-key $API_KEY_ID --include-value --query 'value' --output text --region $REGION)

cat > cre/.env << ENVEOF
AWS_API_KEY_VALUE=$AWS_API_KEY
CRE_SOLANA_PRIVATE_KEY=$CRE_SOLANA_PRIVATE_KEY
# Required by the CRE CLI settings loader even for Solana-only workflows; unused here.
CRE_ETH_PRIVATE_KEY=0000000000000000000000000000000000000000000000000000000000000001
ENVEOF

cat > cre/project.yaml << YAMLEOF
staging-settings:
  rpcs:
    - chain-name: solana-devnet
      url: $SOLANA_RPC_URL

production-settings:
  rpcs:
    - chain-name: solana-devnet
      url: $SOLANA_RPC_URL
YAMLEOF

for TARGET in staging production; do
cat > cre/settlement-workflow/config.$TARGET.json << JSONEOF
{
  "schedule": "*/30 * * * * *",
  "awsApiBase": "$API_BASE",
  "programId": "$SOLANA_PROGRAM_ID",
  "forwarderState": "$SOLANA_FORWARDER_STATE",
  "forwarderAuthority": "$SOLANA_FORWARDER_AUTHORITY",
  "tokenProgram": "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
  "chainSelector": $SOLANA_CHAIN_SELECTOR,
  "chainId": $SOLANA_CHAIN_ID,
  "computeLimit": 300000,
  "workflowRunId": "solana-$TARGET",
  "rpcMaxAttempts": 5
}
JSONEOF
done
(cd cre && go mod download)

echo ""
echo "=== Solana deployment complete ==="
cat .deploy-output.env
echo "API_BASE=$API_BASE"
echo "Simulate: cd $SOL_DIR/cre && cre workflow simulate settlement-workflow --target staging-settings"
