//go:build wasip1

// Solana Devnet port of cre/settlement-workflow (EVM). Same flow and status
// semantics: fetch PENDING CSIs for this chain, pre-check on-chain execution,
// submit via the keystone-forwarder, verify, and report back to AWS.
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"

	protos "github.com/smartcontractkit/chainlink-protos/cre/go/sdk"
	"github.com/smartcontractkit/cre-sdk-go/capabilities/blockchain/solana"
	"github.com/smartcontractkit/cre-sdk-go/capabilities/networking/http"
	"github.com/smartcontractkit/cre-sdk-go/capabilities/scheduler/cron"
	"github.com/smartcontractkit/cre-sdk-go/cre"
	"github.com/smartcontractkit/cre-sdk-go/cre/wasm"
)

// Config is loaded from config.staging.json / config.production.json.
type Config struct {
	Schedule           string `json:"schedule"`
	AwsApiBase         string `json:"awsApiBase"`
	ProgramId          string `json:"programId"`
	ForwarderState     string `json:"forwarderState"`
	ForwarderAuthority string `json:"forwarderAuthority"`
	TokenProgram       string `json:"tokenProgram"`
	ChainSelector      uint64 `json:"chainSelector"`
	ChainId            uint64 `json:"chainId"`
	ComputeLimit       uint32 `json:"computeLimit"`
	WorkflowRunId      string `json:"workflowRunId"`
	RpcMaxAttempts     int    `json:"rpcMaxAttempts"`
}

const defaultRpcMaxAttempts = 5

func (c *Config) rpcAttempts() int {
	if c.RpcMaxAttempts > 0 {
		return c.RpcMaxAttempts
	}
	return defaultRpcMaxAttempts
}

type PendingResponse struct {
	Pending []PendingItem `json:"pending"`
}

type PendingItem struct {
	Instruction Instruction `json:"instruction"`
	Signature   string      `json:"signature"`
}

type StatusConfig struct {
	AwsApiBase    string
	InstructionId string
	Status        string
	TxHash        string
	WorkflowRunId string
	ChainId       uint64
	Reason        string
}

type StatusPayload struct {
	Status        string `json:"status"`
	TxHash        string `json:"txHash"`
	WorkflowRunId string `json:"workflowRunId"`
	ChainId       uint64 `json:"chainId"`
	Reason        string `json:"reason"`
}

type StatusResponse struct {
	StatusCode uint32 `json:"statusCode" consensus_aggregation:"identical"`
}

type Result struct {
	Processed      int `json:"processed"`
	Succeeded      int `json:"succeeded"`
	Failed         int `json:"failed"`
	Deferred       int `json:"deferred"`
	AlreadySettled int `json:"alreadySettled"`
}

func InitWorkflow(config *Config, logger *slog.Logger, secretsProvider cre.SecretsProvider) (cre.Workflow[*Config], error) {
	return cre.Workflow[*Config]{
		cre.Handler(cron.Trigger(&cron.Config{Schedule: config.Schedule}), onCronTrigger),
	}, nil
}

func fetchPending(config *Config, logger *slog.Logger, sendRequester *http.SendRequester, apiKey string) (*PendingResponse, error) {
	req := &http.Request{
		Url:     fmt.Sprintf("%s/instructions/pending?chainId=%d", strings.TrimRight(config.AwsApiBase, "/"), config.ChainId),
		Method:  "GET",
		Headers: map[string]string{"X-API-Key": apiKey},
	}
	resp, err := sendRequester.SendRequest(req).Await()
	if err != nil {
		return nil, fmt.Errorf("pending request failed: %w", err)
	}
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("pending request status %d", resp.StatusCode)
	}
	var pending PendingResponse
	if err := json.Unmarshal(resp.Body, &pending); err != nil {
		return nil, fmt.Errorf("pending decode failed: %w", err)
	}
	return &pending, nil
}

func postStatus(config *StatusConfig, logger *slog.Logger, sendRequester *http.SendRequester, apiKey string) (*StatusResponse, error) {
	body, err := json.Marshal(StatusPayload{
		Status:        config.Status,
		TxHash:        config.TxHash,
		WorkflowRunId: config.WorkflowRunId,
		ChainId:       config.ChainId,
		Reason:        config.Reason,
	})
	if err != nil {
		return nil, fmt.Errorf("status marshal failed: %w", err)
	}
	req := &http.Request{
		Url:    strings.TrimRight(config.AwsApiBase, "/") + "/instructions/" + config.InstructionId + "/status",
		Method: "POST",
		Body:   body,
		Headers: map[string]string{
			"Content-Type": "application/json",
			"X-API-Key":    apiKey,
		},
	}
	resp, err := sendRequester.SendRequest(req).Await()
	if err != nil {
		return nil, fmt.Errorf("status request failed: %w", err)
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, fmt.Errorf("status request returned non-2xx: %d", resp.StatusCode)
	}
	return &StatusResponse{StatusCode: resp.StatusCode}, nil
}

func sendStatus(runtime cre.Runtime, client *http.Client, apiKey string, cfg *StatusConfig) error {
	_, err := http.SendRequest(cfg, runtime, client,
		func(statusCfg *StatusConfig, logger *slog.Logger, sendRequester *http.SendRequester) (*StatusResponse, error) {
			return postStatus(statusCfg, logger, sendRequester, apiKey)
		},
		cre.ConsensusIdenticalAggregation[*StatusResponse](),
	).Await()
	return err
}

func onCronTrigger(config *Config, runtime cre.Runtime, trigger *cron.Payload) (*Result, error) {
	logger := runtime.Logger()
	client := &http.Client{}

	if config.AwsApiBase == "" {
		return nil, fmt.Errorf("awsApiBase is required")
	}
	if config.ChainSelector == 0 || config.ChainId == 0 {
		return nil, fmt.Errorf("chainSelector and chainId are required")
	}
	var accts programAccounts
	for _, f := range []struct {
		raw string
		dst *Pubkey
		n   string
	}{
		{config.ProgramId, &accts.Program, "programId"},
		{config.ForwarderState, &accts.ForwarderState, "forwarderState"},
		{config.ForwarderAuthority, &accts.ForwarderAuthority, "forwarderAuthority"},
		{config.TokenProgram, &accts.TokenProgram, "tokenProgram"},
	} {
		pk, err := parsePubkey(f.raw)
		if err != nil {
			return nil, fmt.Errorf("invalid %s", f.n)
		}
		*f.dst = pk
	}

	secret, err := runtime.GetSecret(&protos.SecretRequest{Id: "AWS_API_KEY"}).Await()
	if err != nil {
		return nil, fmt.Errorf("failed to get AWS_API_KEY secret: %w", err)
	}
	apiKey := secret.Value
	if apiKey == "" {
		return nil, fmt.Errorf("AWS_API_KEY secret is empty")
	}

	pending, err := http.SendRequest(config, runtime, client,
		func(cfg *Config, logger *slog.Logger, sendRequester *http.SendRequester) (*PendingResponse, error) {
			return fetchPending(cfg, logger, sendRequester, apiKey)
		},
		cre.ConsensusIdenticalAggregation[*PendingResponse](),
	).Await()
	if err != nil {
		return nil, err
	}

	result := &Result{}
	if pending == nil || len(pending.Pending) == 0 {
		logger.Info("No pending Solana instructions")
		return result, nil
	}
	logger.Info("Found pending Solana instructions", "count", len(pending.Pending))

	solClient := &solana.Client{ChainSelector: config.ChainSelector}
	attempts := config.rpcAttempts()
	computeLimit := config.ComputeLimit
	if computeLimit == 0 {
		computeLimit = 300_000
	}

	for _, item := range pending.Pending {
		result.Processed++
		in := item.Instruction
		status := func(s, txHash, reason string) error {
			return sendStatus(runtime, client, apiKey, &StatusConfig{
				AwsApiBase:    config.AwsApiBase,
				InstructionId: in.InstructionId,
				Status:        s,
				TxHash:        txHash,
				WorkflowRunId: config.WorkflowRunId,
				ChainId:       in.ChainId,
				Reason:        reason,
			})
		}
		fail := func(txHash, reason string) {
			if err := status("FAILED", txHash, reason); err != nil {
				logger.Error("Failed to report FAILED status", "instructionId", in.InstructionId, "error", err)
			}
			result.Failed++
		}
		confirmed := func(txHash, reason string, counter *int) {
			if err := status("CONFIRMED", txHash, reason); err != nil {
				logger.Error("Failed to report CONFIRMED status", "instructionId", in.InstructionId, "error", err)
				result.Deferred++
				return
			}
			*counter++
		}

		logger.Info("Processing instruction", "instructionId", in.InstructionId, "intent", in.Intent, "amount", in.Amount)

		if in.ChainId != config.ChainId {
			fail("", "UNSUPPORTED_CHAIN")
			continue
		}
		csi, err := toSolanaCsi(in)
		if err != nil {
			fail("", err.Error())
			continue
		}
		executed := executedPDA(accts.Program, csi.InstructionId)
		staged := stagedPDA(accts.Program, csi.InstructionId)

		// Idempotency guard (same as EVM executed() pre-check).
		already, err := readExecutedWithRetry(runtime, logger, attempts, solClient, executed, accts.Program)
		if err != nil {
			logger.Warn("Pre-submit executed check failed; deferring", "instructionId", in.InstructionId, "error", err)
			result.Deferred++
			continue
		}
		if already {
			confirmed("", "ALREADY_EXECUTED_ONCHAIN", &result.AlreadySettled)
			continue
		}

		// The CSI must be staged on-chain by the AWS Lambda; the report carries only its ID.
		isStaged, err := withRetry(logger, "staged account", attempts, func() (bool, error) {
			return readProgramOwned(runtime, solClient, staged, accts.Program)
		})
		if err != nil {
			logger.Warn("Staged check failed; deferring", "instructionId", in.InstructionId, "error", err)
			result.Deferred++
			continue
		}
		if !isStaged {
			if uint64(runtime.Now().Unix()) > csi.Expiry {
				fail("", "EXPIRED_UNSTAGED")
			} else {
				logger.Warn("Instruction not staged yet; deferring", "instructionId", in.InstructionId)
				result.Deferred++
			}
			continue
		}

		metas := remainingAccounts(accts, csi)
		report, err := runtime.GenerateReport(&cre.ReportRequest{
			EncodedPayload: encodeForwarderReport(accountsHash(metas), csi.InstructionId[:]),
			EncoderName:    "solana",
			SigningAlgo:    "ecdsa",
			HashingAlgo:    "keccak256",
		}).Await()
		if err != nil {
			fail("", err.Error())
			continue
		}

		sdkMetas := make([]*solana.AccountMeta, len(metas))
		for i, m := range metas {
			sdkMetas[i] = &solana.AccountMeta{PublicKey: append([]byte{}, m.Key[:]...), IsWritable: m.Writable}
		}
		resp, err := solClient.WriteReport(runtime, &solana.WriteCreReportRequest{
			RemainingAccounts: sdkMetas,
			Receiver:          accts.Program[:],
			ComputeConfig:     &solana.ComputeConfig{ComputeLimit: computeLimit},
			Report:            report,
		}).Await()
		if err != nil {
			// Tx may have been broadcast; the next run's pre-check resolves it.
			logger.Warn("WriteReport failed (possibly transient); deferring", "instructionId", in.InstructionId, "error", err)
			result.Deferred++
			continue
		}
		txHash := ""
		if len(resp.GetTxSignature()) > 0 {
			txHash = base58Encode(resp.GetTxSignature())
		}
		logger.Info("WriteReport reply", "instructionId", in.InstructionId, "txHash", txHash,
			"txStatus", resp.GetTxStatus().String(), "errorMessage", strings.TrimSpace(resp.GetErrorMessage()))

		if failed, reason := writeReportFailed(resp); failed {
			// Solana has no try/catch: a receiver error fails the whole tx.
			// It may be a duplicate (another tx settled first) — check state
			// before reporting FAILED so we don't overwrite a CONFIRMED.
			settled, readErr := readExecutedWithRetry(runtime, logger, attempts, solClient, executed, accts.Program)
			switch {
			case readErr != nil:
				logger.Warn("Tx failed but executed check failed; deferring", "instructionId", in.InstructionId, "error", readErr)
				result.Deferred++
			case settled || isAlreadyExecutedFailure(reason):
				logger.Warn("Duplicate submission failed; already settled", "instructionId", in.InstructionId, "duplicateTxHash", txHash)
				confirmed("", "ALREADY_EXECUTED_ONCHAIN", &result.AlreadySettled)
			case resp.GetTxStatus() == solana.TxStatus_TX_STATUS_ABORTED:
				// Dropped / not executed (e.g. blockhash expired): retry next run.
				logger.Warn("Tx aborted; deferring", "instructionId", in.InstructionId, "reason", reason)
				result.Deferred++
			default:
				fail(txHash, reason)
			}
			continue
		}

		// Confirm the Executed PDA is visible; if not, the outcome is unknown → defer.
		if _, err := withRetry(logger, "executed visible", attempts, func() (bool, error) {
			ok, err := readProgramOwned(runtime, solClient, executed, accts.Program)
			if err == nil && !ok {
				err = fmt.Errorf("executed account not visible yet")
			}
			return ok, err
		}); err != nil {
			logger.Warn("On-chain verification inconclusive; deferring", "instructionId", in.InstructionId, "txHash", txHash, "error", err)
			result.Deferred++
			continue
		}

		logger.Info("Settlement executed on Solana", "instructionId", in.InstructionId, "txHash", txHash)
		confirmed(txHash, "", &result.Succeeded)
	}
	return result, nil
}

func writeReportFailed(resp *solana.WriteReportReply) (bool, string) {
	if resp == nil {
		return true, "missing write report reply"
	}
	errMsg := strings.TrimSpace(resp.GetErrorMessage())
	if resp.GetTxStatus() != solana.TxStatus_TX_STATUS_SUCCESS {
		if errMsg == "" {
			errMsg = fmt.Sprintf("tx status %s", resp.GetTxStatus().String())
		}
		return true, errMsg
	}
	if resp.ReceiverContractExecutionStatus != nil &&
		resp.GetReceiverContractExecutionStatus() == solana.ReceiverContractExecutionStatus_RECEIVER_CONTRACT_EXECUTION_STATUS_REVERTED {
		if errMsg == "" {
			errMsg = "RECEIVER_REVERTED"
		}
		return true, errMsg
	}
	if errMsg != "" {
		return true, errMsg
	}
	return false, ""
}

// readExecuted reports whether the Executed PDA exists and is owned by the
// program (a pre-funded, system-owned PDA does not count as executed).
// readProgramOwned reports whether account exists and is owned by program
// (an Executed PDA => settled; a Staged PDA => ready to settle).
func readProgramOwned(runtime cre.Runtime, client *solana.Client, account, program Pubkey) (bool, error) {
	reply, err := client.GetAccountInfoWithOpts(runtime, &solana.GetAccountInfoWithOptsRequest{
		Account: account[:],
		Opts: &solana.GetAccountInfoOpts{
			Encoding:   solana.EncodingType_ENCODING_TYPE_BASE64,
			Commitment: solana.CommitmentType_COMMITMENT_TYPE_CONFIRMED,
		},
	}).Await()
	if isAccountNotFound(err) {
		return false, nil
	}
	if err != nil {
		return false, fmt.Errorf("GetAccountInfo: %w", err)
	}
	if reply == nil || reply.Value == nil {
		return false, nil
	}
	return bytes.Equal(reply.Value.Owner, program[:]), nil
}

func readExecutedWithRetry(runtime cre.Runtime, logger *slog.Logger, attempts int, client *solana.Client, executed, program Pubkey) (bool, error) {
	return withRetry(logger, "executed account", attempts, func() (bool, error) {
		return readProgramOwned(runtime, client, executed, program)
	})
}

// withRetry runs fn up to attempts times, returning the first success.
func withRetry[T any](logger *slog.Logger, op string, attempts int, fn func() (T, error)) (T, error) {
	var zero T
	var lastErr error
	for i := 1; i <= attempts; i++ {
		v, err := fn()
		if err == nil {
			return v, nil
		}
		lastErr = err
		logger.Warn("RPC call failed, retrying", "op", op, "attempt", i, "maxAttempts", attempts, "error", err)
	}
	return zero, fmt.Errorf("%s failed after %d attempts: %w", op, attempts, lastErr)
}

func main() {
	wasm.NewRunner(cre.ParseJSON[Config]).Run(InitWorkflow)
}
