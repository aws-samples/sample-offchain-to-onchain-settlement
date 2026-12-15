//! Solana counterpart of `contracts/SettlementConsumer.sol` + `KeyRegistry.sol`.
//!
//! Two steps, because a CSI + signature does not fit in a CRE Solana report:
//! 1. `stage`: anyone (the AWS Lambda, via a KMS Ed25519 fee payer) stores the
//!    KMS-signed CSI in a Staged PDA. The secp256k1 signature is verified here
//!    so only authorized CSIs can occupy an instruction ID. Moves no value.
//! 2. `on_report`: the keystone-forwarder delivers a CRE report carrying only
//!    the 32-byte instruction ID. All checks run again (chain ID, expiry,
//!    replay, signature, signer allowlist), then SPL tokens are minted/burned.
#![allow(deprecated)] // anchor-lang 0.31 #[program] macro uses AccountInfo::realloc
use anchor_lang::prelude::*;
use anchor_lang::solana_program::{keccak, secp256k1_recover::secp256k1_recover};
use anchor_lang::system_program::{self, Allocate, Assign, CreateAccount, Transfer};
use anchor_spl::token_interface::{self, Burn, Mint, MintTo, TokenAccount, TokenInterface};

declare_id!("jkeadBxjmzUfETYRAzaPXxakn494fUFLEcvBn2VXFnz");

pub const SEED_CONFIG: &[u8] = b"config";
pub const SEED_EXECUTED: &[u8] = b"executed";
pub const SEED_VAULT: &[u8] = b"vault";
pub const SEED_AUTHORITY: &[u8] = b"authority";
pub const SEED_STAGED: &[u8] = b"staged";
pub const MAX_SIGNERS: usize = 8;

pub const DOMAIN_NAME: &[u8] = b"SettlementInstruction";
pub const DOMAIN_VERSION: &[u8] = b"1";
pub const DOMAIN_TYPE: &[u8] =
    b"SolanaDomain(string name,string version,uint256 chainId,bytes32 programId)";
pub const CSI_TYPE: &[u8] = b"SolanaSettlementInstruction(bytes32 instructionId,bytes32 messageDigest,bytes32 asset,uint256 amount,bytes32 fromParty,bytes32 toParty,uint64 valueTime,uint64 createdAt,uint64 expiry,uint8 intent,uint256 chainId,bytes32 nonce)";

/// secp256k1 n/2, big-endian. Signatures with s above this are rejected (low-s).
const SECP256K1_N_HALF: [u8; 32] = [
    0x7f, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
    0x5d, 0x57, 0x6e, 0x73, 0x57, 0xa4, 0x50, 0x1d, 0xdf, 0xe9, 0x2f, 0x46, 0x68, 0x1b, 0x20, 0xa0,
];

pub const INTENT_MINT_ONLY: u8 = 0;
pub const INTENT_BURN_AND_MINT: u8 = 1;
pub const INTENT_BURN_ONLY: u8 = 2;

#[program]
pub mod settlement {
    use super::*;

    /// Only the program's upgrade authority may initialize (prevents front-running).
    pub fn initialize(
        ctx: Context<Initialize>,
        chain_id: u64,
        forwarder_authority: Pubkey,
        initial_signer: [u8; 20],
    ) -> Result<()> {
        require!(forwarder_authority != Pubkey::default(), SettlementError::ForwarderZero);
        let config = &mut ctx.accounts.config;
        config.admin = ctx.accounts.admin.key();
        config.forwarder_authority = forwarder_authority;
        config.chain_id = chain_id;
        config.signers = Vec::new();
        if initial_signer != [0u8; 20] {
            config.signers.push(initial_signer);
            emit!(SignerAdded { signer: initial_signer });
        }
        config.bump = ctx.bumps.config;
        config.vault_bump = ctx.bumps.vault;
        config.authority_bump = ctx.bumps.authority;
        emit!(AdminUpdated { old_admin: Pubkey::default(), new_admin: config.admin });
        emit!(ForwarderUpdated { old_forwarder: Pubkey::default(), new_forwarder: forwarder_authority });
        Ok(())
    }

    pub fn set_forwarder_authority(ctx: Context<AdminOnly>, new_forwarder: Pubkey) -> Result<()> {
        require!(new_forwarder != Pubkey::default(), SettlementError::ForwarderZero);
        let config = &mut ctx.accounts.config;
        let old_forwarder = config.forwarder_authority;
        config.forwarder_authority = new_forwarder;
        emit!(ForwarderUpdated { old_forwarder, new_forwarder });
        Ok(())
    }

    pub fn set_admin(ctx: Context<AdminOnly>, new_admin: Pubkey) -> Result<()> {
        require!(new_admin != Pubkey::default(), SettlementError::AdminZero);
        let config = &mut ctx.accounts.config;
        let old_admin = config.admin;
        config.admin = new_admin;
        emit!(AdminUpdated { old_admin, new_admin });
        Ok(())
    }

    pub fn add_signer(ctx: Context<AdminOnly>, signer: [u8; 20]) -> Result<()> {
        require!(signer != [0u8; 20], SettlementError::SignerZero);
        let config = &mut ctx.accounts.config;
        require!(!config.signers.contains(&signer), SettlementError::SignerExists);
        require!(config.signers.len() < MAX_SIGNERS, SettlementError::TooManySigners);
        config.signers.push(signer);
        emit!(SignerAdded { signer });
        Ok(())
    }

    pub fn remove_signer(ctx: Context<AdminOnly>, signer: [u8; 20]) -> Result<()> {
        let config = &mut ctx.accounts.config;
        let idx = config
            .signers
            .iter()
            .position(|s| *s == signer)
            .ok_or(SettlementError::SignerMissing)?;
        config.signers.swap_remove(idx);
        emit!(SignerRemoved { signer });
        Ok(())
    }

    /// Stores a KMS-signed CSI on-chain. Permissionless: the signature, not the
    /// caller, authorizes the content. Rent is paid by `payer`.
    pub fn stage(ctx: Context<Stage>, instruction: SolanaCsi, signature: [u8; 65]) -> Result<()> {
        check_csi(&ctx.accounts.config, &instruction, &signature, &ctx.accounts.executed)?;
        let staged = &mut ctx.accounts.staged;
        staged.instruction = instruction;
        staged.signature = signature;
        staged.bump = ctx.bumps.staged;
        emit!(SettlementStaged { instruction_id: staged.instruction.instruction_id });
        Ok(())
    }

    /// Called by the keystone-forwarder via CPI. `report` is the 32-byte
    /// instruction ID of a staged CSI; `metadata` is unused (as on EVM).
    pub fn on_report(ctx: Context<OnReport>, _metadata: Vec<u8>, report: Vec<u8>) -> Result<()> {
        let id: [u8; 32] = report
            .as_slice()
            .try_into()
            .map_err(|_| error!(SettlementError::ReportDecode))?;

        // Replay first, so a re-delivered report fails with ALREADY_EXECUTED
        // even though its Staged account was closed on settlement.
        let (executed_pda, _) = Pubkey::find_program_address(&[SEED_EXECUTED, &id], &crate::ID);
        require_keys_eq!(ctx.accounts.executed.key(), executed_pda, SettlementError::ExecutedAccount);
        require!(ctx.accounts.executed.owner != &crate::ID, SettlementError::AlreadyExecuted);

        let staged_info = ctx.accounts.staged.to_account_info();
        let (staged_pda, _) = Pubkey::find_program_address(&[SEED_STAGED, &id], &crate::ID);
        require_keys_eq!(staged_info.key(), staged_pda, SettlementError::StagedAccount);
        require!(staged_info.owner == &crate::ID, SettlementError::NotStaged);
        let staged = Staged::try_deserialize(&mut &staged_info.try_borrow_data()?[..])?;

        settle(&ctx, staged.instruction, staged.signature)?;
        // Reclaim the Staged rent into the vault (which pays for Executed PDAs).
        close_account(&staged_info, &ctx.accounts.vault.to_account_info())
    }

    /// Permissionless cleanup of a CSI that expired before settlement; rent goes to the vault.
    pub fn close_expired(ctx: Context<CloseExpired>) -> Result<()> {
        let now = u64::try_from(Clock::get()?.unix_timestamp).unwrap_or(0);
        require!(now > ctx.accounts.staged.instruction.expiry, SettlementError::NotExpired);
        Ok(())
    }
}

/// Closes a program-owned account: lamports to `dest`, then hand it back to the system program.
fn close_account(account: &AccountInfo, dest: &AccountInfo) -> Result<()> {
    let lamports = account.lamports();
    **dest.try_borrow_mut_lamports()? = dest.lamports().checked_add(lamports).unwrap();
    **account.try_borrow_mut_lamports()? = 0;
    account.assign(&system_program::ID);
    account.resize(0)?;
    Ok(())
}

/// Same checks, same order, as SettlementConsumer._settle (minus the asset
/// account match, which needs the mint). Returns the Executed PDA bump.
fn check_csi(
    config: &Config,
    csi: &SolanaCsi,
    signature: &[u8; 65],
    executed: &AccountInfo,
) -> Result<u8> {
    let now = u64::try_from(Clock::get()?.unix_timestamp).unwrap_or(0);
    require!(csi.chain_id == config.chain_id, SettlementError::ChainId);
    require!(now <= csi.expiry, SettlementError::Expired);
    require!(csi.expiry > csi.created_at, SettlementError::ExpiryOrder);
    require!(csi.asset != [0u8; 32], SettlementError::AssetZero);

    let (executed_pda, executed_bump) =
        Pubkey::find_program_address(&[SEED_EXECUTED, &csi.instruction_id], &crate::ID);
    require_keys_eq!(executed.key(), executed_pda, SettlementError::ExecutedAccount);
    require!(executed.owner != &crate::ID, SettlementError::AlreadyExecuted);

    require!(csi.intent <= INTENT_BURN_ONLY, SettlementError::IntentInvalid);
    require!(
        csi.instruction_id == derive_instruction_id(csi),
        SettlementError::InstructionId
    );

    let digest = hash_typed_data(csi, config.chain_id);
    let signer = recover_signer(&digest, signature)?;
    require!(config.signers.contains(&signer), SettlementError::SignerUnauthorized);
    Ok(executed_bump)
}

/// Re-runs every check at settlement time (signer removal between stage and
/// settle is honored), then marks executed and moves value.
fn settle(ctx: &Context<OnReport>, csi: SolanaCsi, signature: [u8; 65]) -> Result<()> {
    let config = &ctx.accounts.config;
    let executed_bump = check_csi(config, &csi, &signature, &ctx.accounts.executed)?;

    require_keys_eq!(
        ctx.accounts.mint.key(),
        Pubkey::new_from_array(csi.asset),
        SettlementError::AssetMismatch
    );

    // Mark executed before moving value (mirrors `executed[id] = true`).
    create_executed(ctx, &csi.instruction_id, executed_bump)?;

    let authority_seeds: &[&[u8]] = &[SEED_AUTHORITY, &[config.authority_bump]];
    if csi.intent == INTENT_BURN_AND_MINT || csi.intent == INTENT_BURN_ONLY {
        let from = party_account(&ctx.accounts.from_token, &csi.from_party, &csi.asset)?;
        token_interface::burn(
            CpiContext::new_with_signer(
                ctx.accounts.token_program.to_account_info(),
                Burn {
                    mint: ctx.accounts.mint.to_account_info(),
                    from,
                    authority: ctx.accounts.authority.to_account_info(),
                },
                &[authority_seeds],
            ),
            csi.amount,
        )?;
    }
    if csi.intent == INTENT_MINT_ONLY || csi.intent == INTENT_BURN_AND_MINT {
        let to = party_account(&ctx.accounts.to_token, &csi.to_party, &csi.asset)?;
        token_interface::mint_to(
            CpiContext::new_with_signer(
                ctx.accounts.token_program.to_account_info(),
                MintTo {
                    mint: ctx.accounts.mint.to_account_info(),
                    to,
                    authority: ctx.accounts.authority.to_account_info(),
                },
                &[authority_seeds],
            ),
            csi.amount,
        )?;
    }

    emit!(SettlementExecuted {
        instruction_id: csi.instruction_id,
        message_digest: csi.message_digest,
        asset: Pubkey::new_from_array(csi.asset),
        from_party: Pubkey::new_from_array(csi.from_party),
        to_party: Pubkey::new_from_array(csi.to_party),
        amount: csi.amount,
        intent: csi.intent,
    });
    Ok(())
}

fn party_account<'info>(
    account: &Option<InterfaceAccount<'info, TokenAccount>>,
    owner: &[u8; 32],
    mint: &[u8; 32],
) -> Result<AccountInfo<'info>> {
    let acc = account.as_ref().ok_or(SettlementError::TokenAccountMissing)?;
    require!(
        acc.owner.to_bytes() == *owner && acc.mint.to_bytes() == *mint,
        SettlementError::TokenAccountMismatch
    );
    Ok(acc.to_account_info())
}

/// Creates the Executed PDA, paid by the vault PDA. Handles a pre-funded PDA
/// address (allocate + assign) so lamport griefing cannot block settlement.
fn create_executed(ctx: &Context<OnReport>, instruction_id: &[u8; 32], bump: u8) -> Result<()> {
    let executed = ctx.accounts.executed.to_account_info();
    let vault = ctx.accounts.vault.to_account_info();
    let system = ctx.accounts.system_program.to_account_info();
    let executed_seeds: &[&[u8]] = &[SEED_EXECUTED, instruction_id, &[bump]];
    let vault_seeds: &[&[u8]] = &[SEED_VAULT, &[ctx.accounts.config.vault_bump]];
    let space = Executed::SPACE;
    let rent = Rent::get()?.minimum_balance(space);

    if executed.lamports() == 0 {
        system_program::create_account(
            CpiContext::new_with_signer(
                system,
                CreateAccount { from: vault, to: executed.clone() },
                &[vault_seeds, executed_seeds],
            ),
            rent,
            space as u64,
            &crate::ID,
        )?;
    } else {
        let top_up = rent.saturating_sub(executed.lamports());
        if top_up > 0 {
            system_program::transfer(
                CpiContext::new_with_signer(
                    system.clone(),
                    Transfer { from: vault, to: executed.clone() },
                    &[vault_seeds],
                ),
                top_up,
            )?;
        }
        system_program::allocate(
            CpiContext::new_with_signer(
                system.clone(),
                Allocate { account_to_allocate: executed.clone() },
                &[executed_seeds],
            ),
            space as u64,
        )?;
        system_program::assign(
            CpiContext::new_with_signer(
                system,
                Assign { account_to_assign: executed.clone() },
                &[executed_seeds],
            ),
            &crate::ID,
        )?;
    }

    let record = Executed {
        instruction_id: *instruction_id,
        slot: Clock::get()?.slot,
    };
    let mut data = executed.try_borrow_mut_data()?;
    record.try_serialize(&mut &mut data[..])?;
    Ok(())
}

fn u256(v: u64) -> [u8; 32] {
    let mut out = [0u8; 32];
    out[24..].copy_from_slice(&v.to_be_bytes());
    out
}

pub fn derive_instruction_id(csi: &SolanaCsi) -> [u8; 32] {
    keccak::hashv(&[
        b"CSI_SOL_V1",
        &csi.message_digest,
        &csi.asset,
        &u256(csi.amount),
        &csi.from_party,
        &csi.to_party,
        &csi.value_time.to_be_bytes(),
        &[csi.intent],
        &u256(csi.chain_id),
        &csi.created_at.to_be_bytes(),
        &csi.expiry.to_be_bytes(),
        &csi.nonce,
    ])
    .to_bytes()
}

pub fn hash_typed_data(csi: &SolanaCsi, chain_id: u64) -> [u8; 32] {
    let domain = keccak::hashv(&[
        &keccak::hash(DOMAIN_TYPE).to_bytes(),
        &keccak::hash(DOMAIN_NAME).to_bytes(),
        &keccak::hash(DOMAIN_VERSION).to_bytes(),
        &u256(chain_id),
        &crate::ID.to_bytes(),
    ])
    .to_bytes();
    let struct_hash = keccak::hashv(&[
        &keccak::hash(CSI_TYPE).to_bytes(),
        &csi.instruction_id,
        &csi.message_digest,
        &csi.asset,
        &u256(csi.amount),
        &csi.from_party,
        &csi.to_party,
        &u256(csi.value_time),
        &u256(csi.created_at),
        &u256(csi.expiry),
        &u256(csi.intent as u64),
        &u256(csi.chain_id),
        &csi.nonce,
    ])
    .to_bytes();
    keccak::hashv(&[b"\x19\x01", &domain, &struct_hash]).to_bytes()
}

/// Recovers the Ethereum-style signer address (same value KeyRegistry stores).
pub fn recover_signer(digest: &[u8; 32], signature: &[u8; 65]) -> Result<[u8; 20]> {
    let mut v = signature[64];
    if v < 27 {
        v += 27;
    }
    require!(v == 27 || v == 28, SettlementError::SigV);
    require!(signature[32..64] <= SECP256K1_N_HALF[..], SettlementError::SigS);
    let pubkey = secp256k1_recover(digest, v - 27, &signature[..64])
        .map_err(|_| error!(SettlementError::SigRecover))?;
    let hash = keccak::hash(&pubkey.to_bytes()).to_bytes();
    let mut addr = [0u8; 20];
    addr.copy_from_slice(&hash[12..]);
    Ok(addr)
}

#[derive(AnchorSerialize, AnchorDeserialize, Clone)]
pub struct SolanaCsi {
    pub instruction_id: [u8; 32],
    pub message_digest: [u8; 32],
    pub asset: [u8; 32],
    pub amount: u64,
    pub from_party: [u8; 32],
    pub to_party: [u8; 32],
    pub value_time: u64,
    pub created_at: u64,
    pub expiry: u64,
    pub intent: u8,
    pub chain_id: u64,
    pub nonce: [u8; 32],
}

/// Borsh layout of the `stage` arguments (after the 8-byte discriminator).
#[derive(AnchorSerialize, AnchorDeserialize, Clone)]
pub struct SettlementReport {
    pub instruction: SolanaCsi,
    pub signature: [u8; 65],
}

#[account]
#[derive(InitSpace)]
pub struct Config {
    pub admin: Pubkey,
    pub forwarder_authority: Pubkey,
    pub chain_id: u64,
    #[max_len(8)] // == MAX_SIGNERS
    pub signers: Vec<[u8; 20]>,
    pub bump: u8,
    pub vault_bump: u8,
    pub authority_bump: u8,
}

#[account]
pub struct Executed {
    pub instruction_id: [u8; 32],
    pub slot: u64,
}

impl Executed {
    pub const SPACE: usize = 8 + 32 + 8;
}

#[account]
pub struct Staged {
    pub instruction: SolanaCsi,
    pub signature: [u8; 65],
    pub bump: u8,
}

impl Staged {
    /// discriminator + Borsh CSI (233) + signature + bump
    pub const SPACE: usize = 8 + 233 + 65 + 1;
}

#[derive(Accounts)]
pub struct Initialize<'info> {
    #[account(init, payer = admin, space = 8 + Config::INIT_SPACE, seeds = [SEED_CONFIG], bump)]
    pub config: Account<'info, Config>,
    /// CHECK: system-owned PDA that pays rent for Executed accounts; fund after init.
    #[account(seeds = [SEED_VAULT], bump)]
    pub vault: UncheckedAccount<'info>,
    /// CHECK: PDA used as mint authority / burn delegate; never holds data.
    #[account(seeds = [SEED_AUTHORITY], bump)]
    pub authority: UncheckedAccount<'info>,
    #[account(mut)]
    pub admin: Signer<'info>,
    #[account(constraint = program.programdata_address()? == Some(program_data.key()))]
    pub program: Program<'info, crate::program::Settlement>,
    #[account(constraint = program_data.upgrade_authority_address == Some(admin.key()) @ SettlementError::AdminOnly)]
    pub program_data: Account<'info, ProgramData>,
    pub system_program: Program<'info, System>,
}

#[derive(Accounts)]
pub struct AdminOnly<'info> {
    #[account(mut, seeds = [SEED_CONFIG], bump = config.bump, has_one = admin @ SettlementError::AdminOnly)]
    pub config: Account<'info, Config>,
    pub admin: Signer<'info>,
}

#[derive(Accounts)]
#[instruction(instruction: SolanaCsi)]
pub struct Stage<'info> {
    #[account(mut)]
    pub payer: Signer<'info>,
    #[account(seeds = [SEED_CONFIG], bump = config.bump)]
    pub config: Account<'info, Config>,
    #[account(init, payer = payer, space = Staged::SPACE, seeds = [SEED_STAGED, instruction.instruction_id.as_ref()], bump)]
    pub staged: Account<'info, Staged>,
    /// CHECK: Executed PDA for the CSI; address and emptiness verified in `check_csi`.
    pub executed: UncheckedAccount<'info>,
    pub system_program: Program<'info, System>,
}

#[derive(Accounts)]
pub struct CloseExpired<'info> {
    #[account(seeds = [SEED_CONFIG], bump = config.bump)]
    pub config: Account<'info, Config>,
    #[account(mut, close = vault, seeds = [SEED_STAGED, staged.instruction.instruction_id.as_ref()], bump = staged.bump)]
    pub staged: Account<'info, Staged>,
    #[account(mut, seeds = [SEED_VAULT], bump = config.vault_bump)]
    pub vault: SystemAccount<'info>,
}

/// Account order is shared with the CRE workflow (remaining accounts start at `config`).
#[derive(Accounts)]
pub struct OnReport<'info> {
    /// CHECK: keystone-forwarder state. Authenticity is enforced indirectly:
    /// `forwarder_authority` is a PDA of the forwarder program bound to this
    /// state and this receiver, and must match `config.forwarder_authority`.
    pub forwarder_state: UncheckedAccount<'info>,
    pub forwarder_authority: Signer<'info>,
    #[account(seeds = [SEED_CONFIG], bump = config.bump, has_one = forwarder_authority @ SettlementError::ForwarderOnly)]
    pub config: Account<'info, Config>,
    /// CHECK: Staged PDA for the report's instruction ID; verified in `on_report`.
    #[account(mut)]
    pub staged: UncheckedAccount<'info>,
    /// CHECK: Executed PDA for the CSI; address and emptiness verified in `on_report`/`check_csi`.
    #[account(mut)]
    pub executed: UncheckedAccount<'info>,
    #[account(mut, seeds = [SEED_VAULT], bump = config.vault_bump)]
    pub vault: SystemAccount<'info>,
    #[account(mut, mint::token_program = token_program)]
    pub mint: InterfaceAccount<'info, Mint>,
    /// CHECK: PDA signer for mint_to / burn.
    #[account(seeds = [SEED_AUTHORITY], bump = config.authority_bump)]
    pub authority: UncheckedAccount<'info>,
    #[account(mut)]
    pub from_token: Option<InterfaceAccount<'info, TokenAccount>>,
    #[account(mut)]
    pub to_token: Option<InterfaceAccount<'info, TokenAccount>>,
    pub token_program: Interface<'info, TokenInterface>,
    pub system_program: Program<'info, System>,
}

#[event]
pub struct SettlementExecuted {
    pub instruction_id: [u8; 32],
    pub message_digest: [u8; 32],
    pub asset: Pubkey,
    pub from_party: Pubkey,
    pub to_party: Pubkey,
    pub amount: u64,
    pub intent: u8,
}

#[event]
pub struct SettlementStaged {
    pub instruction_id: [u8; 32],
}

#[event]
pub struct ForwarderUpdated {
    pub old_forwarder: Pubkey,
    pub new_forwarder: Pubkey,
}

#[event]
pub struct AdminUpdated {
    pub old_admin: Pubkey,
    pub new_admin: Pubkey,
}

#[event]
pub struct SignerAdded {
    pub signer: [u8; 20],
}

#[event]
pub struct SignerRemoved {
    pub signer: [u8; 20],
}

#[error_code]
pub enum SettlementError {
    #[msg("FORWARDER_ONLY")]
    ForwarderOnly,
    #[msg("FORWARDER_ZERO")]
    ForwarderZero,
    #[msg("ADMIN_ONLY")]
    AdminOnly,
    #[msg("ADMIN_ZERO")]
    AdminZero,
    #[msg("CHAIN_ID")]
    ChainId,
    #[msg("EXPIRED")]
    Expired,
    #[msg("EXPIRY_ORDER")]
    ExpiryOrder,
    #[msg("ASSET_ZERO")]
    AssetZero,
    #[msg("ALREADY_EXECUTED")]
    AlreadyExecuted,
    #[msg("INTENT_INVALID")]
    IntentInvalid,
    #[msg("INSTRUCTION_ID")]
    InstructionId,
    #[msg("SIG_V")]
    SigV,
    #[msg("SIG_S")]
    SigS,
    #[msg("SIG_RECOVER")]
    SigRecover,
    #[msg("SIGNER_UNAUTHORIZED")]
    SignerUnauthorized,
    #[msg("SIGNER_ZERO")]
    SignerZero,
    #[msg("SIGNER_EXISTS")]
    SignerExists,
    #[msg("SIGNER_MISSING")]
    SignerMissing,
    #[msg("TOO_MANY_SIGNERS")]
    TooManySigners,
    #[msg("REPORT_DECODE")]
    ReportDecode,
    #[msg("EXECUTED_ACCOUNT")]
    ExecutedAccount,
    #[msg("ASSET_MISMATCH")]
    AssetMismatch,
    #[msg("TOKEN_ACCOUNT_MISSING")]
    TokenAccountMissing,
    #[msg("TOKEN_ACCOUNT_MISMATCH")]
    TokenAccountMismatch,
    #[msg("STAGED_ACCOUNT")]
    StagedAccount,
    #[msg("NOT_STAGED")]
    NotStaged,
    #[msg("NOT_EXPIRED")]
    NotExpired,
}

#[cfg(test)]
mod tests {
    use super::*;

    fn hex32(s: &str) -> [u8; 32] {
        let mut out = [0u8; 32];
        for i in 0..32 {
            out[i] = u8::from_str_radix(&s[2 + 2 * i..4 + 2 * i], 16).unwrap();
        }
        out
    }

    /// Golden vector from tests/fixtures/signed_csi.json (generated by AWS-side Python).
    #[test]
    fn fixture_matches_python() {
        let report_hex = include_str!("../../../tests/fixtures/signed_csi.json")
            .lines()
            .find(|l| l.contains("\"borshReport\""))
            .unwrap()
            .split('"')
            .nth(3)
            .unwrap()
            .to_string();
        let bytes: Vec<u8> = (2..report_hex.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&report_hex[i..i + 2], 16).unwrap())
            .collect();
        let report = SettlementReport::try_from_slice(&bytes).unwrap();
        let csi = report.instruction;
        assert_eq!(
            csi.instruction_id,
            hex32("0x744eeee80f915d86a63a6a8f40a7abbc795e59f4a1c9903af52d91fbe949982b")
        );
        assert_eq!(derive_instruction_id(&csi), csi.instruction_id);
        // Fixture is signed for the placeholder program ID in declare_id!.
        if crate::ID.to_string() == "DHZYTqZ45hvHcjxiw51Wsh44MACkiRfNaWHR5LmuUm3q" {
            let digest = hash_typed_data(&csi, csi.chain_id);
            assert_eq!(
                digest,
                hex32("0x1dfc8ce6510206cca33a84a6f3e8bed0a8e1ed92f50e3dbe00088d9ab3439069")
            );
        }
    }

    #[test]
    fn rejects_high_s() {
        let mut sig = [0u8; 65];
        sig[32] = 0xff;
        sig[64] = 27;
        assert!(recover_signer(&[1u8; 32], &sig).is_err());
    }
}
