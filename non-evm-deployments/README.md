# Non-EVM Deployments

Settlement networks beyond EVM chains. Each implementation reuses the shared AWS layer
(ingestion, KMS signing, DynamoDB idempotency) and the CSI semantics, with a chain-native
receiver program and its own Chainlink CRE workflow.

| Network | Folder | Status |
|---------|--------|--------|
| Solana Devnet | [`solana/`](solana/) | Anchor program + CRE workflow |

The Ethereum Sepolia deployment at the repository root is unchanged.
