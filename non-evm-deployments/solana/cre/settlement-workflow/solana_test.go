package main

import (
	"encoding/hex"
	"errors"
	"encoding/json"
	"os"
	"strconv"
	"testing"
)

type fixture struct {
	ProgramId   string `json:"programId"`
	Signature   string `json:"signature"`
	BorshReport string `json:"borshReport"`
	Csi         struct {
		Instruction
		ChainId string `json:"chainId"`
	} `json:"csi"`
}

func loadFixture(t *testing.T) fixture {
	t.Helper()
	raw, err := os.ReadFile("../../tests/fixtures/signed_csi.json")
	if err != nil {
		t.Fatal(err)
	}
	var f fixture
	if err := json.Unmarshal(raw, &f); err != nil {
		t.Fatal(err)
	}
	if f.Csi.Instruction.ChainId, err = strconv.ParseUint(f.Csi.ChainId, 10, 64); err != nil {
		t.Fatal(err)
	}
	return f
}

// Borsh bytes must equal what the AWS-side Python and the Rust program use.
func TestBorshMatchesFixture(t *testing.T) {
	f := loadFixture(t)
	csi, err := toSolanaCsi(f.Csi.Instruction)
	if err != nil {
		t.Fatal(err)
	}
	got, err := encodeSettlementReport(csi, f.Signature)
	if err != nil {
		t.Fatal(err)
	}
	if "0x"+hex.EncodeToString(got) != f.BorshReport {
		t.Fatalf("borsh mismatch\n got 0x%x\nwant %s", got, f.BorshReport)
	}
}

func TestBase58RoundTrip(t *testing.T) {
	for _, s := range []string{systemProgramB58, associatedTokenProgramB58, "DHZYTqZ45hvHcjxiw51Wsh44MACkiRfNaWHR5LmuUm3q"} {
		pk := mustPubkey(s)
		if pk.String() != s {
			t.Fatalf("roundtrip %s -> %s", s, pk.String())
		}
	}
	if mustPubkey(systemProgramB58) != (Pubkey{}) {
		t.Fatal("system program must be zero pubkey")
	}
}

// Vectors computed with @solana/web3.js + @solana/spl-token.
func TestPDAVectors(t *testing.T) {
	owner := mustPubkey("9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM")
	mint := mustPubkey("EPjFWdd5AufqSSqeM2qJxdxJLWHMbTzv9f4fB3wsEhp3")
	tokenProgram := mustPubkey("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
	if got := associatedTokenAddress(owner, mint, tokenProgram).String(); got != "8WVDaiFHnLWCJuNMhmv9cXHTFgNvZLpjiwqmfEFjDBjW" {
		t.Fatalf("ATA mismatch: %s", got)
	}
	program := mustPubkey("DHZYTqZ45hvHcjxiw51Wsh44MACkiRfNaWHR5LmuUm3q")
	if got := mustPDA(program, []byte("config")).String(); got != "5Nr6ncTL5KPnBP9U7sK7CFCXvbsZ4A8rxQbWCCCBrepG" {
		t.Fatalf("config PDA mismatch: %s", got)
	}
	var id [32]byte
	b, _ := hex.DecodeString("744eeee80f915d86a63a6a8f40a7abbc795e59f4a1c9903af52d91fbe949982b")
	copy(id[:], b)
	if got := executedPDA(program, id).String(); got != "ASVK32bikHeSJYC17o6oSmjnqaZDbyBajb9fUD75CFXW" {
		t.Fatalf("executed PDA mismatch: %s", got)
	}
}

func TestRemainingAccountsLayout(t *testing.T) {
	f := loadFixture(t)
	csi, _ := toSolanaCsi(f.Csi.Instruction)
	p := programAccounts{
		Program:            mustPubkey(f.ProgramId),
		ForwarderState:     mustPubkey("4LTksEDzHp7X2keAjU8kumFHtydEDkX2td43xx9w8B3G"),
		ForwarderAuthority: mustPubkey("8ZEN5t3E3Nkmu2WuwHcGf2DJV34KTSYw6rLWmJ3C4j5Y"),
		TokenProgram:       mustPubkey("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"),
	}
	metas := remainingAccounts(p, csi) // BURN_AND_MINT: both token accounts present
	if len(metas) != 12 || !metas[0].Writable || metas[1].Writable || !metas[3].Writable || !metas[4].Writable {
		t.Fatalf("unexpected layout: %+v", metas)
	}
	if metas[3].Key != stagedPDA(p.Program, csi.InstructionId) {
		t.Fatal("staged PDA must follow config")
	}
	if metas[8].Key == p.Program || metas[9].Key == p.Program {
		t.Fatal("BURN_AND_MINT must pass both token accounts")
	}
	csi.Intent = 0 // MINT_ONLY: from placeholder
	if m := remainingAccounts(p, csi); m[8].Key != p.Program || m[8].Writable {
		t.Fatal("MINT_ONLY must use program id placeholder for from_token")
	}
	h1, h2 := accountsHash(metas), accountsHash(remainingAccounts(p, csi))
	if h1 == h2 {
		t.Fatal("account hash must depend on accounts")
	}
	fr := encodeForwarderReport(h1, []byte{1, 2, 3})
	if len(fr) != 32+4+3 || fr[32] != 3 || fr[33] != 0 {
		t.Fatalf("bad forwarder report encoding %x", fr)
	}
}

func TestErrorClassification(t *testing.T) {
	if !isAccountNotFound(errors.New("GetAccountInfo executed: Public:System:Unavailable:solana GetAccountInfo: not found")) {
		t.Fatal("CRE not-found error must mean account missing")
	}
	if isAccountNotFound(errors.New("rpc timeout")) || isAccountNotFound(nil) {
		t.Fatal("other errors are transient, not missing")
	}
	for _, r := range []string{
		"Program failed: custom program error: 0x1778",
		`{"InstructionError":[2,{"Custom":6008}]}`,
		"Error Code: AlreadyExecuted",
	} {
		if !isAlreadyExecutedFailure(r) {
			t.Fatalf("expected ALREADY_EXECUTED: %s", r)
		}
	}
	if isAlreadyExecutedFailure("custom program error: 0x1779") || isAlreadyExecutedFailure("SignerUnauthorized") {
		t.Fatal("other errors must stay FAILED")
	}
}
