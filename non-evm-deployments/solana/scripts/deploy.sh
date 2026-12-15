#!/bin/bash
# Deploys the Solana Devnet settlement network alongside the existing EVM deployment.
# Prereq: root ./scripts/deploy.sh has run (AWS stack + KMS_SIGNER in root .env).
set -e

SOL_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ROOT_DIR="$(cd "$SOL_DIR/../.." && pwd)"
cd "$SOL_DIR"

for c in anchor solana node npm aws cdk; do
  command -v $c >/dev/null 2>&1 || { echo "$c is required"; exit 1; }
done

[ -f "$ROOT_DIR/.env" ] || { echo "Run ./scripts/deploy.sh at the repo root first"; exit 1; }
if [ ! -f .env ]; then
  cp .env-sample .env
  echo "Created $SOL_DIR/.env from .env-sample - review it and re-run"
  exit 1
fi
set -a; source "$ROOT_DIR/.env"; source .env; set +a
[ -n "$KMS_SIGNER" ] || { echo "KMS_SIGNER missing in root .env (run root deploy first)"; exit 1; }
SOLANA_KEYPAIR="${SOLANA_KEYPAIR/#\~/$HOME}"
REGION=${AWS_REGION:-us-east-1}

upsert_env() { # file key value
  grep -v "^$2=" "$1" > "$1.tmp" || true; mv "$1.tmp" "$1"; echo "$2=$3" >> "$1"
}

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

echo "=== Step 4/4: Configure Solana CRE workflow ==="
stack_output() {
  aws cloudformation describe-stacks --stack-name SettlementStack \
    --query "Stacks[0].Outputs[?OutputKey==\`$1\`].OutputValue" --output text --region $REGION
}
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
  "computeLimit": 400000,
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
