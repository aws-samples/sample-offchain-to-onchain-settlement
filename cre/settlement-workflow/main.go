//go:build wasip1

package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log/slog"
	"math/big"
	"strings"

	"github.com/ethereum/go-ethereum/accounts/abi"
	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/crypto"
	protos "github.com/smartcontractkit/chainlink-protos/cre/go/sdk"
	"github.com/smartcontractkit/chainlink-protos/cre/go/values/pb"
	"github.com/smartcontractkit/cre-sdk-go/capabilities/blockchain/evm"
	"github.com/smartcontractkit/cre-sdk-go/capabilities/networking/http"
	"github.com/smartcontractkit/cre-sdk-go/capabilities/scheduler/cron"
	"github.com/smartcontractkit/cre-sdk-go/cre"
	"github.com/smartcontractkit/cre-sdk-go/cre/wasm"
)

const (
	intentMintOnly    = "MINT_ONLY"
	intentBurnAndMint = "BURN_AND_MINT"
	intentBurnOnly    = "BURN_ONLY"
)

// Config is loaded from config.staging.json / config.production.json.
type Config struct {
	Schedule        string `json:"schedule"`
	AwsApiBase      string `json:"awsApiBase"`
	ReceiverAddress string `json:"receiverAddress"`
	ChainSelector   uint64 `json:"chainSelector"`
	ChainId         uint64 `json:"chainId"`
	GasLimit        uint64 `json:"gasLimit"`
	WorkflowRunId   string `json:"workflowRunId"`
	// RpcMaxAttempts bounds retries of read-only EVM RPC calls (receipt
	// lookups, executed() reads). Load-balanced RPC endpoints can route
	// consecutive calls to backends at different heights, so a call made
	// right after a write may transiently miss the tx. Defaults to 5.
	RpcMaxAttempts int `json:"rpcMaxAttempts"`
}

const defaultRpcMaxAttempts = 5

func (c *Config) rpcAttempts() int {
	if c.RpcMaxAttempts > 0 {
		return c.RpcMaxAttempts
	}
	return defaultRpcMaxAttempts
}

// PendingResponse matches GET /instructions/pending.
type PendingResponse struct {
	Pending []PendingItem `json:"pending"`
}

type PendingItem struct {
	Instruction Instruction `json:"instruction"`
	Signature   string      `json:"signature"`
}

type Instruction struct {
	InstructionId string `json:"instructionId"`
	MessageDigest string `json:"messageDigest"`
	Asset         string `json:"asset"`
	Amount        string `json:"amount"`
	FromParty     string `json:"fromParty"`
	ToParty       string `json:"toParty"`
	ValueTime     uint64 `json:"valueTime"`
	CreatedAt     uint64 `json:"createdAt"`
	Expiry        uint64 `json:"expiry"`
	Intent        string `json:"intent"`
	ChainId       uint64 `json:"chainId"`
	Nonce         string `json:"nonce"`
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

type CanonicalSettlementInstruction struct {
	InstructionId [32]byte
	MessageDigest [32]byte
	Asset         common.Address
	Amount        *big.Int
	FromParty     common.Address
	ToParty       common.Address
	ValueTime     uint64
	CreatedAt     uint64
	Expiry        uint64
	Intent        uint8
	ChainId       *big.Int
	Nonce         [32]byte
}

type SettlementReport struct {
	Instruction CanonicalSettlementInstruction
	Signature   []byte
}

type Result struct {
	Processed int `json:"processed"`
	Succeeded int `json:"succeeded"`
	Failed    int `json:"failed"`
	// Deferred instructions hit transient RPC errors with an ambiguous
	// outcome; they are left PENDING so the next cron run retries them.
	Deferred int `json:"deferred"`
	// AlreadySettled instructions were found executed on-chain by another
	// tx (an earlier run, or an overlapping execution's duplicate). Succeeded
	// counts only instructions settled by this execution's own tx.
	AlreadySettled int `json:"alreadySettled"`
}

func InitWorkflow(config *Config, logger *slog.Logger, secretsProvider cre.SecretsProvider) (cre.Workflow[*Config], error) {
	return cre.Workflow[*Config]{
		cre.Handler(
			cron.Trigger(&cron.Config{Schedule: config.Schedule}),
			onCronTrigger,
		),
	}, nil
}

func fetchPending(config *Config, logger *slog.Logger, sendRequester *http.SendRequester, apiKey string) (*PendingResponse, error) {
	url := strings.TrimRight(config.AwsApiBase, "/") + "/instructions/pending"
	if config.ChainId != 0 {
		// Only fetch this chain's instructions so other networks' (e.g. Solana)
		// pending items are not marked FAILED/UNSUPPORTED_CHAIN here.
		url += fmt.Sprintf("?chainId=%d", config.ChainId)
	}
	req := &http.Request{
		Url:    url,
		Method: "GET",
		Headers: map[string]string{
			"X-API-Key": apiKey,
		},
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

func onCronTrigger(config *Config, runtime cre.Runtime, trigger *cron.Payload) (*Result, error) {
	logger := runtime.Logger()
	client := &http.Client{}

	logger.Info("CRE Settlement Workflow started",
		"awsApiBase", config.AwsApiBase,
		"receiver", config.ReceiverAddress,
		"chainId", config.ChainId)

	if config.AwsApiBase == "" {
		return nil, fmt.Errorf("awsApiBase is required")
	}
	if !common.IsHexAddress(config.ReceiverAddress) {
		return nil, fmt.Errorf("invalid receiverAddress")
	}
	if config.ChainSelector == 0 {
		return nil, fmt.Errorf("chainSelector is required")
	}

	// Get API key from secrets
	secretReq := &protos.SecretRequest{
		Id: "AWS_API_KEY",
	}
	secret, err := runtime.GetSecret(secretReq).Await()
	if err != nil {
		return nil, fmt.Errorf("failed to get AWS_API_KEY secret: %w", err)
	}
	apiKey := secret.Value
	if apiKey == "" {
		return nil, fmt.Errorf("AWS_API_KEY secret is empty")
	}

	logger.Info("Fetching pending instructions from AWS...")
	pendingPromise := http.SendRequest(config, runtime, client,
		func(cfg *Config, logger *slog.Logger, sendRequester *http.SendRequester) (*PendingResponse, error) {
			return fetchPending(cfg, logger, sendRequester, apiKey)
		},
		cre.ConsensusIdenticalAggregation[*PendingResponse](),
	)
	pending, err := pendingPromise.Await()
	if err != nil {
		return nil, err
	}

	result := &Result{}
	if pending == nil || len(pending.Pending) == 0 {
		logger.Info("No pending instructions")
		return result, nil
	}

	logger.Info("Found pending instructions", "count", len(pending.Pending))

	evmClient := &evm.Client{ChainSelector: config.ChainSelector}
	receiver := common.HexToAddress(config.ReceiverAddress)
	var gasConfig *evm.GasConfig
	if config.GasLimit > 0 {
		gasConfig = &evm.GasConfig{GasLimit: config.GasLimit}
	}
	rpcAttempts := config.rpcAttempts()

	for _, item := range pending.Pending {
		result.Processed++
		instruction := item.Instruction

		logger.Info("Processing instruction",
			"instructionId", instruction.InstructionId,
			"intent", instruction.Intent,
			"amount", instruction.Amount,
			"from", instruction.FromParty,
			"to", instruction.ToParty,
			"asset", instruction.Asset)

		if config.ChainId != 0 && instruction.ChainId != config.ChainId {
			logger.Info("Skipping unsupported chain", "chainId", instruction.ChainId)
			if err := sendStatus(runtime, client, apiKey, &StatusConfig{
				AwsApiBase:    config.AwsApiBase,
				InstructionId: instruction.InstructionId,
				Status:        "FAILED",
				WorkflowRunId: config.WorkflowRunId,
				ChainId:       instruction.ChainId,
				Reason:        "UNSUPPORTED_CHAIN",
			}); err != nil {
				logger.Error("Failed to report FAILED status", "instructionId", instruction.InstructionId, "error", err)
			}
			result.Failed++
			continue
		}

		csi, err := toCSI(instruction)
		if err != nil {
			logger.Error("Invalid CSI", "error", err)
			if statusErr := sendStatus(runtime, client, apiKey, &StatusConfig{
				AwsApiBase:    config.AwsApiBase,
				InstructionId: instruction.InstructionId,
				Status:        "FAILED",
				WorkflowRunId: config.WorkflowRunId,
				ChainId:       instruction.ChainId,
				Reason:        err.Error(),
			}); statusErr != nil {
				logger.Error("Failed to report FAILED status", "instructionId", instruction.InstructionId, "error", statusErr)
			}
			result.Failed++
			continue
		}

		logger.Info("Encoding settlement report...")
		reportBytes, err := encodeReport(csi, item.Signature)
		if err != nil {
			logger.Error("Encode report failed", "error", err)
			if statusErr := sendStatus(runtime, client, apiKey, &StatusConfig{
				AwsApiBase:    config.AwsApiBase,
				InstructionId: instruction.InstructionId,
				Status:        "FAILED",
				WorkflowRunId: config.WorkflowRunId,
				ChainId:       instruction.ChainId,
				Reason:        err.Error(),
			}); statusErr != nil {
				logger.Error("Failed to report FAILED status", "instructionId", instruction.InstructionId, "error", statusErr)
			}
			result.Failed++
			continue
		}

		// Idempotency guard: a previous run may have landed the tx but failed
		// to observe it (e.g. receipt lookup hit a lagging RPC backend). Check
		// on-chain state before submitting again so we don't produce a
		// spurious ALREADY_EXECUTED revert / FAILED status.
		alreadyExecuted, err := readExecutedWithRetry(runtime, logger, rpcAttempts, evmClient, receiver, csi.InstructionId)
		if err != nil {
			logger.Warn("Pre-submit executed() check failed; deferring to next run",
				"instructionId", instruction.InstructionId, "error", err)
			result.Deferred++
			continue
		}
		if alreadyExecuted {
			logger.Info("Instruction already executed on-chain; reporting CONFIRMED",
				"instructionId", instruction.InstructionId)
			if err := sendStatus(runtime, client, apiKey, &StatusConfig{
				AwsApiBase:    config.AwsApiBase,
				InstructionId: instruction.InstructionId,
				Status:        "CONFIRMED",
				WorkflowRunId: config.WorkflowRunId,
				ChainId:       instruction.ChainId,
				Reason:        "ALREADY_EXECUTED_ONCHAIN",
			}); err != nil {
				logger.Error("Failed to report CONFIRMED status", "instructionId", instruction.InstructionId, "error", err)
				result.Deferred++
				continue
			}
			result.AlreadySettled++
			continue
		}

		logger.Info("Generating DON report...")
		reportPromise := runtime.GenerateReport(&cre.ReportRequest{
			EncodedPayload: reportBytes,
			EncoderName:    "evm",
			SigningAlgo:    "ecdsa",
			HashingAlgo:    "keccak256",
		})
		report, err := reportPromise.Await()
		if err != nil {
			logger.Error("Report generation failed", "error", err)
			if statusErr := sendStatus(runtime, client, apiKey, &StatusConfig{
				AwsApiBase:    config.AwsApiBase,
				InstructionId: instruction.InstructionId,
				Status:        "FAILED",
				WorkflowRunId: config.WorkflowRunId,
				ChainId:       instruction.ChainId,
				Reason:        err.Error(),
			}); statusErr != nil {
				logger.Error("Failed to report FAILED status", "instructionId", instruction.InstructionId, "error", statusErr)
			}
			result.Failed++
			continue
		}

		logger.Info("Submitting to blockchain...",
			"receiver", config.ReceiverAddress,
			"gasLimit", config.GasLimit)

		writePromise := evmClient.WriteReport(runtime, &evm.WriteCreReportRequest{
			Receiver:  receiver.Bytes(),
			Report:    report,
			GasConfig: gasConfig,
		})
		resp, err := writePromise.Await()
		if err != nil {
			// WriteReport is not retried in-run: the tx may have been
			// broadcast even though the reply was lost. Leave the
			// instruction PENDING; the next run's executed() pre-check
			// either confirms it or resubmits. The contract's
			// ALREADY_EXECUTED / EXPIRED guards bound any resubmission.
			logger.Warn("Write report failed (possibly transient RPC); deferring to next run",
				"instructionId", instruction.InstructionId, "error", err)
			result.Deferred++
			continue
		}

		txHash := fmt.Sprintf("0x%x", resp.TxHash)
		logger.Info("WriteReport reply",
			"instructionId", instruction.InstructionId,
			"txHash", txHash,
			"txStatus", resp.GetTxStatus().String(),
			"receiverStatusSet", resp.ReceiverContractExecutionStatus != nil,
			"receiverStatus", resp.GetReceiverContractExecutionStatus().String(),
			"errorMessage", strings.TrimSpace(resp.GetErrorMessage()))

		if txFailed, failureReason := writeReportFailed(resp); txFailed {
			logger.Error("Transaction failed",
				"txHash", txHash,
				"status", resp.TxStatus,
				"error", failureReason)
			if statusErr := sendStatus(runtime, client, apiKey, &StatusConfig{
				AwsApiBase:    config.AwsApiBase,
				InstructionId: instruction.InstructionId,
				Status:        "FAILED",
				WorkflowRunId: config.WorkflowRunId,
				ChainId:       instruction.ChainId,
				TxHash:        txHash,
				Reason:        failureReason,
			}); statusErr != nil {
				logger.Error("Failed to report FAILED status", "instructionId", instruction.InstructionId, "error", statusErr)
			}
			result.Failed++
			continue
		}

		// Verify on-chain that the settlement was actually executed.
		// The KeystoneForwarder wraps onReport in try/catch, so the tx
		// always succeeds even when the inner call reverts. We must read
		// the executed(instructionId) mapping to confirm.
		executedOnChain, receiptBlock, verifyErr := checkExecuted(runtime, logger, rpcAttempts, evmClient, receiver, csi.InstructionId, resp.TxHash)
		if verifyErr != nil {
			// Outcome unknown (RPC never returned the receipt or state).
			// Don't mark FAILED — the tx may have succeeded. Leave PENDING
			// so the next run's executed() pre-check resolves it.
			logger.Warn("On-chain verification inconclusive; deferring to next run",
				"instructionId", instruction.InstructionId, "txHash", txHash, "error", verifyErr)
			result.Deferred++
			continue
		}
		if !executedOnChain {
			// A revert may just mean another tx already settled this
			// instruction (e.g. an overlapping cron run submitted it too →
			// ALREADY_EXECUTED). Check state before reporting FAILED, or we
			// can overwrite the winning run's CONFIRMED status.
			//
			// Read at the receipt's block, not "latest": behind a load
			// balancer a "latest" read can hit a node that hasn't imported
			// that block yet and wrongly return false (e.g. when the winning
			// tx landed earlier in the same block). A node can only answer
			// for this block once it has it; otherwise it errors and we retry.
			settled, readErr := readExecutedAtWithRetry(runtime, logger, rpcAttempts, evmClient, receiver, csi.InstructionId, receiptBlock)
			if readErr != nil {
				logger.Warn("Receiver reverted but executed() check failed; deferring to next run",
					"instructionId", instruction.InstructionId, "txHash", txHash, "error", readErr)
				result.Deferred++
				continue
			}
			if settled {
				// Post CONFIRMED ourselves: the execution whose tx won may have
				// been canceled before it could report (seen in simulation
				// when the next cron tick cancels the previous run). Omit
				// txHash — ours is the reverted duplicate, not the settling
				// tx. If the winner already reported, its txHash is kept in
				// the audit table.
				logger.Warn("Duplicate submission reverted; instruction already settled by another tx",
					"instructionId", instruction.InstructionId, "duplicateTxHash", txHash)
				if err := sendStatus(runtime, client, apiKey, &StatusConfig{
					AwsApiBase:    config.AwsApiBase,
					InstructionId: instruction.InstructionId,
					Status:        "CONFIRMED",
					WorkflowRunId: config.WorkflowRunId,
					ChainId:       instruction.ChainId,
					Reason:        "ALREADY_EXECUTED_ONCHAIN",
				}); err != nil {
					logger.Error("Failed to report CONFIRMED status", "instructionId", instruction.InstructionId, "error", err)
					result.Deferred++
					continue
				}
				result.AlreadySettled++
				continue
			}
			logger.Error("Settlement reverted on-chain (forwarder caught revert)",
				"txHash", txHash,
				"instructionId", instruction.InstructionId)
			if statusErr := sendStatus(runtime, client, apiKey, &StatusConfig{
				AwsApiBase:    config.AwsApiBase,
				InstructionId: instruction.InstructionId,
				Status:        "FAILED",
				WorkflowRunId: config.WorkflowRunId,
				ChainId:       instruction.ChainId,
				TxHash:        txHash,
				Reason:        "RECEIVER_REVERTED",
			}); statusErr != nil {
				logger.Error("Failed to report FAILED status", "instructionId", instruction.InstructionId, "error", statusErr)
			}
			result.Failed++
			continue
		}

		logger.Info("Settlement executed on-chain",
			"txHash", txHash,
			"instructionId", instruction.InstructionId,
			"intent", instruction.Intent,
			"amount", instruction.Amount)

		if err := sendStatus(runtime, client, apiKey, &StatusConfig{
			AwsApiBase:    config.AwsApiBase,
			InstructionId: instruction.InstructionId,
			Status:        "CONFIRMED",
			WorkflowRunId: config.WorkflowRunId,
			ChainId:       instruction.ChainId,
			TxHash:        txHash,
		}); err != nil {
			logger.Error("Failed to report CONFIRMED status", "instructionId", instruction.InstructionId, "error", err)
			result.Deferred++
			continue
		}
		result.Succeeded++
	}

	return result, nil
}

func writeReportFailed(resp *evm.WriteReportReply) (bool, string) {
	if resp == nil {
		return true, "missing write report reply"
	}

	errMsg := strings.TrimSpace(resp.GetErrorMessage())
	txStatus := resp.GetTxStatus()
	receiverStatusSet := resp.ReceiverContractExecutionStatus != nil
	receiverStatus := resp.GetReceiverContractExecutionStatus()

	if txStatus != evm.TxStatus_TX_STATUS_SUCCESS {
		if errMsg == "" {
			errMsg = fmt.Sprintf("tx status %s", txStatus.String())
		}
		return true, errMsg
	}

	if !receiverStatusSet {
		if errMsg == "" {
			errMsg = "receiver contract execution status missing"
		}
		return true, errMsg
	}

	if receiverStatus == evm.ReceiverContractExecutionStatus_RECEIVER_CONTRACT_EXECUTION_STATUS_REVERTED {
		if errMsg == "" {
			errMsg = fmt.Sprintf("receiver execution status %s", receiverStatus.String())
		}
		return true, errMsg
	}

	if errMsg != "" {
		// ErrorMessage is optional, but when present it should be treated as a failed write
		// unless explicitly known to be informational.
		return true, errMsg
	}

	return false, ""
}

// checkExecuted reports whether our tx settled the instruction. When the
// receipt was found, it also returns the receipt's block number so callers
// can read state at exactly that block.
func checkExecuted(runtime cre.Runtime, logger *slog.Logger, attempts int, evmClient *evm.Client, receiver common.Address, instructionId [32]byte, txHash []byte) (bool, *pb.BigInt, error) {
	// Check the transaction receipt for a SettlementExecuted event
	// matching our instructionId. This avoids read-after-write timing
	// issues that occur when querying contract state immediately after
	// the tx is mined.
	//
	// Behind a load balancer the receipt lookup can hit a backend that
	// hasn't imported the block yet (error or nil receipt), so retry it.
	// If it never shows up, fall back to reading executed(instructionId).
	receipt, err := withRetry(logger, "GetTransactionReceipt", attempts, func() (*evm.Receipt, error) {
		resp, err := evmClient.GetTransactionReceipt(runtime, &evm.GetTransactionReceiptRequest{
			Hash: txHash,
		}).Await()
		if err != nil {
			return nil, err
		}
		if resp == nil || resp.Receipt == nil {
			return nil, fmt.Errorf("receipt not found yet")
		}
		return resp.Receipt, nil
	})
	if err != nil {
		logger.Warn("Receipt unavailable, falling back to executed() read", "error", err)
		settled, readErr := readExecutedWithRetry(runtime, logger, attempts, evmClient, receiver, instructionId)
		if readErr != nil {
			return false, nil, readErr
		}
		if !settled {
			// The receipt not being visible means the node is behind our
			// tx, so a false executed() read from that same stale view
			// proves nothing. Treat as unknown; the caller defers and the
			// next run's pre-submit check resolves it.
			return false, nil, fmt.Errorf("receipt not found and executed() still false; outcome unknown")
		}
		return true, nil, nil
	}
	return receiptShowsExecuted(receipt, receiver, instructionId), receipt.BlockNumber, nil
}

func receiptShowsExecuted(receipt *evm.Receipt, receiver common.Address, instructionId [32]byte) bool {
	settlementExecutedTopic := crypto.Keccak256([]byte("SettlementExecuted(bytes32,bytes32,address,address,address,uint256,uint8)"))

	receiverBytes := receiver.Bytes()
	// The KeystoneForwarder wraps onReport in try/catch, so the outer tx
	// always succeeds. If the inner call reverts, no events from the
	// SettlementConsumer are emitted (reverts undo events).
	//
	// Strategy: Look for the SettlementExecuted event from the receiver.
	// If topics are populated (deployed DON), match normally.
	// If topics are empty (CRE simulation limitation), fall back to
	// checking if any log from the receiver address exists — it only
	// emits on success.

	foundReceiverLog := false
	for _, log := range receipt.Logs {
		// Primary check: full topic matching (works in deployed DON)
		if len(log.Topics) >= 2 &&
			bytes.Equal(log.Address, receiverBytes) &&
			bytes.Equal(log.Topics[0], settlementExecutedTopic) &&
			bytes.Equal(log.Topics[1], instructionId[:]) {
			return true
		}
		// Fallback: if topics are empty (simulation), the presence of any
		// log from the receiver contract means _settle() ran to completion
		// and emitted SettlementExecuted. If onReport reverted, no logs
		// from the receiver would exist in the receipt.
		if len(log.Topics) == 0 && bytes.Equal(log.Address, receiverBytes) {
			foundReceiverLog = true
		}
	}
	return foundReceiverLog
}

func sendStatus(runtime cre.Runtime, client *http.Client, apiKey string, cfg *StatusConfig) error {
	statusPromise := http.SendRequest(cfg, runtime, client,
		func(statusCfg *StatusConfig, logger *slog.Logger, sendRequester *http.SendRequester) (*StatusResponse, error) {
			return postStatus(statusCfg, logger, sendRequester, apiKey)
		},
		cre.ConsensusIdenticalAggregation[*StatusResponse](),
	)
	_, err := statusPromise.Await()
	return err
}

func toCSI(instruction Instruction) (CanonicalSettlementInstruction, error) {
	instructionId, err := decodeBytes32(instruction.InstructionId)
	if err != nil {
		return CanonicalSettlementInstruction{}, err
	}
	messageDigest, err := decodeBytes32(instruction.MessageDigest)
	if err != nil {
		return CanonicalSettlementInstruction{}, err
	}
	asset, err := decodeAddress(instruction.Asset)
	if err != nil {
		return CanonicalSettlementInstruction{}, err
	}
	fromParty, err := decodeAddress(instruction.FromParty)
	if err != nil {
		return CanonicalSettlementInstruction{}, err
	}
	toParty, err := decodeAddress(instruction.ToParty)
	if err != nil {
		return CanonicalSettlementInstruction{}, err
	}
	amount, ok := new(big.Int).SetString(instruction.Amount, 10)
	if !ok {
		return CanonicalSettlementInstruction{}, fmt.Errorf("invalid amount")
	}
	intent, err := parseIntent(instruction.Intent)
	if err != nil {
		return CanonicalSettlementInstruction{}, err
	}
	chainId := new(big.Int).SetUint64(instruction.ChainId)
	nonce, err := decodeBytes32(instruction.Nonce)
	if err != nil {
		return CanonicalSettlementInstruction{}, err
	}

	return CanonicalSettlementInstruction{
		InstructionId: instructionId,
		MessageDigest: messageDigest,
		Asset:         asset,
		Amount:        amount,
		FromParty:     fromParty,
		ToParty:       toParty,
		ValueTime:     instruction.ValueTime,
		CreatedAt:     instruction.CreatedAt,
		Expiry:        instruction.Expiry,
		Intent:        intent,
		ChainId:       chainId,
		Nonce:         nonce,
	}, nil
}

// withRetry runs fn up to attempts times, returning the first success.
// No sleep between attempts: each capability call is a fresh round-trip
// through the DON, and against a load-balanced RPC a retry usually lands on
// a different (or caught-up) backend.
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

var executedSelector = crypto.Keccak256([]byte("executed(bytes32)"))[:4]

// readExecuted reads SettlementConsumer.executed(instructionId) at
// blockNumber (nil = latest block).
func readExecuted(runtime cre.Runtime, evmClient *evm.Client, receiver common.Address, instructionId [32]byte, blockNumber *pb.BigInt) (bool, error) {
	data := make([]byte, 0, 36)
	data = append(data, executedSelector...)
	data = append(data, instructionId[:]...)
	reply, err := evmClient.CallContract(runtime, &evm.CallContractRequest{
		Call:        &evm.CallMsg{To: receiver.Bytes(), Data: data},
		BlockNumber: blockNumber,
	}).Await()
	if err != nil {
		return false, fmt.Errorf("CallContract executed(): %w", err)
	}
	// Empty data is what a lagging/misrouted node returns for a contract it
	// doesn't know about yet; treat as transient so it gets retried.
	if reply == nil || len(reply.Data) != 32 {
		return false, fmt.Errorf("unexpected executed() return length %d", len(reply.GetData()))
	}
	return new(big.Int).SetBytes(reply.Data).Sign() != 0, nil
}

func readExecutedWithRetry(runtime cre.Runtime, logger *slog.Logger, attempts int, evmClient *evm.Client, receiver common.Address, instructionId [32]byte) (bool, error) {
	return readExecutedAtWithRetry(runtime, logger, attempts, evmClient, receiver, instructionId, nil)
}

func readExecutedAtWithRetry(runtime cre.Runtime, logger *slog.Logger, attempts int, evmClient *evm.Client, receiver common.Address, instructionId [32]byte, blockNumber *pb.BigInt) (bool, error) {
	return withRetry(logger, "executed()", attempts, func() (bool, error) {
		return readExecuted(runtime, evmClient, receiver, instructionId, blockNumber)
	})
}

func parseIntent(intent string) (uint8, error) {
	switch intent {
	case intentMintOnly:
		return 0, nil
	case intentBurnAndMint:
		return 1, nil
	case intentBurnOnly:
		return 2, nil
	default:
		return 0, fmt.Errorf("invalid intent")
	}
}

func decodeAddress(raw string) (common.Address, error) {
	if !common.IsHexAddress(raw) {
		return common.Address{}, fmt.Errorf("invalid address")
	}
	return common.HexToAddress(raw), nil
}

func decodeBytes32(raw string) ([32]byte, error) {
	var out [32]byte
	data, err := hexutil.Decode(raw)
	if err != nil {
		return out, fmt.Errorf("invalid bytes32")
	}
	if len(data) != 32 {
		return out, fmt.Errorf("invalid bytes32 length")
	}
	copy(out[:], data)
	return out, nil
}

func decodeSignature(raw string) ([]byte, error) {
	data, err := hexutil.Decode(raw)
	if err != nil {
		return nil, fmt.Errorf("invalid signature")
	}
	if len(data) != 65 {
		return nil, fmt.Errorf("invalid signature length")
	}
	return data, nil
}

func encodeReport(csi CanonicalSettlementInstruction, signatureHex string) ([]byte, error) {
	signature, err := decodeSignature(signatureHex)
	if err != nil {
		return nil, err
	}

	csiComponents := []abi.ArgumentMarshaling{
		{Name: "instructionId", Type: "bytes32"},
		{Name: "messageDigest", Type: "bytes32"},
		{Name: "asset", Type: "address"},
		{Name: "amount", Type: "uint256"},
		{Name: "fromParty", Type: "address"},
		{Name: "toParty", Type: "address"},
		{Name: "valueTime", Type: "uint64"},
		{Name: "createdAt", Type: "uint64"},
		{Name: "expiry", Type: "uint64"},
		{Name: "intent", Type: "uint8"},
		{Name: "chainId", Type: "uint256"},
		{Name: "nonce", Type: "bytes32"},
	}
	_, err = abi.NewType("tuple", "", csiComponents)
	if err != nil {
		return nil, fmt.Errorf("csi tuple type: %w", err)
	}
	reportType, err := abi.NewType("tuple", "", []abi.ArgumentMarshaling{
		{Name: "instruction", Type: "tuple", Components: csiComponents},
		{Name: "signature", Type: "bytes"},
	})
	if err != nil {
		return nil, fmt.Errorf("report tuple type: %w", err)
	}
	args := abi.Arguments{{Name: "report", Type: reportType}}
	encoded, err := args.Pack(SettlementReport{
		Instruction: csi,
		Signature:   signature,
	})
	if err != nil {
		return nil, fmt.Errorf("report pack: %w", err)
	}
	return encoded, nil
}

func main() {
	wasm.NewRunner(cre.ParseJSON[Config]).Run(InitWorkflow)
}
