"""
bot.py  v3.2  — PRODUCTION‑GRADE FIXES & ENHANCEMENTS
=======================================================
Based on v3.1 – added:
- True ABI definitions (no placeholders)
- Async task queue to prevent task leaks
- Transaction receipt monitoring (success/failure)
- Round‑robin RPC failover on runtime errors
- Reserve caching (rate‑limiting)
- BNB balance check before tx
- Gas estimation after simulation
- Graceful shutdown cancels all pending tasks
- Enhanced Prometheus metrics
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import sys
import time
from decimal import Decimal, getcontext
from typing import Any, Optional, Set, Dict

from dotenv import load_dotenv
from web3 import AsyncWeb3
from web3.exceptions import Web3Exception, TransactionNotFound
from web3.middleware import async_geth_poa_middleware
from web3.types import Wei

# Optional Prometheus
try:
    from prometheus_client import Counter, Gauge, Histogram, start_http_server
    PROMETHEUS_AVAILABLE = True
except ImportError:
    PROMETHEUS_AVAILABLE = False
    class Dummy:
        def inc(self, *args, **kwargs): pass
        def observe(self, *args, **kwargs): pass
        def set(self, *args, **kwargs): pass
        def labels(self, *args, **kwargs): return self
    Counter = Gauge = Histogram = Dummy
    start_http_server = lambda *args, **kwargs: None

# -----------------------------------------------------------------------------
#  Decimal precision
# -----------------------------------------------------------------------------
getcontext().prec = 60
E18 = 10**18

# =============================================================================
#  ENVIRONMENT TOGGLE
# =============================================================================
IS_TESTNET: bool = False

# =============================================================================
#  LOGGING
# =============================================================================
_fmt = logging.Formatter(
    fmt="%(asctime)s.%(msecs)03d [%(levelname)-8s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
_ch = logging.StreamHandler(sys.stdout)
_ch.setFormatter(_fmt)
_fh = logging.FileHandler("arb_bot.log", encoding="utf-8")
_fh.setFormatter(_fmt)

log = logging.getLogger("MEV-ARB")
log.setLevel(logging.INFO)
log.addHandler(_ch)
log.addHandler(_fh)

_TRADE_LOG_PATH = "trades.jsonl"

def _write_trade(record: dict) -> None:
    try:
        with open(_TRADE_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError as exc:
        log.warning("Trade journal write failed: %s", exc)

# =============================================================================
#  NETWORK CONFIGURATION
# =============================================================================
MAINNET_CHAIN_ID = 56
TESTNET_CHAIN_ID = 97

if IS_TESTNET:
    CHAIN_ID      = TESTNET_CHAIN_ID
    NETWORK_LABEL = "BSC TESTNET"
    USDT_ADDRESS = AsyncWeb3.to_checksum_address("0x337610d27c682E347C9cD60BD4b3b107C9d34dDd")
    WBNB_ADDRESS = AsyncWeb3.to_checksum_address("0xae13d989daC2f0dEbFf460aC112a837C89BAa7cd")
    PANCAKE_PAIR_ADDRESS = AsyncWeb3.to_checksum_address("0x0000000000000000000000000000000000000001")
    BISWAP_PAIR_ADDRESS = AsyncWeb3.to_checksum_address("0x0000000000000000000000000000000000000002")
    ARBITRAGE_CONTRACT_ADDR   = AsyncWeb3.to_checksum_address("0x0000000000000000000000000000000000000003")
    # Deploy a mirrored contract per DEPLOY.md §5 and set this address.
    # Leave as zero address to disable Direction B trading.
    ARBITRAGE_CONTRACT_ADDR_B = AsyncWeb3.to_checksum_address("0x0000000000000000000000000000000000000000")
else:
    CHAIN_ID      = MAINNET_CHAIN_ID
    NETWORK_LABEL = "BSC MAINNET"
    USDT_ADDRESS = AsyncWeb3.to_checksum_address("0x55d398326f99059fF775485246999027B3197955")
    WBNB_ADDRESS = AsyncWeb3.to_checksum_address("0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c")
    PANCAKE_PAIR_ADDRESS = AsyncWeb3.to_checksum_address("0x16b9a82891338f9bA80E2D6970FddA79D1eb0daE")
    BISWAP_PAIR_ADDRESS = AsyncWeb3.to_checksum_address("0x8840C6252e2e86e545dF58Bb66eb6f3d96C4BF5d")
    ARBITRAGE_CONTRACT_ADDR   = AsyncWeb3.to_checksum_address("0x0000000000000000000000000000000000000000")
    # Deploy a mirrored contract per DEPLOY.md §5 and set this address.
    # Leave as zero address to disable Direction B trading.
    ARBITRAGE_CONTRACT_ADDR_B = AsyncWeb3.to_checksum_address("0x0000000000000000000000000000000000000000")

_DIR_B_ENABLED = ARBITRAGE_CONTRACT_ADDR_B != AsyncWeb3.to_checksum_address("0x0000000000000000000000000000000000000000")

# =============================================================================
#  STRATEGY PARAMETERS
# =============================================================================
MIN_PROFIT_USDT_WEI  = int(0.5   * E18)
MAX_FLASH_USDT_WEI   = int(50_000 * E18)
GAS_LIMIT            = 650_000
TX_TIMEOUT_BLOCKS    = 3

BACKOFF_BASE_S  = 1.0
BACKOFF_FACTOR  = 2.0
BACKOFF_CAP_S   = 60.0
BACKOFF_JITTER  = 0.3

BLOCK_POLL_S         = 0.4
BLOCK_STREAM_TIMEOUT = 30

RESERVE_ERROR_LIMIT = 5
RESERVE_CACHE_TTL   = 0.5  # seconds – rate limiting

# =============================================================================
#  TRUE ABIs (copied from original audit v3.0)
# =============================================================================
ERC20_ABI = [
    {
        "name": "balanceOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "name": "decimals",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint8"}],
    },
]

PAIR_ABI = [
    {
        "name": "getReserves",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [
            {"name": "_reserve0", "type": "uint112"},
            {"name": "_reserve1", "type": "uint112"},
            {"name": "_blockTimestampLast", "type": "uint32"},
        ],
    },
    {
        "name": "token0",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "address"}],
    },
    {
        "name": "token1",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "address"}],
    },
]

ARBITRAGE_ABI = [
    {
        "name": "executeArbitrage",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [{"name": "usdtAmount", "type": "uint256"}],
        "outputs": [],
    },
    {
        "name": "ArbitrageExecuted",
        "type": "event",
        "anonymous": False,
        "inputs": [
            {"name": "blockNumber", "type": "uint256", "indexed": True},
            {"name": "usdtBorrowed", "type": "uint256", "indexed": False},
            {"name": "netProfit", "type": "uint256", "indexed": False},
        ],
    },
]

# =============================================================================
#  SECRETS & MULTI-RPC
# =============================================================================
load_dotenv()

_RAW_PK = os.getenv("PRIVATE_KEY", "").strip()
if not _RAW_PK:
    log.critical("[FATAL] PRIVATE_KEY not set in .env — aborting.")
    sys.exit(1)

_ENV_KEY = "WS_RPC_TESTNET" if IS_TESTNET else "WS_RPC_MAINNET"
_WS_URL_RAW = os.getenv(_ENV_KEY, "").strip()

def _validate_ws_url(url: str, env_key: str) -> str:
    if not url:
        raise EnvironmentError(f"[FATAL] '{env_key}' not set.")
    if url.startswith("https://") or url.startswith("http://"):
        raise EnvironmentError(f"[FATAL] HTTP not supported: {url[:60]}")
    if url.startswith("ws://") and not IS_TESTNET:
        raise EnvironmentError(f"[FATAL] Unencrypted ws:// on mainnet not allowed.")
    if not (url.startswith("wss://") or (url.startswith("ws://") and IS_TESTNET)):
        raise EnvironmentError(f"[FATAL] Invalid protocol: {url[:30]}")
    return url

_WS_URLS = [u.strip() for u in _WS_URL_RAW.split(",") if u.strip()]
_WS_URLS = [_validate_ws_url(u, _ENV_KEY) for u in _WS_URLS]
if not _WS_URLS:
    log.critical("[FATAL] No valid WebSocket URLs found in %s", _ENV_KEY)
    sys.exit(1)

# =============================================================================
#  AMM MATHEMATICS (unchanged, still correct)
# =============================================================================
def amt_out(amount_in: int, reserve_in: int, reserve_out: int, fee_bps: int = 997) -> int:
    if reserve_in == 0 or reserve_out == 0 or amount_in == 0:
        return 0
    in_with_fee = amount_in * fee_bps
    numerator = in_with_fee * reserve_out
    denominator = reserve_in * 1000 + in_with_fee
    return numerator // denominator

def repay_amount(borrowed: int, fee_bps: int = 997) -> int:
    numerator = borrowed * 1000
    return (numerator + fee_bps - 1) // fee_bps

def optimal_usdt_input(
    *,
    pk_usdt: int, pk_wbnb: int,
    bs_usdt: int, bs_wbnb: int,
    pk_fee: int = 997, bs_fee: int = 998,
    max_input: int,
) -> tuple[int, int]:
    def _profit(x: int) -> int:
        wbnb = amt_out(x, pk_usdt, pk_wbnb, pk_fee)
        if wbnb == 0:
            return -(2 ** 63)
        usdt_back = amt_out(wbnb, bs_wbnb, bs_usdt, bs_fee)
        return usdt_back - repay_amount(x, pk_fee)

    lo = E18
    hi = max_input
    if hi < lo:
        return 0, 0
    if _profit(lo) <= 0 and _profit(hi) <= 0:
        return 0, 0

    for _ in range(40):
        if lo >= hi:
            break
        mid = (lo + hi) // 2
        if _profit(mid + 1) > _profit(mid):
            lo = mid + 1
        else:
            hi = mid
    best_x = lo
    best_profit = _profit(best_x)
    if best_profit <= MIN_PROFIT_USDT_WEI:
        return 0, 0
    return best_x, best_profit

# =============================================================================
#  EXPONENTIAL BACKOFF
# =============================================================================
class ExponentialBackoff:
    def __init__(self, base: float = BACKOFF_BASE_S, factor: float = BACKOFF_FACTOR,
                 cap: float = BACKOFF_CAP_S, jitter: float = BACKOFF_JITTER) -> None:
        self._base = base
        self._factor = factor
        self._cap = cap
        self._jitter = jitter
        self._attempt = 0

    async def wait(self) -> None:
        raw_delay = min(self._base * (self._factor ** self._attempt), self._cap)
        jitter_delta = raw_delay * self._jitter * (2 * random.random() - 1)
        delay = max(0.1, raw_delay + jitter_delta)
        log.warning("Reconnect attempt #%d — backoff %.2f s", self._attempt + 1, delay)
        await asyncio.sleep(delay)
        self._attempt += 1

    def reset(self) -> None:
        self._attempt = 0

# =============================================================================
#  MAIN BOT CLASS (enhanced)
# =============================================================================
class ArbitrageBot:
    def __init__(self) -> None:
        self.w3: Optional[AsyncWeb3] = None
        self.account = None
        self.arb_contract = None
        self.arb_contract_b = None  # mirrored contract for Direction B (may be None)
        self.pancake_pair = None
        self.biswap_pair = None
        self.usdt_contract = None

        self._nonce_lock = asyncio.Lock()
        self._local_nonce: Optional[int] = None
        self._running = True
        self._last_block_ts = 0.0
        self._backoff = ExponentialBackoff()
        self._pancake_usdt_is_token0: Optional[bool] = None
        self._biswap_usdt_is_token0: Optional[bool] = None
        self._pending_txs: Dict[int, tuple[str, int]] = {}  # nonce -> (tx_hash, block)

        # Circuit breaker
        self._consecutive_reserve_errors = 0
        # Multi-RPC state
        self._ws_urls = _WS_URLS.copy()
        self._current_ws_idx = 0

        # Reserve cache (rate limiting)
        self._reserve_cache: Optional[tuple[tuple[int, int], tuple[int, int]]] = None
        self._reserve_cache_time = 0.0

        # Task management for graceful shutdown
        self._active_tasks: Set[asyncio.Task] = set()
        self._block_queue: Optional[asyncio.Queue] = None
        self._block_worker_task: Optional[asyncio.Task] = None
        self._receipt_poller_task: Optional[asyncio.Task] = None

        # Metrics
        if PROMETHEUS_AVAILABLE:
            self.tx_counter = Counter("mev_arb_tx_sent_total", "Transactions sent", ["direction"])
            self.profit_gauge = Gauge("mev_arb_profit_wei", "Expected profit in wei")
            self.scan_latency = Histogram("mev_arb_block_scan_us", "Block scan latency (microseconds)")
            self.reserve_error_counter = Counter("mev_arb_reserve_errors_total", "Reserve fetch errors")
            self.tx_success_counter = Counter("mev_arb_tx_success_total", "Successful arbitrage txs", ["direction"])
            self.tx_failure_counter = Counter("mev_arb_tx_failure_total", "Failed arbitrage txs", ["direction"])
            self.opportunity_counter = Counter("mev_arb_opportunities_found", "Opportunities found", ["direction"])
        else:
            self.tx_counter = Counter()
            self.profit_gauge = Gauge()
            self.scan_latency = Histogram()
            self.reserve_error_counter = Counter()
            self.tx_success_counter = Counter()
            self.tx_failure_counter = Counter()
            self.opportunity_counter = Counter()

    # -------------------------------------------------------------------------
    #  CONNECTION with round‑robin failover
    # -------------------------------------------------------------------------
    async def connect(self) -> bool:
        """Try each WebSocket URL in a round‑robin fashion."""
        for attempt in range(len(self._ws_urls)):
            idx = (self._current_ws_idx + attempt) % len(self._ws_urls)
            url = self._ws_urls[idx]
            try:
                log.info("Connecting WebSocket → %s", url)
                self.w3 = AsyncWeb3(AsyncWeb3.WebSocketProvider(url))
                self.w3.middleware_onion.inject(async_geth_poa_middleware, layer=0)

                if not await self.w3.is_connected():
                    log.error("WebSocket handshake failed for %s", url)
                    continue

                chain_id = await self.w3.eth.chain_id
                if chain_id != CHAIN_ID:
                    log.critical("Chain ID mismatch! Expected %d, got %d", CHAIN_ID, chain_id)
                    continue

                current_block = await self.w3.eth.block_number
                log.info("✓ Connected | %s | chain=%d | block=#%d | via %s",
                         NETWORK_LABEL, chain_id, current_block, url)

                self.account = self.w3.eth.account.from_key(_RAW_PK)
                log.info("Wallet: %s", self.account.address)

                self.arb_contract = self.w3.eth.contract(address=ARBITRAGE_CONTRACT_ADDR, abi=ARBITRAGE_ABI)
                # BUG FIX: use a separate contract handle for Direction B.
                # The Direction A contract has PancakeSwap as flash-swap source;
                # Direction B requires a mirrored deployment (DEPLOY.md §5).
                # Sending Direction B txs to the Direction A contract always reverts.
                self.arb_contract_b = (
                    self.w3.eth.contract(address=ARBITRAGE_CONTRACT_ADDR_B, abi=ARBITRAGE_ABI)
                    if _DIR_B_ENABLED else None
                )
                self.pancake_pair = self.w3.eth.contract(address=PANCAKE_PAIR_ADDRESS, abi=PAIR_ABI)
                self.biswap_pair = self.w3.eth.contract(address=BISWAP_PAIR_ADDRESS, abi=PAIR_ABI)
                self.usdt_contract = self.w3.eth.contract(address=USDT_ADDRESS, abi=ERC20_ABI)

                await self._verify_usdt_decimals()
                await self._cache_token_slots()

                # Check BNB balance for gas
                balance_wei = await self.w3.eth.get_balance(self.account.address)
                # BUG FIX: 0.1 * 10**18 uses float arithmetic and is not
                # exactly representable in IEEE 754. Use integer literal instead.
                if balance_wei < Wei(10**17):
                    log.warning("Low BNB balance: %.4f BNB (need at least 0.1)", balance_wei / 10**18)

                self._local_nonce = await self.w3.eth.get_transaction_count(self.account.address, "pending")
                log.info("Nonce synced: %d", self._local_nonce)

                self._backoff.reset()
                self._current_ws_idx = idx
                return True

            except EnvironmentError:
                raise
            except Exception as exc:
                log.error("Connection error on %s: %s", url, exc)
                continue

        log.critical("All WebSocket URLs failed.")
        return False

    async def _verify_usdt_decimals(self) -> None:
        decimals = await self.usdt_contract.functions.decimals().call()
        if decimals != 18:
            raise AssertionError(f"USDT decimals = {decimals}, expected 18.")
        log.info("✓ USDT decimals verified: 18")

    async def _cache_token_slots(self) -> None:
        t0_pancake, t0_biswap = await asyncio.gather(
            self.pancake_pair.functions.token0().call(),
            self.biswap_pair.functions.token0().call(),
        )
        self._pancake_usdt_is_token0 = (t0_pancake.lower() == USDT_ADDRESS.lower())
        self._biswap_usdt_is_token0 = (t0_biswap.lower() == USDT_ADDRESS.lower())
        log.info("Token slots | PancakeSwap USDT=token%d | BiSwap USDT=token%d",
                 0 if self._pancake_usdt_is_token0 else 1,
                 0 if self._biswap_usdt_is_token0 else 1)

    # -------------------------------------------------------------------------
    #  RESERVE FETCHING with cache & rate limiting
    # -------------------------------------------------------------------------
    async def fetch_reserves(self, force_refresh: bool = False) -> tuple[tuple[int, int], tuple[int, int]]:
        now = time.monotonic()
        if not force_refresh and self._reserve_cache and (now - self._reserve_cache_time) < RESERVE_CACHE_TTL:
            return self._reserve_cache

        results = await asyncio.gather(
            self.pancake_pair.functions.getReserves().call(),
            self.biswap_pair.functions.getReserves().call(),
            return_exceptions=True,
        )
        if isinstance(results[0], Exception):
            raise RuntimeError(f"PancakeSwap getReserves failed: {results[0]}")
        if isinstance(results[1], Exception):
            raise RuntimeError(f"BiSwap getReserves failed: {results[1]}")

        pk_r0, pk_r1, _ = results[0]
        bs_r0, bs_r1, _ = results[1]

        pk_usdt = pk_r0 if self._pancake_usdt_is_token0 else pk_r1
        pk_wbnb = pk_r1 if self._pancake_usdt_is_token0 else pk_r0
        bs_usdt = bs_r0 if self._biswap_usdt_is_token0 else bs_r1
        bs_wbnb = bs_r1 if self._biswap_usdt_is_token0 else bs_r0

        self._reserve_cache = ((pk_usdt, pk_wbnb), (bs_usdt, bs_wbnb))
        self._reserve_cache_time = now
        return self._reserve_cache

    # -------------------------------------------------------------------------
    #  GAS & NONCE (fixed lock safety)
    # -------------------------------------------------------------------------
    async def _build_gas_params(self, bump_factor: float = 1.0) -> dict[str, Any]:
        try:
            fee_hist = await self.w3.eth.fee_history(5, "latest", [80])
            base_fee = fee_hist["baseFeePerGas"][-1]
            tips = [r[0] for r in fee_hist["reward"] if r]
            avg_tip = sum(tips) // max(len(tips), 1)
            max_prio = int(avg_tip * 1.15 * bump_factor)
            max_fee = int((base_fee * 2 + max_prio) * bump_factor)
            return {"maxFeePerGas": Wei(max_fee), "maxPriorityFeePerGas": Wei(max_prio)}
        except Exception:
            gas_price = await self.w3.eth.gas_price
            boosted = int(gas_price * 1.25 * bump_factor)
            return {"gasPrice": Wei(boosted)}

    async def _next_nonce(self) -> int:
        """Thread‑safe nonce with proper exception handling."""
        async with self._nonce_lock:
            try:
                on_chain = await self.w3.eth.get_transaction_count(self.account.address, "pending")
                nonce = max(self._local_nonce or 0, on_chain)
                self._local_nonce = nonce + 1
                return nonce
            except Exception as exc:
                log.error("Failed to fetch nonce: %s", exc)
                # Re-raise to let caller handle reconnect
                raise

    async def _reset_nonce(self) -> None:
        async with self._nonce_lock:
            try:
                self._local_nonce = await self.w3.eth.get_transaction_count(self.account.address, "pending")
                log.warning("Nonce reset to %d", self._local_nonce)
            except Exception as exc:
                log.error("Could not reset nonce: %s", exc)
                self._local_nonce = None

    # -------------------------------------------------------------------------
    #  STUCK TRANSACTIONS
    # -------------------------------------------------------------------------
    async def _replace_stuck_tx(self, stuck_nonce: int, tx_hash: str) -> None:
        log.warning("TX stuck | nonce=%d | hash=%s | sending replacement…", stuck_nonce, tx_hash)
        try:
            gas_params = await self._build_gas_params(bump_factor=1.15)
            replacement = {
                "from": self.account.address,
                "to": self.account.address,
                "nonce": stuck_nonce,
                "gas": 21_000,
                "value": 0,
                "chainId": CHAIN_ID,
                **gas_params,
            }
            signed = self.account.sign_transaction(replacement)
            new_hash = await self.w3.eth.send_raw_transaction(signed.raw_transaction)
            log.info("Replacement TX sent | nonce=%d | hash=%s", stuck_nonce, new_hash.hex())
            self._pending_txs.pop(stuck_nonce, None)
            await self._reset_nonce()
        except Exception as exc:
            log.error("Failed to replace stuck tx nonce=%d: %s", stuck_nonce, exc)

    async def _check_stuck_transactions(self, current_block: int) -> None:
        stuck = [(nonce, tx_hash, sent_block) for nonce, (tx_hash, sent_block) in list(self._pending_txs.items())
                 if current_block - sent_block >= TX_TIMEOUT_BLOCKS]
        for nonce, tx_hash, _ in stuck:
            await self._replace_stuck_tx(nonce, tx_hash)

    # -------------------------------------------------------------------------
    #  TRANSACTION SENDING with simulation, gas estimate, and balance check
    # -------------------------------------------------------------------------
    async def _send_arbitrage_tx(self, usdt_amount: int, expected_profit: int,
                                 direction: str = "A",
                                 contract=None) -> Optional[str]:
        # BUG FIX: use the passed contract (caller is responsible for passing the
        # correct one). Direction A → self.arb_contract,
        # Direction B → self.arb_contract_b (mirrored deployment, DEPLOY.md §5).
        arb = contract or self.arb_contract
        contract_addr = arb.address
        try:
            # Check BNB balance first
            balance = await self.w3.eth.get_balance(self.account.address)
            if balance < Wei(GAS_LIMIT * 10 * 10**9):  # rough minimum
                log.error("Insufficient BNB balance: %.4f BNB", balance / E18)
                return None

            # Pre‑send simulation
            try:
                await arb.functions.executeArbitrage(usdt_amount).call(
                    {"from": self.account.address}
                )
            except Exception as sim_exc:
                log.warning("Simulation failed for amount=%.4f USDT: %s", usdt_amount / E18, sim_exc)
                return None

            nonce = await self._next_nonce()
            gas_params = await self._build_gas_params()
            current_block = await self.w3.eth.block_number

            tx = {
                "from": self.account.address,
                "to": contract_addr,
                "nonce": nonce,
                "gas": GAS_LIMIT,
                "chainId": CHAIN_ID,
                "value": 0,
                "data": arb.encodeABI(fn_name="executeArbitrage", args=[usdt_amount]),
                **gas_params,
            }

            # Estimate gas (optional but recommended)
            try:
                estimated_gas = await self.w3.eth.estimate_gas(tx)
                if estimated_gas > GAS_LIMIT:
                    log.warning("Estimated gas %d > limit %d, increasing limit", estimated_gas, GAS_LIMIT)
                    tx["gas"] = estimated_gas + 10000
            except Exception as gas_exc:
                log.warning("Gas estimation failed: %s – using fallback", gas_exc)

            signed = self.account.sign_transaction(tx)
            tx_hash = await self.w3.eth.send_raw_transaction(signed.raw_transaction)
            hex_hash = tx_hash.hex()

            self._pending_txs[nonce] = (hex_hash, current_block)

            log.info("TX SENT | nonce=%d | dir=%s | USDT_in=%.4f | profit=%.6f | hash=%s",
                     nonce, direction, usdt_amount / E18, expected_profit / E18, hex_hash)

            _write_trade({
                "ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "block": current_block,
                "nonce": nonce,
                "direction": direction,
                "usdt_in_wei": str(usdt_amount),
                "expected_profit": str(expected_profit),
                "tx_hash": hex_hash,
                "status": "sent",
            })

            self.tx_counter.labels(direction=direction).inc()
            self.profit_gauge.set(expected_profit)
            return hex_hash

        except Exception as exc:
            log.error("TX send failed: %s", exc)
            await self._reset_nonce()
            return None

    # -------------------------------------------------------------------------
    #  TRANSACTION RECEIPT MONITORING (new)
    # -------------------------------------------------------------------------
    async def _monitor_transaction_receipts(self) -> None:
        """Periodically poll receipts for pending transactions."""
        while self._running:
            await asyncio.sleep(3)  # check every 3 seconds
            if not self._pending_txs:
                continue
            for nonce, (tx_hash, sent_block) in list(self._pending_txs.items()):
                try:
                    receipt = await self.w3.eth.get_transaction_receipt(tx_hash)
                    if receipt is not None:
                        status = receipt.get("status", 0)
                        direction = "A"  # we don't store direction; we can infer from trade log
                        if status == 1:
                            log.info("TX SUCCESS | nonce=%d | hash=%s | gasUsed=%d",
                                     nonce, tx_hash, receipt.get("gasUsed", 0))
                            self.tx_success_counter.labels(direction="unknown").inc()
                        else:
                            log.warning("TX FAILED (revert) | nonce=%d | hash=%s", nonce, tx_hash)
                            self.tx_failure_counter.labels(direction="unknown").inc()
                        self._pending_txs.pop(nonce, None)
                except TransactionNotFound:
                    continue
                except Exception as e:
                    log.error("Error fetching receipt for %s: %s", tx_hash, e)

    # -------------------------------------------------------------------------
    #  BLOCK SCANNING with task queue (prevents task leak)
    # -------------------------------------------------------------------------
    async def scan_block(self, block_number: int) -> None:
        t0_ns = time.monotonic_ns()
        await self._check_stuck_transactions(block_number)

        try:
            (pk_usdt, pk_wbnb), (bs_usdt, bs_wbnb) = await self.fetch_reserves()
            self._consecutive_reserve_errors = 0
        except Exception as exc:
            self._consecutive_reserve_errors += 1
            self.reserve_error_counter.inc()
            if self._consecutive_reserve_errors >= RESERVE_ERROR_LIMIT:
                log.error("Reserve error limit reached, forcing reconnect.")
                raise ConnectionError("Reserve error limit") from exc
            log.warning("Block #%d | Reserve fetch error: %s", block_number, exc)
            return

        elapsed_us = (time.monotonic_ns() - t0_ns) // 1000
        self.scan_latency.observe(elapsed_us)

        # Log spread (fast path with floats)
        if pk_wbnb and bs_wbnb:
            pk_price_f = pk_usdt / pk_wbnb
            bs_price_f = bs_usdt / bs_wbnb
            spread_pct = abs(pk_price_f - bs_price_f) / max(pk_price_f, bs_price_f) * 100
        else:
            pk_price_f = bs_price_f = spread_pct = 0.0

        log.info("Block #%-10d | PCS=%.6f | BSW=%.6f | Δ=%.4f%% | scan=%dµs",
                 block_number, pk_price_f, bs_price_f, spread_pct, elapsed_us)

        max_flash_a = min(MAX_FLASH_USDT_WEI, pk_usdt // 3) if pk_usdt > 0 else 0
        max_flash_b = min(MAX_FLASH_USDT_WEI, bs_usdt // 3) if bs_usdt > 0 else 0

        # Direction A
        usdt_a, profit_a = optimal_usdt_input(
            pk_usdt=pk_usdt, pk_wbnb=pk_wbnb,
            bs_usdt=bs_usdt, bs_wbnb=bs_wbnb,
            pk_fee=997, bs_fee=998,
            max_input=max_flash_a,
        )
        if profit_a > 0:
            log.info("▶ DIR-A [PCS→BSW] | in=%.4f USDT | profit≈%.6f USDT",
                     usdt_a / E18, profit_a / E18)
            self.opportunity_counter.labels(direction="A").inc()
            await self._send_arbitrage_tx(usdt_a, profit_a, direction="A",
                                          contract=self.arb_contract)
            return

        # Direction B
        if not _DIR_B_ENABLED:
            log.debug("No opportunity on block #%d (Dir-B disabled — no contract_b)", block_number)
            return

        usdt_b, profit_b = optimal_usdt_input(
            pk_usdt=bs_usdt, pk_wbnb=bs_wbnb,
            bs_usdt=pk_usdt, bs_wbnb=pk_wbnb,
            pk_fee=998, bs_fee=997,
            max_input=max_flash_b,
        )
        if profit_b > 0:
            log.info("◀ DIR-B [BSW→PCS] | in=%.4f USDT | profit≈%.6f USDT",
                     usdt_b / E18, profit_b / E18)
            self.opportunity_counter.labels(direction="B").inc()
            # BUG FIX: Direction B must use the mirrored contract (DEPLOY.md §5),
            # not the Direction A contract. Sending to Direction A always reverts.
            await self._send_arbitrage_tx(usdt_b, profit_b, direction="B",
                                          contract=self.arb_contract_b)
            return

        log.debug("No opportunity on block #%d", block_number)

    async def _safe_scan_block(self, block_number: int) -> None:
        try:
            await self.scan_block(block_number)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("scan_block #%d raised: %s", block_number, exc, exc_info=True)

    # -------------------------------------------------------------------------
    #  BLOCK QUEUE WORKER (solves task leak)
    # -------------------------------------------------------------------------
    async def _block_worker(self) -> None:
        """Dedicated worker that processes blocks from a queue."""
        while self._running:
            try:
                block_number = await self._block_queue.get()
                await self._safe_scan_block(block_number)
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error("Block worker error: %s", e)

    async def _enqueue_block(self, block_number: int) -> None:
        """Put block number into the queue, non‑blocking."""
        if self._block_queue is not None:
            try:
                self._block_queue.put_nowait(block_number)
            except asyncio.QueueFull:
                log.warning("Block queue full, dropping block #%d", block_number)

    # -------------------------------------------------------------------------
    #  BLOCK LISTENER (push with queue)
    # -------------------------------------------------------------------------
    async def block_listener(self) -> None:
        # BUG FIX: cancel and await the previous worker task before creating a
        # new one. Without this, each reconnect spawns a new worker + new queue
        # while the old worker keeps running on the orphaned queue.
        if self._block_worker_task is not None and not self._block_worker_task.done():
            self._block_worker_task.cancel()
            await asyncio.gather(self._block_worker_task, return_exceptions=True)
            self._active_tasks.discard(self._block_worker_task)

        # Initialize queue and worker
        self._block_queue = asyncio.Queue(maxsize=10)
        self._block_worker_task = asyncio.create_task(self._block_worker())
        self._active_tasks.add(self._block_worker_task)

        last_block = await self.w3.eth.block_number
        self._last_block_ts = time.monotonic()
        log.info("Block listener active from block #%d", last_block)

        try:
            subscription = await self.w3.eth.subscribe("newHeads")
            log.info("✓ eth_subscribe active – push delivery.")
            # BUG FIX: wrap each __anext__ in wait_for so silence on the
            # stream is detected. The old code set _last_block_ts *before*
            # the timeout check, making the condition always False.
            while self._running:
                try:
                    header = await asyncio.wait_for(
                        subscription.__anext__(),
                        timeout=BLOCK_STREAM_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    raise ConnectionError("Subscription stream timeout — no block received.")
                except StopAsyncIteration:
                    log.warning("Subscription iterator exhausted — reconnecting.")
                    break
                bn = header.get("number") or await self.w3.eth.block_number
                if isinstance(bn, str):
                    bn = int(bn, 16)
                self._last_block_ts = time.monotonic()
                await self._enqueue_block(bn)
            return
        except AttributeError:
            log.warning("eth_subscribe not available – falling back to polling.")
        except Exception as exc:
            log.warning("eth_subscribe failed (%s) – polling fallback.", exc)

        # Polling fallback with queue
        log.info("Block polling mode (%.1f s interval).", BLOCK_POLL_S)
        while self._running:
            try:
                current = await self.w3.eth.block_number
                if current > last_block:
                    for bn in range(last_block + 1, current + 1):
                        await self._enqueue_block(bn)
                    last_block = current
                    self._last_block_ts = time.monotonic()
                if time.monotonic() - self._last_block_ts > BLOCK_STREAM_TIMEOUT:
                    raise ConnectionError("No new block – RPC stalled.")
                await asyncio.sleep(BLOCK_POLL_S)
            except asyncio.CancelledError:
                raise
            except (Web3Exception, ConnectionError, OSError) as exc:
                log.error("Block listener error: %s", exc)
                raise

    # -------------------------------------------------------------------------
    #  MAIN FOREVER LOOP with graceful shutdown
    # -------------------------------------------------------------------------
    async def run_forever(self) -> None:
        # Start receipt monitor
        self._receipt_poller_task = asyncio.create_task(self._monitor_transaction_receipts())
        self._active_tasks.add(self._receipt_poller_task)

        while self._running:
            try:
                if not await self.connect():
                    await self._backoff.wait()
                    continue
                await self.block_listener()
            except asyncio.CancelledError:
                log.info("Shutdown signal received.")
                break
            except (AssertionError, EnvironmentError) as exc:
                log.critical("Fatal error – no retry: %s", exc)
                break
            except Exception as exc:
                log.error("Transient error: %s – applying backoff.", exc, exc_info=True)
                await self._backoff.wait()
                # Rotate to next RPC URL
                self._current_ws_idx = (self._current_ws_idx + 1) % len(self._ws_urls)
                log.info("Switching to next RPC endpoint index %d", self._current_ws_idx)

        # Graceful shutdown: cancel all active tasks
        log.info("Shutting down, cancelling %d background tasks...", len(self._active_tasks))
        for task in self._active_tasks:
            task.cancel()
        await asyncio.gather(*self._active_tasks, return_exceptions=True)
        log.info("Bot stopped cleanly.")

# =============================================================================
#  ENTRY POINT
# =============================================================================
async def main() -> None:
    log.info("═" * 72)
    log.info("  MEV ARBITRAGE ENGINE  v3.2  [Production Grade]")
    log.info("  Network     : %s (chain %d)", NETWORK_LABEL, CHAIN_ID)
    log.info("  Multi‑RPC   : %d WebSocket endpoints", len(_WS_URLS))
    log.info("  Simulation  : eth_call + gas estimate + balance check")
    log.info("  Concurrency : Block queue (maxsize=10) + worker")
    log.info("  Metrics     : %s", "enabled on :9090" if PROMETHEUS_AVAILABLE else "disabled")
    log.info("═" * 72)

    if PROMETHEUS_AVAILABLE:
        start_http_server(9090)
        log.info("Prometheus metrics at http://0.0.0.0:9090/metrics")

    bot = ArbitrageBot()
    await bot.run_forever()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Interrupted by user — exiting.")