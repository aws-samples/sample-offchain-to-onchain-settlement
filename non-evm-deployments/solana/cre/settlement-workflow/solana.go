package main

// Pure helpers (no build tag) so they are unit-testable natively:
// base58, PDA/ATA derivation, Borsh report encoding, forwarder account hash.

import (
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"math/big"
	"strings"

	"filippo.io/edwards25519"
)

const (
	intentMintOnly    = "MINT_ONLY"
	intentBurnAndMint = "BURN_AND_MINT"
	intentBurnOnly    = "BURN_ONLY"

	systemProgramB58          = "11111111111111111111111111111111"
	associatedTokenProgramB58 = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
)

type Pubkey [32]byte

const b58Alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

func base58Encode(b []byte) string {
	n := new(big.Int).SetBytes(b)
	mod, base := new(big.Int), big.NewInt(58)
	var out []byte
	for n.Sign() > 0 {
		n.DivMod(n, base, mod)
		out = append(out, b58Alphabet[mod.Int64()])
	}
	for _, c := range b {
		if c != 0 {
			break
		}
		out = append(out, '1')
	}
	for i, j := 0, len(out)-1; i < j; i, j = i+1, j-1 {
		out[i], out[j] = out[j], out[i]
	}
	return string(out)
}

func base58Decode(s string) ([]byte, error) {
	if s == "" {
		return nil, errors.New("empty base58")
	}
	n, base := new(big.Int), big.NewInt(58)
	for _, c := range s {
		idx := strings.IndexRune(b58Alphabet, c)
		if idx < 0 {
			return nil, errors.New("invalid base58")
		}
		n.Mul(n, base).Add(n, big.NewInt(int64(idx)))
	}
	body := n.Bytes()
	pad := len(s) - len(strings.TrimLeft(s, "1"))
	return append(make([]byte, pad), body...), nil
}

func parsePubkey(s string) (Pubkey, error) {
	var pk Pubkey
	raw, err := base58Decode(s)
	if err != nil || len(raw) != 32 {
		return pk, fmt.Errorf("invalid pubkey %q", s)
	}
	copy(pk[:], raw)
	return pk, nil
}

func mustPubkey(s string) Pubkey {
	pk, err := parsePubkey(s)
	if err != nil {
		panic(err)
	}
	return pk
}

func (p Pubkey) String() string { return base58Encode(p[:]) }

// findProgramAddress mirrors solana_program::pubkey::Pubkey::find_program_address.
func findProgramAddress(seeds [][]byte, program Pubkey) (Pubkey, uint8, error) {
	for bump := 255; bump >= 0; bump-- {
		h := sha256.New()
		for _, s := range seeds {
			h.Write(s)
		}
		h.Write([]byte{byte(bump)})
		h.Write(program[:])
		h.Write([]byte("ProgramDerivedAddress"))
		var candidate Pubkey
		copy(candidate[:], h.Sum(nil))
		if _, err := new(edwards25519.Point).SetBytes(candidate[:]); err != nil {
			return candidate, uint8(bump), nil // off-curve => valid PDA
		}
	}
	return Pubkey{}, 0, errors.New("no viable bump")
}

func mustPDA(program Pubkey, seeds ...[]byte) Pubkey {
	pda, _, err := findProgramAddress(seeds, program)
	if err != nil {
		panic(err)
	}
	return pda
}

func associatedTokenAddress(owner, mint, tokenProgram Pubkey) Pubkey {
	return mustPDA(mustPubkey(associatedTokenProgramB58), owner[:], tokenProgram[:], mint[:])
}

// SolanaCsi matches `SolanaCsi` in programs/settlement/src/lib.rs (Borsh order).
type SolanaCsi struct {
	InstructionId [32]byte
	MessageDigest [32]byte
	Asset         Pubkey
	Amount        uint64
	FromParty     Pubkey
	ToParty       Pubkey
	ValueTime     uint64
	CreatedAt     uint64
	Expiry        uint64
	Intent        uint8
	ChainId       uint64
	Nonce         [32]byte
}

// Instruction matches the CSI JSON returned by GET /instructions/pending for Solana.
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

func decodeHex(raw string, size int, field string) ([]byte, error) {
	data, err := hex.DecodeString(strings.TrimPrefix(raw, "0x"))
	if err != nil || len(data) != size {
		return nil, fmt.Errorf("invalid %s", field)
	}
	return data, nil
}

func toSolanaCsi(in Instruction) (SolanaCsi, error) {
	var c SolanaCsi
	for _, f := range []struct {
		raw  string
		dst  []byte
		name string
	}{
		{in.InstructionId, c.InstructionId[:], "instructionId"},
		{in.MessageDigest, c.MessageDigest[:], "messageDigest"},
		{in.Nonce, c.Nonce[:], "nonce"},
	} {
		b, err := decodeHex(f.raw, 32, f.name)
		if err != nil {
			return c, err
		}
		copy(f.dst, b)
	}
	var err error
	if c.Asset, err = parsePubkey(in.Asset); err != nil {
		return c, fmt.Errorf("invalid asset")
	}
	if c.FromParty, err = parsePubkey(in.FromParty); err != nil {
		return c, fmt.Errorf("invalid fromParty")
	}
	if c.ToParty, err = parsePubkey(in.ToParty); err != nil {
		return c, fmt.Errorf("invalid toParty")
	}
	amount, ok := new(big.Int).SetString(in.Amount, 10)
	if !ok || !amount.IsUint64() {
		return c, fmt.Errorf("invalid amount")
	}
	c.Amount = amount.Uint64()
	if c.Intent, err = parseIntent(in.Intent); err != nil {
		return c, err
	}
	c.ValueTime, c.CreatedAt, c.Expiry, c.ChainId = in.ValueTime, in.CreatedAt, in.Expiry, in.ChainId
	return c, nil
}

// encodeSettlementReport is the Borsh encoding of `SettlementReport{instruction, signature: [u8;65]}`,
// i.e. the `stage` arguments the AWS Lambda puts on-chain. The workflow itself only
// sends the instruction ID; this is kept to pin cross-language parsing in tests.
func encodeSettlementReport(c SolanaCsi, signatureHex string) ([]byte, error) {
	sig, err := decodeHex(signatureHex, 65, "signature")
	if err != nil {
		return nil, err
	}
	u64 := func(v uint64) []byte { return binary.LittleEndian.AppendUint64(nil, v) }
	var out []byte
	out = append(out, c.InstructionId[:]...)
	out = append(out, c.MessageDigest[:]...)
	out = append(out, c.Asset[:]...)
	out = append(out, u64(c.Amount)...)
	out = append(out, c.FromParty[:]...)
	out = append(out, c.ToParty[:]...)
	out = append(out, u64(c.ValueTime)...)
	out = append(out, u64(c.CreatedAt)...)
	out = append(out, u64(c.Expiry)...)
	out = append(out, c.Intent)
	out = append(out, u64(c.ChainId)...)
	out = append(out, c.Nonce[:]...)
	out = append(out, sig...)
	return out, nil
}

type accountMeta struct {
	Key      Pubkey
	Writable bool
}

// accountsHash = sha256(concat of all remaining-account keys), verified by the forwarder.
func accountsHash(metas []accountMeta) [32]byte {
	buf := make([]byte, 0, 32*len(metas))
	for _, m := range metas {
		buf = append(buf, m.Key[:]...)
	}
	return sha256.Sum256(buf)
}

// encodeForwarderReport is Borsh `ForwarderReport{account_hash: [u8;32], payload: Vec<u8>}`.
func encodeForwarderReport(hash [32]byte, payload []byte) []byte {
	out := append([]byte{}, hash[:]...)
	out = binary.LittleEndian.AppendUint32(out, uint32(len(payload)))
	return append(out, payload...)
}

type programAccounts struct {
	Program            Pubkey
	ForwarderState     Pubkey
	ForwarderAuthority Pubkey
	TokenProgram       Pubkey
}

func executedPDA(program Pubkey, instructionId [32]byte) Pubkey {
	return mustPDA(program, []byte("executed"), instructionId[:])
}

func stagedPDA(program Pubkey, instructionId [32]byte) Pubkey {
	return mustPDA(program, []byte("staged"), instructionId[:])
}

// remainingAccounts builds the keystone-forwarder account list:
// [forwarderState, forwarderAuthority, ...OnReport accounts from `config` on].
// Order must match `OnReport` in programs/settlement/src/lib.rs.
func remainingAccounts(p programAccounts, c SolanaCsi) []accountMeta {
	optional := func(needed bool, owner Pubkey) accountMeta {
		if !needed {
			return accountMeta{Key: p.Program} // Anchor convention for `None`
		}
		return accountMeta{Key: associatedTokenAddress(owner, c.Asset, p.TokenProgram), Writable: true}
	}
	return []accountMeta{
		{Key: p.ForwarderState, Writable: true},
		{Key: p.ForwarderAuthority},
		{Key: mustPDA(p.Program, []byte("config"))},
		{Key: stagedPDA(p.Program, c.InstructionId), Writable: true},
		{Key: executedPDA(p.Program, c.InstructionId), Writable: true},
		{Key: mustPDA(p.Program, []byte("vault")), Writable: true},
		{Key: c.Asset, Writable: true},
		{Key: mustPDA(p.Program, []byte("authority"))},
		optional(c.Intent != 0, c.FromParty),
		optional(c.Intent != 2, c.ToParty),
		{Key: p.TokenProgram},
		{Key: mustPubkey(systemProgramB58)},
	}
}

// isAccountNotFound reports whether a CRE Solana GetAccountInfo error means the
// account does not exist (the capability returns an error, not an empty value).
func isAccountNotFound(err error) bool {
	return err != nil && strings.Contains(strings.ToLower(err.Error()), "not found")
}

// alreadyExecutedErrorCode is SettlementError::AlreadyExecuted (Anchor 6000 + index 8).
const alreadyExecutedErrorCode = 6008

// isAlreadyExecutedFailure reports whether a failed tx reverted with ALREADY_EXECUTED,
// i.e. another tx settled the instruction first (duplicate, not a failure).
func isAlreadyExecutedFailure(reason string) bool {
	r := strings.ToLower(reason)
	return strings.Contains(r, "alreadyexecuted") || strings.Contains(r, "already_executed") ||
		strings.Contains(r, fmt.Sprintf("0x%x", alreadyExecutedErrorCode)) ||
		strings.Contains(r, fmt.Sprintf("custom program error: %d", alreadyExecutedErrorCode)) ||
		strings.Contains(r, fmt.Sprintf(`"custom":%d`, alreadyExecutedErrorCode))
}
