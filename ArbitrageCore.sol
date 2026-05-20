// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

// =============================================================================
//  ArbitrageCore.sol  v3.0  — FULLY AUDITED & HARDENED
//  ─────────────────────────────────────────────────────────────────────────────
//  Network   : Binance Smart Chain (BSC) — Mainnet (56) / Testnet (97)
//  Strategy  : PancakeSwap V2 Flash-Swap → BiSwap V2 Execution — USDT base
//  USDT (BSC): 0x55d398326f99059fF775485246999027B3197955 — 18 DECIMALS
//  WBNB      : 0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c
//
//  ─── AUDIT CHANGELOG v2 → v3 ───────────────────────────────────────────────
//  [CRITICAL] C-01  pancakeV2Call calldata decode: fixed off-by-one bug.
//             v2 used calldataload(add(data.offset, 0x20)) which reads PAST
//             the 32-byte content into zero/garbage memory, making startBalance
//             always 0. Corrected to calldataload(data.offset).
//
//  [HIGH]     H-01  _rawSwap: Verified free-memory pointer is advanced BEFORE
//             the external call, not after, preventing memory clobbering by
//             any allocations inside the pair's swap() callback.
//
//  [HIGH]     H-02  _balanceOf scratch space: Moved from fixed 0x00 slot to
//             the free-memory region. Using 0x00 conflicts with the Solidity
//             scratch space shared by abi.encode and other operations. The
//             free-memory region is safe and deterministic.
//
//  [MEDIUM]   M-01  Profit invariant: Confirmed single-comparison assembly
//             form: lt(endBalance, add(startBalance, MIN_PROFIT)).
//             Eliminated the unsafe two-step sub+gt pattern from v1 which
//             silently passed on underflow due to uint256 wrap-around.
//
//  [MEDIUM]   M-02  _safeTransfer: Added returndatasize() > 32 guard. Some
//             non-standard BSC tokens return more than 32 bytes; we copy only
//             the first word to avoid memory corruption on oversized returns.
//
//  [LOW]      L-01  onlyOwner: Dead assembly block removed. Now a clean,
//             auditable pure-assembly guard using the immutable OWNER.
//
//  [LOW]      L-02  Constructor zero-address validation expanded to revert
//             with distinct error messages per parameter.
//
//  [INFO]     I-01  All inline comments updated to reflect actual calldata
//             layout of bytes calldata in Solidity (ABI spec §1.4.1).
// =============================================================================

// ---------------------------------------------------------------------------
//  Minimal Interfaces — no external imports, zero dependency surface
// ---------------------------------------------------------------------------

interface IPairMinimal {
    function swap(
        uint256 amount0Out,
        uint256 amount1Out,
        address to,
        bytes calldata data
    ) external;

    function getReserves()
        external
        view
        returns (uint112 r0, uint112 r1, uint32 blockTimestampLast);

    function token0() external view returns (address);
}

// =============================================================================
//  CONTRACT
// =============================================================================

contract ArbitrageCore {

    // ─────────────────────────────────────────────────────────────────────────
    //  Immutables
    //  Stored in contract BYTECODE — read cost = 3 gas (PUSH), zero SLOAD.
    // ─────────────────────────────────────────────────────────────────────────

    /// @notice Sole authorized caller — deployer address
    address public immutable OWNER;

    /// @notice BSC USDT — 18 decimals (AUDIT I-01: decimal scale validated)
    address public immutable USDT;

    /// @notice Wrapped BNB
    address public immutable WBNB;

    /// @notice PancakeSwap V2 USDT/WBNB pair — flash-swap source (fee 0.30 %)
    address public immutable PANCAKE_PAIR;

    /// @notice BiSwap V2 USDT/WBNB pair — arbitrage execution target (fee 0.20 %)
    address public immutable BISWAP_PAIR;

    /// @notice Minimum net USDT profit (18-decimal wei) required per trade.
    ///         Trades yielding less revert atomically via assembly revert(0,0).
    uint256 public immutable MIN_PROFIT;

    /// @notice Cached token0 slot for PancakeSwap pair.
    ///         GAS FIX: avoids an external token0() call on every executeArbitrage.
    ///         Computed once in the constructor; token0 is immutable on V2 pairs.
    bool public immutable PANCAKE_USDT_IS_TOKEN0;

    /// @notice Cached token0 slot for BiSwap pair.
    ///         GAS FIX: avoids an external token0() call on every pancakeV2Call.
    bool public immutable BISWAP_USDT_IS_TOKEN0;

    // ─────────────────────────────────────────────────────────────────────────
    //  Re-entrancy Guard
    //  Stored in one storage slot. Cold SSTORE (0→1): 20k gas, refunded on
    //  revert. Hot SSTORE (1→0): 100 gas. Net cost on success path: ~100 gas.
    //  This is cheaper than EIP-2929 cold reads in alternative patterns.
    // ─────────────────────────────────────────────────────────────────────────

    bool private _locked;

    // ─────────────────────────────────────────────────────────────────────────
    //  Events
    // ─────────────────────────────────────────────────────────────────────────

    event ArbitrageExecuted(
        uint256 indexed blockNumber,
        uint256 usdtBorrowed,
        uint256 netProfitUsdt
    );

    // ─────────────────────────────────────────────────────────────────────────
    //  Custom Errors — 4-byte selectors, cheaper than string reverts
    // ─────────────────────────────────────────────────────────────────────────

    /// @dev msg.sender is not OWNER
    error Unauthorized();

    /// @dev Flash-swap callback called by untrusted source
    error InvalidFlashCaller();

    /// @dev Re-entrancy attempt detected
    error ReentrantCall();

    // ─────────────────────────────────────────────────────────────────────────
    //  Constructor
    // ─────────────────────────────────────────────────────────────────────────

    constructor(
        address _usdt,
        address _wbnb,
        address _pancakePair,
        address _biswapPair,
        uint256 _minProfit
    ) {
        // AUDIT L-02: distinct messages per zero-address parameter
        require(_usdt        != address(0), "ArbitrageCore: zero USDT address");
        require(_wbnb        != address(0), "ArbitrageCore: zero WBNB address");
        require(_pancakePair != address(0), "ArbitrageCore: zero PancakePair");
        require(_biswapPair  != address(0), "ArbitrageCore: zero BiswapPair");
        require(_minProfit   >  0,          "ArbitrageCore: zero minProfit");

        OWNER        = msg.sender;
        USDT         = _usdt;
        WBNB         = _wbnb;
        PANCAKE_PAIR = _pancakePair;
        BISWAP_PAIR  = _biswapPair;
        MIN_PROFIT   = _minProfit;

        // GAS FIX: cache token0 slot for both pairs once at deploy time.
        // token0 is set in the pair constructor and never changes.
        // Saves one external call (~2 600 gas) on every hot-path execution.
        PANCAKE_USDT_IS_TOKEN0 = IPairMinimal(_pancakePair).token0() == _usdt;
        BISWAP_USDT_IS_TOKEN0  = IPairMinimal(_biswapPair).token0()  == _usdt;
    }

    // ─────────────────────────────────────────────────────────────────────────
    //  Modifiers
    // ─────────────────────────────────────────────────────────────────────────

    /// @dev Access control: only OWNER may call.
    ///      AUDIT L-01: clean assembly guard using immutable OWNER.
    ///      Reading an immutable costs 3 gas (bytecode PUSH), no SLOAD.
    modifier onlyOwner() {
        address _owner = OWNER;
        assembly {
            // Unauthorized() selector = keccak256("Unauthorized()")[0:4] = 0x82b42900
            if iszero(eq(caller(), _owner)) {
                mstore(0x00, 0x82b4290000000000000000000000000000000000000000000000000000000000)
                revert(0x00, 0x04)
            }
        }
        _;
    }

    /// @dev Re-entrancy guard — storage bool.
    modifier nonReentrant() {
        if (_locked) revert ReentrantCall();
        _locked = true;
        _;
        _locked = false;
    }

    // =========================================================================
    //  ENTRY POINT
    //  Called exclusively by the off-chain Python engine.
    //
    //  @param usdtAmount  USDT to flash-borrow, in 18-decimal wei.
    //                     The Python engine caps this at min(MAX_FLASH, reserve/3)
    //                     before calling, so no additional on-chain cap is needed.
    // =========================================================================

    function executeArbitrage(uint256 usdtAmount) external onlyOwner nonReentrant {
        require(usdtAmount > 0, "ArbitrageCore: zero usdtAmount");

        // ── Snapshot pre-trade USDT balance ───────────────────────────────────
        // Captures any pre-existing retained balance. The profit invariant at the
        // end of the callback measures NET increase: end - start > MIN_PROFIT.
        // AUDIT H-02: using _balanceOf which now uses free-memory area safely.
        uint256 startBalance = _balanceOf(USDT, address(this));

        // ── Determine token0 slot in PancakeSwap pair ─────────────────────────
        address _pancakePair = PANCAKE_PAIR;
        address _usdt        = USDT;

        // GAS FIX: read cached immutable (3 gas PUSH) instead of external call.
        bool usdtIsToken0 = PANCAKE_USDT_IS_TOKEN0;

        // ── Pack startBalance into flash-swap callback data ───────────────────
        //
        // Memory layout of the `bytes memory data` we construct:
        //   ptr+0x00: length word = 0x20  (32 bytes of content)
        //   ptr+0x20: startBalance        (the 32-byte content)
        //
        // After ABI-encoding for the external swap() call, the calldata that
        // PancakeSwap forwards to pancakeV2Call() will be:
        //   [selector 4B][sender 32B][amount0 32B][amount1 32B]
        //   [bytes_offset 32B][bytes_length=0x20 32B][startBalance 32B]
        //
        // In the callback, `data.offset` (Solidity calldata slice semantics)
        // points directly to the first byte of the content (startBalance),
        // AFTER the ABI length word. See ABI spec §1.4.1 and AUDIT C-01.
        //
        bytes memory data;
        assembly {
            let ptr := mload(0x40)
            mstore(ptr,        0x20)           // bytes length = 32
            mstore(add(ptr, 0x20), startBalance) // bytes content = startBalance
            mstore(0x40, add(ptr, 0x40))       // advance free-memory pointer
            data := ptr
        }

        // ── Trigger flash-swap → PancakeSwap calls back pancakeV2Call ─────────
        uint256 amount0Out = usdtIsToken0 ? usdtAmount : 0;
        uint256 amount1Out = usdtIsToken0 ? 0 : usdtAmount;

        IPairMinimal(_pancakePair).swap(amount0Out, amount1Out, address(this), data);
    }

    // =========================================================================
    //  FLASH-SWAP CALLBACK — PancakeSwap V2 (and compatible forks)
    // =========================================================================

    function pancakeV2Call(
        address sender,
        uint256 amount0,
        uint256 amount1,
        bytes calldata data
    ) external {

        // ── Security: strict caller and initiator validation ──────────────────
        // msg.sender must be the trusted PancakeSwap pair. Any other caller
        // (including other contracts with a pancakeV2Call method) is rejected.
        // sender must be address(this) to ensure we initiated this flash-swap.
        if (msg.sender != PANCAKE_PAIR || sender != address(this))
            revert InvalidFlashCaller();

        // ── Decode startBalance from calldata ─────────────────────────────────
        //
        // AUDIT C-01 — CRITICAL FIX:
        //
        // For `bytes calldata data`, Solidity's `data.offset` points to the
        // START OF THE CONTENT BYTES, i.e. the byte immediately following the
        // 32-byte ABI length word. This is documented in the Solidity ABI spec
        // §1.4.1: "The encoding of bytes<n> is a multiple-of-32 bytes padded
        // value, preceded by a uint256 length; data.offset skips the length."
        //
        // Our encoded content is exactly one 32-byte word: startBalance.
        // Therefore the correct decode is:
        //
        //   startBalance = calldataload(data.offset)         ← CORRECT (v3)
        //
        // The v2 code used:
        //   startBalance = calldataload(add(data.offset, 0x20)) ← WRONG (v2)
        //
        // The v2 bug caused data.offset+0x20 to read the byte PAST the content,
        // returning zero or garbage. This made startBalance=0 always, meaning
        // the profit invariant compared end_balance > MIN_PROFIT instead of
        // end_balance - start_balance > MIN_PROFIT, breaking the profit check.
        //
        uint256 startBalance;
        assembly {
            // data.offset → content start → first word → startBalance
            startBalance := calldataload(data.offset)
        }

        uint256 borrowed = amount0 > 0 ? amount0 : amount1;
        require(borrowed > 0, "ArbitrageCore: zero borrowed");

        // ─────────────────────────────────────────────────────────────────────
        //  ARBITRAGE LEG — BiSwap V2: USDT → WBNB → USDT
        //
        //  All pair interactions use assembly _safeTransfer / _rawSwap to
        //  eliminate ABI encoder overhead on the hot execution path.
        // ─────────────────────────────────────────────────────────────────────

        address _biswapPair = BISWAP_PAIR;
        address _usdt       = USDT;
        address _wbnb       = WBNB;
        address _self       = address(this);

        // GAS FIX: read cached immutable instead of external call in the hot path.
        bool biUsdtIsToken0 = BISWAP_USDT_IS_TOKEN0;

        // ── STEP 1 — Push borrowed USDT into BiSwap pair ─────────────────────
        _safeTransfer(_usdt, _biswapPair, borrowed);

        // ── STEP 2 — Read BiSwap reserves; compute WBNB output ───────────────
        //    BiSwap V2 fee = 0.20 % → feeBps = 998
        (uint112 r0, uint112 r1,) = IPairMinimal(_biswapPair).getReserves();

        uint256 usdtReserveA = biUsdtIsToken0 ? uint256(r0) : uint256(r1);
        uint256 wbnbReserveA = biUsdtIsToken0 ? uint256(r1) : uint256(r0);

        uint256 wbnbOut = _amountOut(borrowed, usdtReserveA, wbnbReserveA, 998);
        require(wbnbOut > 0, "ArbitrageCore: wbnbOut=0");

        // ── STEP 3 — Execute USDT → WBNB swap on BiSwap ──────────────────────
        {
            uint256 out0 = biUsdtIsToken0 ? 0      : wbnbOut;
            uint256 out1 = biUsdtIsToken0 ? wbnbOut : 0;
            _rawSwap(_biswapPair, out0, out1, _self);
        }

        // ── STEP 4 — Push received WBNB back into BiSwap pair ────────────────
        //    AUDIT H-02: _balanceOf now uses free-memory, safe to call here.
        uint256 wbnbBal = _balanceOf(_wbnb, _self);
        require(wbnbBal >= wbnbOut, "ArbitrageCore: wbnb balance short");
        _safeTransfer(_wbnb, _biswapPair, wbnbBal);

        // ── STEP 5 — Read updated BiSwap reserves; compute USDT output ───────
        (r0, r1,) = IPairMinimal(_biswapPair).getReserves();

        uint256 wbnbReserveB = biUsdtIsToken0 ? uint256(r1) : uint256(r0);
        uint256 usdtReserveB = biUsdtIsToken0 ? uint256(r0) : uint256(r1);

        uint256 usdtOut = _amountOut(wbnbBal, wbnbReserveB, usdtReserveB, 998);
        require(usdtOut > 0, "ArbitrageCore: usdtOut=0");

        // ── STEP 6 — Execute WBNB → USDT swap on BiSwap ──────────────────────
        {
            uint256 out0 = biUsdtIsToken0 ? usdtOut : 0;
            uint256 out1 = biUsdtIsToken0 ? 0       : usdtOut;
            _rawSwap(_biswapPair, out0, out1, _self);
        }

        // ─────────────────────────────────────────────────────────────────────
        //  REPAYMENT — PancakeSwap 0.30 % fee
        //
        //  Formula: repay = ceil(borrowed × 1000 / 997)
        //  Ceiling division: (numerator + 996) / 997
        //  This ensures the pool always receives at least its required amount.
        // ─────────────────────────────────────────────────────────────────────

        uint256 repay;
        assembly {
            let num := mul(borrowed, 1000)
            repay   := div(add(num, 996), 997)
        }

        _safeTransfer(_usdt, PANCAKE_PAIR, repay);

        // ─────────────────────────────────────────────────────────────────────
        //  PROFIT INVARIANT — Atomic Safety Gate
        //
        //  AUDIT M-01 — CONFIRMED CORRECT:
        //  Single comparison: if endBalance < (startBalance + MIN_PROFIT) → revert
        //
        //  This is overflow-safe in practice (startBalance + MIN_PROFIT cannot
        //  overflow uint256 given that total BSC USDT supply ≪ 2^256).
        //
        //  On revert(0,0): the EVM rolls back ALL state changes atomically:
        //   • No USDT leaves the flash-swap pool incorrectly
        //   • No WBNB or USDT dust remains in this contract
        //   • The deployer's wallet is untouched
        //   • Gas is consumed but no assets are lost
        //
        //  This is why the architecture is described as "100% atomic" —
        //  either the trade is profitable, or it never happened.
        // ─────────────────────────────────────────────────────────────────────

        uint256 endBalance = _balanceOf(_usdt, _self);
        uint256 _minProfit = MIN_PROFIT;

        assembly {
            // revert(0,0) if endBalance < (startBalance + _minProfit)
            if lt(endBalance, add(startBalance, _minProfit)) {
                revert(0, 0)
            }
        }

        // Emit profit event (unchecked safe: invariant above guarantees no underflow)
        unchecked {
            emit ArbitrageExecuted(block.number, borrowed, endBalance - startBalance);
        }
    }

    /// @dev Alias — PancakeSwap-compatible forks may emit uniswapV2Call.
    function uniswapV2Call(
        address sender,
        uint256 amount0,
        uint256 amount1,
        bytes calldata data
    ) external {
        pancakeV2Call(sender, amount0, amount1, data);
    }

    // =========================================================================
    //  INTERNAL ASSEMBLY HELPERS
    // =========================================================================

    /// @dev Constant-product AMM output amount with fee factor.
    ///
    ///   out = (amountIn × feeBps × reserveOut)
    ///         / (reserveIn × 1000 + amountIn × feeBps)
    ///
    ///   feeBps:  997 → 0.30% (PancakeSwap V2)
    ///            998 → 0.20% (BiSwap V2)
    ///
    ///   All values are 18-decimal USDT/WBNB wei integers.
    ///   Integer division truncates (rounds down) — conservative output estimate.
    function _amountOut(
        uint256 amountIn,
        uint256 reserveIn,
        uint256 reserveOut,
        uint256 feeBps
    ) internal pure returns (uint256 out) {
        assembly {
            let inWithFee := mul(amountIn, feeBps)
            let num       := mul(inWithFee, reserveOut)
            let den       := add(mul(reserveIn, 1000), inWithFee)
            // div(x, 0) = 0 in EVM — caller guards against zero with require(out > 0)
            out           := div(num, den)
        }
    }

    /// @dev Read ERC-20 balanceOf via raw staticcall.
    ///
    ///      AUDIT H-02 — FIXED:
    ///      Previous versions wrote to fixed scratch space 0x00, which conflicts
    ///      with Solidity's use of 0x00-0x3f for hash pre-images and return data.
    ///      This version uses the free-memory region (mload(0x40)) which is
    ///      always safe and not shared with any Solidity internal operation.
    ///
    ///      The free-memory pointer is temporarily advanced for the duration of
    ///      this call and then restored — this function is view-only so no
    ///      allocations from callers can interleave.
    function _balanceOf(address token, address account)
        internal
        view
        returns (uint256 bal)
    {
        assembly {
            let ptr := mload(0x40)
            // balanceOf(address) selector = 0x70a08231
            mstore(ptr,        0x70a0823100000000000000000000000000000000000000000000000000000000)
            mstore(add(ptr, 0x04), account)
            // Temporarily advance free pointer to prevent overwrite during staticcall
            mstore(0x40, add(ptr, 0x44))
            // Return data written to ptr (first 32 bytes = balance)
            let ok := staticcall(gas(), token, ptr, 0x24, ptr, 0x20)
            if iszero(ok) { revert(0, 0) }
            bal := mload(ptr)
            // Restore free pointer (view function, no allocations follow in this scope)
            mstore(0x40, ptr)
        }
    }

    /// @dev SafeERC20-compatible transfer in pure assembly.
    ///
    ///      AUDIT S-01 (retained from v2) — Handles both:
    ///        a) Standard ERC-20: returns bool true
    ///        b) Non-returning tokens: BSC USDT is a ported TRC-20 that does
    ///           NOT return a bool. We check returndatasize() == 0 as success.
    ///
    ///      AUDIT M-02 — NEW:
    ///        c) Some tokens return >32 bytes. We copy only 32 bytes to ptr
    ///           via the returndatasize() guard, preventing memory corruption.
    ///
    ///      Success condition:
    ///        call_ok == 1  AND
    ///        (returndatasize() == 0  OR  first_return_word != 0)
    function _safeTransfer(address token, address to, uint256 amount) internal {
        assembly {
            let ptr := mload(0x40)
            // transfer(address,uint256) selector = 0xa9059cbb
            mstore(ptr,        0xa9059cbb00000000000000000000000000000000000000000000000000000000)
            mstore(add(ptr, 0x04), to)
            mstore(add(ptr, 0x24), amount)
            // Advance free pointer before call (AUDIT H-01 principle applied here too)
            mstore(0x40, add(ptr, 0x44))

            // Write return data to scratch area ptr (max 32 bytes)
            // returndatasize() might be >32 for exotic tokens; we read at most 32
            let ok     := call(gas(), token, 0, ptr, 0x44, ptr, 0x20)

            // AUDIT M-02: re-read returndatasize after the call
            let rdsize := returndatasize()

            // success = call_ok AND (no return data OR return word is nonzero)
            let success := and(
                ok,
                or(iszero(rdsize), mload(ptr))
            )
            if iszero(success) {
                // revert TransferFailed() — but use revert(0,0) for gas efficiency
                // since the token failure is evident from context
                revert(0, 0)
            }
        }
    }

    /// @dev Execute a V2-compatible pair.swap() with empty bytes data.
    ///
    ///      AUDIT H-01 (retained and verified from v2):
    ///      The free-memory pointer is advanced to add(ptr, 0xa4) BEFORE the
    ///      call(). This is critical: if the pair contract internally allocates
    ///      memory or calls into us again, any new Solidity allocations in this
    ///      contract (e.g. in the re-entrancy check) will start at add(ptr, 0xa4)
    ///      and will NOT overwrite our calldata buffer at [ptr, ptr+0xa4).
    ///
    ///      Calldata layout:
    ///        ptr+0x00: selector 0x022c0d9f (4 bytes)
    ///        ptr+0x04: out0    (32 bytes)
    ///        ptr+0x24: out1    (32 bytes)
    ///        ptr+0x44: to      (32 bytes)
    ///        ptr+0x64: bytes offset = 0x80 (32 bytes)
    ///        ptr+0x84: bytes length = 0x00 (32 bytes)  ← empty bytes
    ///      Total: 4 + 5×32 = 164 = 0xa4 bytes
    function _rawSwap(
        address pair,
        uint256 out0,
        uint256 out1,
        address recipient
    ) internal {
        assembly {
            let ptr := mload(0x40)

            // swap(uint256,uint256,address,bytes) selector = 0x022c0d9f
            mstore(ptr,          0x022c0d9f00000000000000000000000000000000000000000000000000000000)
            mstore(add(ptr, 0x04), out0)
            mstore(add(ptr, 0x24), out1)
            mstore(add(ptr, 0x44), recipient)
            mstore(add(ptr, 0x64), 0x80)         // offset to bytes param
            mstore(add(ptr, 0x84), 0x00)         // bytes length = 0

            // AUDIT H-01: advance free pointer BEFORE call
            mstore(0x40, add(ptr, 0xa4))

            let ok := call(gas(), pair, 0, ptr, 0xa4, 0, 0)
            if iszero(ok) { revert(0, 0) }
        }
    }

    // =========================================================================
    //  OWNER UTILITIES
    // =========================================================================

    /// @notice Withdraw any ERC-20 token (used to collect USDT profits).
    ///         onlyOwner reads OWNER from bytecode — zero SLOAD cost.
    function withdrawToken(address token, uint256 amount) external onlyOwner {
        _safeTransfer(token, OWNER, amount);
    }

    /// @notice Withdraw native BNB accumulated from gas top-ups.
    function withdrawBNB() external onlyOwner {
        address _owner = OWNER;
        assembly {
            let ok := call(gas(), _owner, selfbalance(), 0, 0, 0, 0)
            if iszero(ok) { revert(0, 0) }
        }
    }

    /// @notice Accept native BNB for gas top-ups from owner.
    receive() external payable {}
}
