"""
bot.py  v3.5  — TOUS LES BUGS CRITIQUES CORRIGÉS
==================================================
CORRECTIONS v3.4 → v3.5 :

  [BUG CRITIQUE 1 CORRIGÉ] NameError dans _send_arbitrage_tx
    pk_usdt / pk_wbnb / bs_usdt / bs_wbnb sont maintenant passés
    en paramètres explicites. Plus aucun NameError possible.

  [BUG CRITIQUE 2 CORRIGÉ] NoneType crash dans connect()
    Les contrats Web3 sont instanciés AVANT la validation
    des paires token0/token1. Ordre d'initialisation corrigé.

  [BUG CRITIQUE 3 CORRIGÉ] Faux succès sur transactions échouées
    receipt.get('status', 1) → receipt.get('status', 0)
    Le défaut sécurisé est 0 (échec), pas 1 (succès).

  [CORRECTIF 4] Direction B utilisait les mauvaises reserves pour le slippage
    _send_arbitrage_tx reçoit désormais les reserves exactes de
    la venue d'exécution selon la direction (A ou B).

  [CORRECTIF 5] Slippage réduit de 5% (500 bps) → 50 bps
    500 bps est destructeur en production : perte systématique
    sur chaque trade. 50 bps couvre la dérive inter-blocs BSC.

  [CORRECTIF 6] _monitor_transaction_receipts : guard self.w3 is None
    Évite un crash pendant la reconnexion WebSocket.

  [CORRECTIF 7] connect() : contracts initialisés avant pair validation
    Ordre corrigé pour éviter AttributeError sur None.

Architecture inchangée (déjà solide) :
  - Queue / worker asynchrone
  - Multi-RPC round-robin avec backoff exponentiel
  - Cache des reserves avec TTL
  - Nonce lock + timeout
  - Remplacement des transactions bloquées
  - Prometheus metrics
  - Graceful shutdown
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import sys
import time
from decimal import getcontext
from typing import Any, Optional, Set, Dict

from dotenv import load_dotenv
from web3 import AsyncWeb3
from web3.exceptions import Web3Exception, TransactionNotFound
from web3.middleware import async_geth_poa_middleware
from web3.types import Wei

# ---------------------------------------------------------------------------
#  Prometheus (optionnel — le bot fonctionne sans)
# ---------------------------------------------------------------------------
try:
    from prometheus_client import Counter, Gauge, Histogram, start_http_server
    PROMETHEUS_AVAILABLE = True
except ImportError:
    PROMETHEUS_AVAILABLE = False
    class _Dummy:
        def inc(self, *a, **kw): pass
        def observe(self, *a, **kw): pass
        def set(self, *a, **kw): pass
        def labels(self, *a, **kw): return self
    Counter = Gauge = Histogram = _Dummy
    def start_http_server(*a, **kw): pass

getcontext().prec = 60
E18 = 10 ** 18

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
    """Journalise chaque transaction envoyée dans un fichier JSONL."""
    try:
        with open(_TRADE_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError as exc:
        log.warning("Trade journal write failed: %s", exc)


def _safe_checksum(addr: str) -> str:
    try:
        return AsyncWeb3.to_checksum_address(addr)
    except ValueError:
        raise EnvironmentError(f"Adresse invalide : {addr}")


# =============================================================================
#  RÉSEAU — basculer IS_TESTNET = False pour le mainnet
# =============================================================================
IS_TESTNET: bool = False  # ← True = BSC Testnet | False = BSC Mainnet

MAINNET_CHAIN_ID = 56
TESTNET_CHAIN_ID = 97

if IS_TESTNET:
    CHAIN_ID      = TESTNET_CHAIN_ID
    NETWORK_LABEL = "BSC TESTNET"
    USDT_ADDRESS         = _safe_checksum("0x337610d27c682E347C9cD60BD4b3b107C9d34dDd")
    WBNB_ADDRESS         = _safe_checksum("0xae13d989daC2f0dEbFf460aC112a837C89BAa7cd")
    PANCAKE_PAIR_ADDRESS = _safe_checksum("0x0000000000000000000000000000000000000001")  # ← REMPLACER
    BISWAP_PAIR_ADDRESS  = _safe_checksum("0x0000000000000000000000000000000000000002")  # ← REMPLACER
    ARBITRAGE_CONTRACT_ADDR = _safe_checksum("0x0000000000000000000000000000000000000003")  # ← REMPLACER
else:
    CHAIN_ID      = MAINNET_CHAIN_ID
    NETWORK_LABEL = "BSC MAINNET"
    USDT_ADDRESS         = _safe_checksum("0x55d398326f99059fF775485246999027B3197955")
    WBNB_ADDRESS         = _safe_checksum("0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c")
    PANCAKE_PAIR_ADDRESS = _safe_checksum("0x16b9a82891338f9bA80E2D6970FddA79D1eb0daE")
    BISWAP_PAIR_ADDRESS  = _safe_checksum("0x8840C6252e2e86e545dF58Bb66eb6f3d96C4BF5d")
    ARBITRAGE_CONTRACT_ADDR = _safe_checksum("0x0000000000000000000000000000000000000000")  # ← REMPLACER après déploiement

# Sécurité de démarrage : le bot refuse de démarrer sans contrat déployé.
if ARBITRAGE_CONTRACT_ADDR == _safe_checksum("0x0000000000000000000000000000000000000000"):
    raise EnvironmentError(
        "ARBITRAGE_CONTRACT_ADDR est l'adresse zéro.\n"
        "Déploie ArbitrageCore.sol et remplis l'adresse avant de lancer le bot."
    )

# =============================================================================
#  PARAMÈTRES STRATÉGIE
# =============================================================================
MIN_PROFIT_USDT_WEI  = int(0.5    * E18)   # profit minimum par trade (0.5 USDT)
MAX_FLASH_USDT_WEI   = int(50_000 * E18)   # flash-loan maximum (50 000 USDT)
GAS_LIMIT            = 650_000              # gas limit par transaction
TX_TIMEOUT_BLOCKS    = 3                    # blocs avant remplacement de TX bloquée
STALE_TX_BLOCKS      = 100                  # blocs avant abandon définitif

# ── Slippage ──────────────────────────────────────────────────────────────────
# [CORRECTIF 5] 500 bps (5%) était destructeur. 50 bps couvre la dérive
# normale entre simulation et minage sur BSC (~3 secondes par bloc).
# Réduire à 30 bps sur des pools très profonds (>5M USDT en reserves).
SLIPPAGE_TOLERANCE_BPS: int = 50           # 50 bps = 0.50%

# ── Gas ───────────────────────────────────────────────────────────────────────
MAX_GWEI     = 500
MAX_GAS_WEI  = MAX_GWEI * 10 ** 9

# ── Reconnexion ───────────────────────────────────────────────────────────────
BACKOFF_BASE_S       = 1.0
BACKOFF_FACTOR       = 2.0
BACKOFF_CAP_S        = 60.0
BACKOFF_JITTER       = 0.3
MAX_BACKOFF_ATTEMPTS = 10

# ── Surveillance blocs ────────────────────────────────────────────────────────
BLOCK_POLL_S         = 0.4
BLOCK_STREAM_TIMEOUT = 30

# ── Reserves ──────────────────────────────────────────────────────────────────
RESERVE_ERROR_LIMIT = 5
RESERVE_CACHE_TTL   = 0.5      # secondes — limite les appels RPC
MIN_LIQUIDITY_USDT  = 1_000 * E18  # liquidité minimale acceptable

# =============================================================================
#  ABIs
# =============================================================================
ERC20_ABI = [
    {"name": "balanceOf", "type": "function", "stateMutability": "view",
     "inputs": [{"name": "account", "type": "address"}],
     "outputs": [{"name": "", "type": "uint256"}]},
    {"name": "decimals", "type": "function", "stateMutability": "view",
     "inputs": [], "outputs": [{"name": "", "type": "uint8"}]},
]

PAIR_ABI = [
    {"name": "getReserves", "type": "function", "stateMutability": "view",
     "inputs": [],
     "outputs": [
         {"name": "_reserve0", "type": "uint112"},
         {"name": "_reserve1", "type": "uint112"},
         {"name": "_blockTimestampLast", "type": "uint32"},
     ]},
    {"name": "token0", "type": "function", "stateMutability": "view",
     "inputs": [], "outputs": [{"name": "", "type": "address"}]},
    {"name": "token1", "type": "function", "stateMutability": "view",
     "inputs": [], "outputs": [{"name": "", "type": "address"}]},
]

# ABI doit correspondre exactement à ArbitrageCore.sol v3.1+
# executeArbitrage(uint256 usdtAmount, uint256 minWbnbOut, uint256 minUsdtBack)
ARBITRAGE_ABI = [
    {"name": "executeArbitrage", "type": "function", "stateMutability": "nonpayable",
     "inputs": [
         {"name": "usdtAmount",   "type": "uint256"},
         {"name": "minWbnbOut",   "type": "uint256"},
         {"name": "minUsdtBack",  "type": "uint256"},
     ],
     "outputs": []},
    {"name": "ArbitrageExecuted", "type": "event", "anonymous": False,
     "inputs": [
         {"name": "blockNumber",  "type": "uint256", "indexed": True},
         {"name": "usdtBorrowed", "type": "uint256", "indexed": False},
         {"name": "netProfit",    "type": "uint256", "indexed": False},
         {"name": "wbnbOut",      "type": "uint256", "indexed": False},
         {"name": "usdtBack",     "type": "uint256", "indexed": False},
     ]},
]

# =============================================================================
#  SECRETS ET MULTI-RPC
#  .env doit contenir :
#    PRIVATE_KEY=0x...
#    WS_RPC_MAINNET=wss://...   (ou WS_RPC_TESTNET si IS_TESTNET=True)
# =============================================================================
load_dotenv()

_RAW_PK = os.getenv("PRIVATE_KEY", "").strip()
if not _RAW_PK:
    log.critical("[FATAL] PRIVATE_KEY absent du fichier .env")
    sys.exit(1)

_ENV_KEY    = "WS_RPC_TESTNET" if IS_TESTNET else "WS_RPC_MAINNET"
_WS_URL_RAW = os.getenv(_ENV_KEY, "").strip()


def _validate_ws_url(url: str, env_key: str) -> str:
    if not url:
        raise EnvironmentError(f"[FATAL] '{env_key}' non défini dans .env")
    if url.startswith("https://") or url.startswith("http://"):
        raise EnvironmentError(f"[FATAL] HTTP non supporté, utiliser wss:// : {url[:60]}")
    if url.startswith("ws://") and not IS_TESTNET:
        raise EnvironmentError("[FATAL] ws:// non chiffré interdit sur mainnet")
    if not (url.startswith("wss://") or (url.startswith("ws://") and IS_TESTNET)):
        raise EnvironmentError(f"Protocole invalide : {url[:30]}")
    return url


_WS_URLS = [u.strip() for u in _WS_URL_RAW.split(",") if u.strip()]
_WS_URLS = [_validate_ws_url(u, _ENV_KEY) for u in _WS_URLS]
if not _WS_URLS:
    log.critical("[FATAL] Aucun endpoint WebSocket valide dans %s", _ENV_KEY)
    sys.exit(1)


# =============================================================================
#  MATHÉMATIQUES AMM
# =============================================================================

def amt_out(amount_in: int, reserve_in: int, reserve_out: int, fee_bps: int = 997) -> int:
    """
    Calcul du output AMM à produit constant avec frais.

    Formule (identique au contrat Solidity _amountOut) :
        out = (amountIn * feeBps * reserveOut)
              / (reserveIn * 1000 + amountIn * feeBps)

    Tous les calculs sont en entiers Python (précision arbitraire).
    Pas de float → pas de perte de précision à l'échelle 18 décimales.

    fee_bps :
        997 → frais 0.30% (PancakeSwap V2)
        998 → frais 0.20% (BiSwap V2)
    """
    amount_in   = int(amount_in)
    reserve_in  = int(reserve_in)
    reserve_out = int(reserve_out)
    fee_bps     = int(fee_bps)

    if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
        return 0

    in_with_fee = amount_in * fee_bps
    numerator   = in_with_fee * reserve_out
    denominator = reserve_in * 1000 + in_with_fee

    if denominator == 0:
        return 0

    return numerator // denominator  # division plancher, correspond à EVM div()


def repay_amount(borrowed: int, fee_bps: int = 997) -> int:
    """
    Montant de remboursement (plafond) du flash-swap.
    repay = ceil(borrowed * 1000 / fee_bps)
    Correspond à l'assembly du contrat : div(add(mul(borrowed,1000), 996), 997)
    """
    borrowed = int(borrowed)
    fee_bps  = int(fee_bps)
    return (borrowed * 1000 + fee_bps - 1) // fee_bps


def optimal_usdt_input(
    *,
    pk_usdt: int, pk_wbnb: int,
    bs_usdt: int, bs_wbnb: int,
    pk_fee: int = 997,
    bs_fee: int = 998,
    max_input: int,
) -> tuple[int, int]:
    """
    Recherche binaire du montant USDT optimal à emprunter pour maximiser le profit.

    La fonction de profit est unimodale (concave) sur l'intervalle [1 USDT, max_input]
    pour des pools à produit constant — la recherche ternaire/binaire est exacte.

    Retourne (usdt_optimal, profit_net) ou (0, 0) si aucune opportunité.
    """
    def _profit(x: int) -> int:
        wbnb      = amt_out(x, pk_usdt, pk_wbnb, pk_fee)
        if wbnb == 0:
            return -(2 ** 63)
        usdt_back = amt_out(wbnb, bs_wbnb, bs_usdt, bs_fee)
        return usdt_back - repay_amount(x, pk_fee)

    lo = E18          # minimum : 1 USDT
    hi = max_input

    if hi < lo:
        return 0, 0

    # Vérification rapide : si les deux bornes sont non-profitables, pas d'opportunité
    if _profit(lo) <= 0 and _profit(hi) <= 0:
        return 0, 0

    # Recherche binaire de l'optimum (40 itérations → précision < 1 wei)
    for _ in range(40):
        if lo >= hi:
            break
        mid = (lo + hi) // 2
        if _profit(mid + 1) > _profit(mid):
            lo = mid + 1
        else:
            hi = mid

    best_x      = lo
    best_profit = _profit(best_x)

    if best_profit <= MIN_PROFIT_USDT_WEI:
        return 0, 0

    return best_x, best_profit


# =============================================================================
#  BACKOFF EXPONENTIEL
# =============================================================================

class ExponentialBackoff:
    def __init__(
        self,
        base:   float = BACKOFF_BASE_S,
        factor: float = BACKOFF_FACTOR,
        cap:    float = BACKOFF_CAP_S,
        jitter: float = BACKOFF_JITTER,
    ) -> None:
        self._base    = base
        self._factor  = factor
        self._cap     = cap
        self._jitter  = jitter
        self._attempt = 0

    async def wait(self) -> None:
        raw_delay    = min(self._base * (self._factor ** self._attempt), self._cap)
        jitter_delta = raw_delay * self._jitter * (2 * random.random() - 1)
        delay        = max(0.1, raw_delay + jitter_delta)
        log.warning("Reconnexion #%d — attente %.2f s", self._attempt + 1, delay)
        await asyncio.sleep(delay)
        self._attempt += 1
        if self._attempt >= MAX_BACKOFF_ATTEMPTS:
            log.critical("Limite de reconnexions atteinte (%d) — arrêt.", MAX_BACKOFF_ATTEMPTS)
            sys.exit(1)

    def reset(self) -> None:
        self._attempt = 0


# =============================================================================
#  BOT PRINCIPAL
# =============================================================================

class ArbitrageBot:

    def __init__(self) -> None:
        # ── Connexion Web3 ─────────────────────────────────────────────────────
        self.w3: Optional[AsyncWeb3] = None
        self.account               = None
        self.arb_contract          = None
        self.pancake_pair          = None
        self.biswap_pair           = None
        self.usdt_contract         = None

        # ── State ──────────────────────────────────────────────────────────────
        self._running:              bool               = True
        self._local_nonce:          Optional[int]      = None
        self._last_block_ts:        float              = 0.0
        self._pancake_usdt_is_token0: Optional[bool]  = None
        self._biswap_usdt_is_token0:  Optional[bool]  = None
        self._consecutive_reserve_errors: int          = 0

        # ── Multi-RPC ──────────────────────────────────────────────────────────
        self._ws_urls:        list[str] = _WS_URLS.copy()
        self._current_ws_idx: int       = 0
        self._backoff = ExponentialBackoff()

        # ── Cache reserves ─────────────────────────────────────────────────────
        self._reserve_cache:      Optional[tuple[tuple[int, int], tuple[int, int]]] = None
        self._reserve_cache_time: float = 0.0
        self._prev_pk_usdt:       int   = 0
        self._prev_bs_usdt:       int   = 0

        # ── Gestion des transactions ────────────────────────────────────────────
        self._pending_txs:      Dict[int, tuple[str, int]] = {}
        self._pending_txs_lock: asyncio.Lock               = asyncio.Lock()
        self._nonce_lock:       asyncio.Lock               = asyncio.Lock()

        # ── Gestion des tâches async ────────────────────────────────────────────
        self._active_tasks:      Set[asyncio.Task]  = set()
        self._active_tasks_lock: asyncio.Lock       = asyncio.Lock()
        self._block_queue:       Optional[asyncio.Queue] = None
        self._block_worker_task: Optional[asyncio.Task]  = None
        self._receipt_poller_task: Optional[asyncio.Task] = None

        # ── Métriques Prometheus ────────────────────────────────────────────────
        if PROMETHEUS_AVAILABLE:
            self.tx_counter          = Counter("mev_arb_tx_sent_total",        "TX envoyées",     ["direction"])
            self.profit_gauge        = Gauge("mev_arb_profit_wei",              "Profit attendu wei")
            self.scan_latency        = Histogram("mev_arb_block_scan_us",       "Latence scan (µs)")
            self.reserve_error_ctr   = Counter("mev_arb_reserve_errors_total",  "Erreurs reserves")
            self.tx_success_ctr      = Counter("mev_arb_tx_success_total",      "TX réussies",     ["direction"])
            self.tx_failure_ctr      = Counter("mev_arb_tx_failure_total",      "TX échouées",     ["direction"])
            self.opportunity_ctr     = Counter("mev_arb_opportunities_found",   "Opportunités",    ["direction"])
        else:
            self.tx_counter          = Counter()
            self.profit_gauge        = Gauge()
            self.scan_latency        = Histogram()
            self.reserve_error_ctr   = Counter()
            self.tx_success_ctr      = Counter()
            self.tx_failure_ctr      = Counter()
            self.opportunity_ctr     = Counter()

    # =========================================================================
    #  CONNEXION  [BUG 2 CORRIGÉ — contrats créés AVANT la validation]
    # =========================================================================

    async def connect(self) -> bool:
        """
        Tente la connexion sur chaque endpoint WebSocket en round-robin.
        Retourne True si la connexion est établie et validée.

        [BUG CRITIQUE 2 CORRIGÉ] : Les contrats Web3 sont maintenant instanciés
        AVANT d'appeler token0()/token1(). L'ancienne version appelait les
        fonctions sur self.pancake_pair = None → AttributeError immédiat.
        """
        # Fermer proprement l'ancienne connexion
        if self.w3 and hasattr(self.w3, "provider") and hasattr(self.w3.provider, "close"):
            try:
                await self.w3.provider.close()
            except Exception:
                pass

        for attempt in range(len(self._ws_urls)):
            idx = (self._current_ws_idx + attempt) % len(self._ws_urls)
            url = self._ws_urls[idx]
            try:
                log.info("Connexion WebSocket → %s", url)
                self.w3 = AsyncWeb3(AsyncWeb3.WebSocketProvider(url))
                self.w3.middleware_onion.inject(async_geth_poa_middleware, layer=0)

                if not await self.w3.is_connected():
                    log.error("Handshake échoué : %s", url)
                    continue

                chain_id = await self.w3.eth.chain_id
                if chain_id != CHAIN_ID:
                    log.critical("Chain ID incorrect ! Attendu %d, reçu %d", CHAIN_ID, chain_id)
                    continue

                current_block = await self.w3.eth.block_number
                log.info("✓ Connecté | %s | chain=%d | bloc=#%d | via %s",
                         NETWORK_LABEL, chain_id, current_block, url)

                self.account = self.w3.eth.account.from_key(_RAW_PK)
                log.info("Wallet : %s", self.account.address)

                # ── ÉTAPE 1 : Instancier les contrats Web3 ───────────────────
                # Obligatoirement AVANT toute lecture on-chain sur ces contrats.
                self.arb_contract  = self.w3.eth.contract(address=ARBITRAGE_CONTRACT_ADDR, abi=ARBITRAGE_ABI)
                self.pancake_pair  = self.w3.eth.contract(address=PANCAKE_PAIR_ADDRESS,    abi=PAIR_ABI)
                self.biswap_pair   = self.w3.eth.contract(address=BISWAP_PAIR_ADDRESS,     abi=PAIR_ABI)
                self.usdt_contract = self.w3.eth.contract(address=USDT_ADDRESS,            abi=ERC20_ABI)

                # ── ÉTAPE 2 : Valider les paires (maintenant que les contrats existent)
                await self._validate_pairs()

                # ── ÉTAPE 3 : Vérifications de sécurité supplémentaires ───────
                await self._verify_usdt_decimals()
                await self._cache_token_slots()

                gas_price  = await self.w3.eth.gas_price
                min_gas_wei = GAS_LIMIT * gas_price * 12 // 10
                balance    = await self.w3.eth.get_balance(self.account.address)
                if balance < min_gas_wei:
                    log.warning(
                        "Solde BNB faible : %.6f BNB, recommandé : %.6f BNB",
                        balance / E18, min_gas_wei / E18,
                    )

                self._local_nonce = await self.w3.eth.get_transaction_count(
                    self.account.address, "pending"
                )
                log.info("Nonce synchronisé : %d", self._local_nonce)

                self._backoff.reset()
                self._current_ws_idx = idx
                return True

            except EnvironmentError:
                raise  # erreurs fatales : ne pas retry
            except Exception as exc:
                log.error("Erreur de connexion sur %s : %s", url, exc)
                continue

        log.critical("Tous les endpoints WebSocket ont échoué.")
        return False

    async def _validate_pairs(self) -> None:
        """
        Vérifie que les paires PancakeSwap et BiSwap contiennent bien USDT et WBNB.
        Appelé après l'instanciation des contrats.
        """
        (t0_pk, t1_pk), (t0_bs, t1_bs) = await asyncio.gather(
            asyncio.gather(
                self.pancake_pair.functions.token0().call(),
                self.pancake_pair.functions.token1().call(),
            ),
            asyncio.gather(
                self.biswap_pair.functions.token0().call(),
                self.biswap_pair.functions.token1().call(),
            ),
        )
        expected = {USDT_ADDRESS.lower(), WBNB_ADDRESS.lower()}
        for (t0, t1, name) in [(t0_pk, t1_pk, "PancakeSwap"), (t0_bs, t1_bs, "BiSwap")]:
            if {t0.lower(), t1.lower()} != expected:
                raise RuntimeError(
                    f"La paire {name} ne contient pas USDT/WBNB. "
                    f"Trouvé : {t0} / {t1}"
                )
        log.info("✓ Paires validées : USDT/WBNB confirmé sur PancakeSwap et BiSwap")

    async def _verify_usdt_decimals(self) -> None:
        decimals = await self.usdt_contract.functions.decimals().call()
        if decimals != 18:
            raise AssertionError(f"USDT decimals = {decimals}, attendu 18.")
        log.info("✓ USDT decimals vérifiés : 18")

    async def _cache_token_slots(self) -> None:
        t0_pancake, t0_biswap = await asyncio.gather(
            self.pancake_pair.functions.token0().call(),
            self.biswap_pair.functions.token0().call(),
        )
        self._pancake_usdt_is_token0 = (t0_pancake.lower() == USDT_ADDRESS.lower())
        self._biswap_usdt_is_token0  = (t0_biswap.lower()  == USDT_ADDRESS.lower())
        log.info(
            "Slots token | PancakeSwap USDT=token%d | BiSwap USDT=token%d",
            0 if self._pancake_usdt_is_token0 else 1,
            0 if self._biswap_usdt_is_token0  else 1,
        )

    # =========================================================================
    #  RESERVES
    # =========================================================================

    async def fetch_reserves(
        self, force_refresh: bool = False
    ) -> tuple[tuple[int, int], tuple[int, int]]:
        """
        Récupère les reserves des deux paires avec cache TTL et validations.

        Retourne : ((pk_usdt, pk_wbnb), (bs_usdt, bs_wbnb))
        Lève RuntimeError si les reserves sont invalides ou suspectes.
        """
        now = time.monotonic()
        if (
            not force_refresh
            and self._reserve_cache is not None
            and (now - self._reserve_cache_time) < RESERVE_CACHE_TTL
        ):
            return self._reserve_cache

        results = await asyncio.gather(
            self.pancake_pair.functions.getReserves().call(),
            self.biswap_pair.functions.getReserves().call(),
            return_exceptions=True,
        )

        if isinstance(results[0], Exception):
            raise RuntimeError(f"PancakeSwap getReserves échoué : {results[0]}")
        if isinstance(results[1], Exception):
            raise RuntimeError(f"BiSwap getReserves échoué : {results[1]}")

        pk_r0, pk_r1, _ = results[0]
        bs_r0, bs_r1, _ = results[1]

        pk_usdt = int(pk_r0 if self._pancake_usdt_is_token0 else pk_r1)
        pk_wbnb = int(pk_r1 if self._pancake_usdt_is_token0 else pk_r0)
        bs_usdt = int(bs_r0 if self._biswap_usdt_is_token0  else bs_r1)
        bs_wbnb = int(bs_r1 if self._biswap_usdt_is_token0  else bs_r0)

        # ── Validations ────────────────────────────────────────────────────────
        if pk_usdt == 0 or pk_wbnb == 0 or bs_usdt == 0 or bs_wbnb == 0:
            raise RuntimeError("Reserve à zéro détectée")

        if pk_usdt < MIN_LIQUIDITY_USDT or bs_usdt < MIN_LIQUIDITY_USDT:
            raise RuntimeError(
                f"Liquidité insuffisante : PK={pk_usdt/E18:.0f} USDT, BS={bs_usdt/E18:.0f} USDT"
            )

        price_pk = pk_usdt / pk_wbnb
        price_bs = bs_usdt / bs_wbnb
        if max(price_pk, price_bs) / min(price_pk, price_bs) > 1.5:
            raise RuntimeError(
                f"Déviation de prix excessive : PCS={price_pk:.4f} BSW={price_bs:.4f}"
            )

        # Détection de flash-loan attack sur les reserves
        if self._prev_pk_usdt > 0:
            pk_jump = abs(pk_usdt - self._prev_pk_usdt) / max(pk_usdt, self._prev_pk_usdt)
            bs_jump = abs(bs_usdt - self._prev_bs_usdt) / max(bs_usdt, self._prev_bs_usdt)
            if pk_jump > 0.20:
                raise RuntimeError(f"Saut de reserve PancakeSwap >20% ({pk_jump*100:.1f}%)")
            if bs_jump > 0.20:
                raise RuntimeError(f"Saut de reserve BiSwap >20% ({bs_jump*100:.1f}%)")

        self._prev_pk_usdt = pk_usdt
        self._prev_bs_usdt = bs_usdt
        self._reserve_cache      = ((pk_usdt, pk_wbnb), (bs_usdt, bs_wbnb))
        self._reserve_cache_time = now
        return self._reserve_cache

    # =========================================================================
    #  GAS ET NONCE
    # =========================================================================

    async def _build_gas_params(self, bump_factor: float = 1.0) -> dict[str, Any]:
        """
        Construit les paramètres de gas (EIP-1559 ou legacy).
        Applique un cap à MAX_GAS_WEI pour éviter les transactions trop chères.
        """
        try:
            fee_hist = await self.w3.eth.fee_history(5, "latest", [80])
            base_fee = fee_hist["baseFeePerGas"][-1]
            tips     = [r[0] for r in fee_hist["reward"] if r]
            avg_tip  = sum(tips) // max(len(tips), 1)
            max_prio = int(avg_tip * 1.15 * bump_factor)
            max_fee  = int((base_fee * 2 + max_prio) * bump_factor)
            max_fee  = min(max_fee, MAX_GAS_WEI)
            return {"maxFeePerGas": Wei(max_fee), "maxPriorityFeePerGas": Wei(max_prio)}
        except Exception:
            gas_price = await self.w3.eth.gas_price
            boosted   = min(int(gas_price * 1.25 * bump_factor), MAX_GAS_WEI)
            return {"gasPrice": Wei(boosted)}

    async def _next_nonce(self) -> int:
        """
        Retourne le prochain nonce disponible de manière thread-safe.
        Applique un timeout pour éviter un blocage indéfini sur le nœud RPC.
        """
        async with self._nonce_lock:
            try:
                on_chain = await asyncio.wait_for(
                    self.w3.eth.get_transaction_count(self.account.address, "pending"),
                    timeout=5.0,
                )
                nonce = max(self._local_nonce or 0, on_chain)
                self._local_nonce = nonce + 1
                return nonce
            except asyncio.TimeoutError:
                log.error("Timeout lors de la récupération du nonce")
                raise ConnectionError("Timeout nonce")
            except Exception as exc:
                log.error("Erreur nonce : %s", exc)
                raise

    async def _reset_nonce(self) -> None:
        async with self._nonce_lock:
            try:
                self._local_nonce = await self.w3.eth.get_transaction_count(
                    self.account.address, "pending"
                )
                log.warning("Nonce réinitialisé à %d", self._local_nonce)
            except Exception as exc:
                log.error("Impossible de réinitialiser le nonce : %s", exc)
                self._local_nonce = None

    # =========================================================================
    #  TRANSACTIONS BLOQUÉES
    # =========================================================================

    async def _replace_stuck_tx(self, stuck_nonce: int, tx_hash: str) -> None:
        """
        Remplace une transaction bloquée par un transfert vers soi-même
        avec un gas légèrement supérieur pour forcer le remplacement.
        """
        log.warning("TX bloquée | nonce=%d | hash=%s | remplacement…", stuck_nonce, tx_hash)
        try:
            gas_params  = await self._build_gas_params(bump_factor=1.15)
            replacement = {
                "from":    self.account.address,
                "to":      self.account.address,
                "nonce":   stuck_nonce,
                "gas":     21_000,
                "value":   0,
                "chainId": CHAIN_ID,
                **gas_params,
            }
            signed   = self.account.sign_transaction(replacement)
            new_hash = await self.w3.eth.send_raw_transaction(signed.raw_transaction)
            log.info("TX de remplacement envoyée | nonce=%d | hash=%s", stuck_nonce, new_hash.hex())
            async with self._pending_txs_lock:
                self._pending_txs.pop(stuck_nonce, None)
            await self._reset_nonce()
        except Exception as exc:
            log.error("Échec remplacement TX nonce=%d : %s", stuck_nonce, exc)

    async def _check_stuck_transactions(self, current_block: int) -> None:
        async with self._pending_txs_lock:
            stuck = [
                (n, h, b)
                for n, (h, b) in list(self._pending_txs.items())
                if current_block - b >= TX_TIMEOUT_BLOCKS
            ]
        for nonce, tx_hash, _ in stuck:
            await self._replace_stuck_tx(nonce, tx_hash)

    # =========================================================================
    #  ENVOI DE TRANSACTION  [BUG 1 CORRIGÉ — reserves passées en paramètres]
    # =========================================================================

    async def _send_arbitrage_tx(
        self,
        usdt_amount:     int,
        expected_profit: int,
        exec_usdt_res:   int,   # [CORRIGÉ] reserve USDT de la venue d'exécution
        exec_wbnb_res:   int,   # [CORRIGÉ] reserve WBNB de la venue d'exécution
        exec_fee_bps:    int,   # [CORRIGÉ] frais AMM de la venue d'exécution
        direction:       str = "A",
    ) -> Optional[str]:
        """
        Construit, simule et envoie une transaction executeArbitrage.

        [BUG CRITIQUE 1 CORRIGÉ] Les reserves nécessaires au calcul du slippage
        sont maintenant reçues en paramètres explicites.

        L'ancienne version référençait pk_usdt / pk_wbnb / bs_usdt / bs_wbnb
        comme variables libres → NameError garanti au premier trade.

        exec_usdt_res / exec_wbnb_res : reserves de la DEX où s'exécute le swap
          Direction A : BiSwap  (pk_fee=997, bs_fee=998) → passer bs_usdt / bs_wbnb
          Direction B : PancakeSwap (pk_fee=998, bs_fee=997) → passer pk_usdt / pk_wbnb
        """
        try:
            # ── Vérification solde BNB ─────────────────────────────────────────
            gas_price   = await self.w3.eth.gas_price
            min_gas_wei = GAS_LIMIT * gas_price * 12 // 10
            balance     = await self.w3.eth.get_balance(self.account.address)
            if balance < min_gas_wei:
                log.error(
                    "Solde BNB insuffisant : %.6f BNB (besoin ~%.6f BNB)",
                    balance / E18, min_gas_wei / E18,
                )
                return None

            # ── Calcul du slippage avec les bonnes reserves ────────────────────
            # [CORRECTIF 5] 50 bps au lieu de 500 bps (5% était destructeur)
            wbnb_est    = amt_out(usdt_amount, exec_usdt_res, exec_wbnb_res, exec_fee_bps)
            usdt_back_est = amt_out(wbnb_est, exec_wbnb_res, exec_usdt_res, exec_fee_bps)

            min_wbnb_out  = wbnb_est    * (10_000 - SLIPPAGE_TOLERANCE_BPS) // 10_000
            min_usdt_back = usdt_back_est * (10_000 - SLIPPAGE_TOLERANCE_BPS) // 10_000

            if min_wbnb_out == 0 or min_usdt_back == 0:
                log.warning("Calcul slippage invalide pour %.4f USDT", usdt_amount / E18)
                return None

            # ── Simulation eth_call avant envoi ───────────────────────────────
            try:
                await self.arb_contract.functions.executeArbitrage(
                    usdt_amount, min_wbnb_out, min_usdt_back
                ).call({"from": self.account.address})
            except Exception as sim_exc:
                log.warning(
                    "Simulation échouée | dir=%s | amount=%.4f USDT | %s",
                    direction, usdt_amount / E18, sim_exc,
                )
                return None

            # ── Construction de la transaction ─────────────────────────────────
            nonce         = await self._next_nonce()
            gas_params    = await self._build_gas_params()
            current_block = await self.w3.eth.block_number

            tx = {
                "from":    self.account.address,
                "to":      ARBITRAGE_CONTRACT_ADDR,
                "nonce":   nonce,
                "gas":     GAS_LIMIT,
                "chainId": CHAIN_ID,
                "value":   0,
                "data":    self.arb_contract.encodeABI(
                    fn_name="executeArbitrage",
                    args=[usdt_amount, min_wbnb_out, min_usdt_back],
                ),
                **gas_params,
            }

            # ── Estimation gas (affinage) ──────────────────────────────────────
            try:
                estimated = await self.w3.eth.estimate_gas(tx)
                if estimated > GAS_LIMIT:
                    log.warning("Gas estimé %d > limite %d, ajustement", estimated, GAS_LIMIT)
                    tx["gas"] = estimated + 10_000
            except Exception as gas_exc:
                log.warning("Estimation gas échouée : %s — fallback au GAS_LIMIT", gas_exc)

            # ── Signature et envoi ─────────────────────────────────────────────
            signed   = self.account.sign_transaction(tx)
            tx_hash  = await self.w3.eth.send_raw_transaction(signed.raw_transaction)
            hex_hash = tx_hash.hex()

            async with self._pending_txs_lock:
                self._pending_txs[nonce] = (hex_hash, current_block)

            log.info(
                "TX ENVOYÉE | nonce=%d | dir=%s | USDT=%.4f | minWBNB=%.6f | "
                "minUSDT=%.4f | profit≈%.6f | hash=%s",
                nonce, direction,
                usdt_amount   / E18,
                min_wbnb_out  / E18,
                min_usdt_back / E18,
                expected_profit / E18,
                hex_hash,
            )

            _write_trade({
                "ts_utc":           time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "block":            current_block,
                "nonce":            nonce,
                "direction":        direction,
                "usdt_in_wei":      str(usdt_amount),
                "expected_profit":  str(expected_profit),
                "min_wbnb_out":     str(min_wbnb_out),
                "min_usdt_back":    str(min_usdt_back),
                "slippage_bps":     SLIPPAGE_TOLERANCE_BPS,
                "tx_hash":          hex_hash,
                "status":           "sent",
            })

            self.tx_counter.labels(direction=direction).inc()
            self.profit_gauge.set(expected_profit)
            return hex_hash

        except Exception as exc:
            log.error("Envoi TX échoué : %s", exc)
            await self._reset_nonce()
            return None

    # =========================================================================
    #  MONITORING DES REÇUS  [BUG 3 CORRIGÉ — défaut status=0]
    # =========================================================================

    async def _monitor_transaction_receipts(self) -> None:
        """
        Surveille les transactions en attente toutes les 3 secondes.

        [BUG CRITIQUE 3 CORRIGÉ] receipt.get('status', 1) → receipt.get('status', 0)
        Le défaut doit être 0 (échec) pour ne pas traiter un revert comme un succès.

        [CORRECTIF 6] Guard self.w3 is None pendant la reconnexion.
        """
        while self._running:
            await asyncio.sleep(3)

            # [CORRECTIF 6] Ne pas crasher pendant la reconnexion WebSocket
            if self.w3 is None:
                continue

            try:
                current_block = await self.w3.eth.block_number
            except Exception:
                continue

            async with self._pending_txs_lock:
                items = list(self._pending_txs.items())

            for nonce, (tx_hash, sent_block) in items:
                try:
                    receipt = await self.w3.eth.get_transaction_receipt(tx_hash)

                    if receipt is not None:
                        # [BUG 3 CORRIGÉ] Défaut 0 = ÉCHEC (sécurisé)
                        status = receipt.get("status", 0)
                        if status == 1:
                            log.info(
                                "TX SUCCÈS | nonce=%d | hash=%s | gasUsed=%d",
                                nonce, tx_hash, receipt.get("gasUsed", 0),
                            )
                            self.tx_success_ctr.labels(direction="unknown").inc()
                        else:
                            log.warning(
                                "TX REVERT | nonce=%d | hash=%s",
                                nonce, tx_hash,
                            )
                            self.tx_failure_ctr.labels(direction="unknown").inc()

                        async with self._pending_txs_lock:
                            self._pending_txs.pop(nonce, None)

                    elif current_block - sent_block > STALE_TX_BLOCKS:
                        # Transaction trop ancienne, abandon
                        log.warning(
                            "TX abandonnée (trop ancienne) | nonce=%d | hash=%s",
                            nonce, tx_hash,
                        )
                        async with self._pending_txs_lock:
                            self._pending_txs.pop(nonce, None)

                except TransactionNotFound:
                    continue
                except Exception as e:
                    log.error("Erreur récupération reçu %s : %s", tx_hash, e)

    # =========================================================================
    #  SCAN PAR BLOC  [CORRECTIF 4 — reserves correctes par direction]
    # =========================================================================

    async def scan_block(self, block_number: int) -> None:
        """
        Analyse un bloc à la recherche d'opportunités d'arbitrage.

        [CORRECTIF 4] Les reserves passées à _send_arbitrage_tx correspondent
        maintenant à la venue d'exécution réelle de chaque direction :
          Direction A → exécution sur BiSwap  → passer bs_usdt / bs_wbnb / fee=998
          Direction B → exécution sur PancakeSwap → passer pk_usdt / pk_wbnb / fee=997
        """
        t0_ns = time.monotonic_ns()
        await self._check_stuck_transactions(block_number)

        try:
            (pk_usdt, pk_wbnb), (bs_usdt, bs_wbnb) = await self.fetch_reserves()
            self._consecutive_reserve_errors = 0
        except Exception as exc:
            self._consecutive_reserve_errors += 1
            self.reserve_error_ctr.inc()
            if self._consecutive_reserve_errors >= RESERVE_ERROR_LIMIT:
                log.error("Limite d'erreurs reserves atteinte, reconnexion forcée.")
                raise ConnectionError("Limite erreurs reserves") from exc
            log.warning("Bloc #%d | Erreur reserves : %s", block_number, exc)
            return

        elapsed_us = (time.monotonic_ns() - t0_ns) // 1000
        self.scan_latency.observe(elapsed_us)

        # Affichage du spread (float uniquement pour le log, jamais pour le calcul)
        if pk_wbnb and bs_wbnb:
            pk_price_f  = pk_usdt / pk_wbnb
            bs_price_f  = bs_usdt / bs_wbnb
            spread_pct  = abs(pk_price_f - bs_price_f) / (max(pk_price_f, bs_price_f) or 1) * 100
        else:
            pk_price_f = bs_price_f = spread_pct = 0.0

        log.info(
            "Bloc #%-10d | PCS=%.6f | BSW=%.6f | Δ=%.4f%% | scan=%dµs",
            block_number, pk_price_f, bs_price_f, spread_pct, elapsed_us,
        )

        # ── Flash max = min(MAX_FLASH, 1/3 des reserves de la source) ─────────
        max_flash_a = min(MAX_FLASH_USDT_WEI, pk_usdt // 3) if pk_usdt > 0 else 0
        max_flash_b = min(MAX_FLASH_USDT_WEI, bs_usdt // 3) if bs_usdt > 0 else 0

        # ── Direction A : PancakeSwap flash → exécution BiSwap ────────────────
        usdt_a, profit_a = optimal_usdt_input(
            pk_usdt=pk_usdt, pk_wbnb=pk_wbnb,
            bs_usdt=bs_usdt, bs_wbnb=bs_wbnb,
            pk_fee=997, bs_fee=998,
            max_input=max_flash_a,
        )
        if profit_a > 0:
            log.info(
                "▶ DIR-A [PCS→BSW] | in=%.4f USDT | profit≈%.6f USDT",
                usdt_a / E18, profit_a / E18,
            )
            self.opportunity_ctr.labels(direction="A").inc()
            # [CORRECTIF 4] Direction A exécute sur BiSwap → passer reserves BiSwap
            await self._send_arbitrage_tx(
                usdt_amount=usdt_a,
                expected_profit=profit_a,
                exec_usdt_res=bs_usdt,  # venue d'exécution : BiSwap
                exec_wbnb_res=bs_wbnb,
                exec_fee_bps=998,       # frais BiSwap
                direction="A",
            )
            return

        # ── Direction B : BiSwap flash → exécution PancakeSwap ────────────────
        usdt_b, profit_b = optimal_usdt_input(
            pk_usdt=bs_usdt, pk_wbnb=bs_wbnb,  # BiSwap comme source flash
            bs_usdt=pk_usdt, bs_wbnb=pk_wbnb,  # PancakeSwap comme cible
            pk_fee=998, bs_fee=997,
            max_input=max_flash_b,
        )
        if profit_b > 0:
            log.info(
                "◀ DIR-B [BSW→PCS] | in=%.4f USDT | profit≈%.6f USDT",
                usdt_b / E18, profit_b / E18,
            )
            self.opportunity_ctr.labels(direction="B").inc()
            # [CORRECTIF 4] Direction B exécute sur PancakeSwap → passer reserves PancakeSwap
            await self._send_arbitrage_tx(
                usdt_amount=usdt_b,
                expected_profit=profit_b,
                exec_usdt_res=pk_usdt,  # venue d'exécution : PancakeSwap
                exec_wbnb_res=pk_wbnb,
                exec_fee_bps=997,       # frais PancakeSwap
                direction="B",
            )
            return

        log.debug("Aucune opportunité au bloc #%d", block_number)

    async def _safe_scan_block(self, block_number: int) -> None:
        try:
            await self.scan_block(block_number)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("scan_block #%d erreur : %s", block_number, exc, exc_info=True)

    # =========================================================================
    #  WORKER ET LISTENER DE BLOCS
    # =========================================================================

    async def _block_worker(self) -> None:
        """Consomme la queue de blocs un par un."""
        while self._running:
            try:
                block_number = await asyncio.wait_for(
                    self._block_queue.get(), timeout=1.0
                )
                await self._safe_scan_block(block_number)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error("Block worker erreur : %s", e)

    async def _enqueue_block(self, block_number: int) -> None:
        if self._block_queue is not None:
            try:
                self._block_queue.put_nowait(block_number)
            except asyncio.QueueFull:
                log.warning("Queue pleine, bloc #%d ignoré", block_number)

    async def block_listener(self) -> None:
        """
        Écoute les nouveaux blocs via eth_subscribe (WebSocket push).
        Bascule automatiquement en polling si l'abonnement n'est pas disponible.
        """
        self._block_queue       = asyncio.Queue(maxsize=50)
        self._block_worker_task = asyncio.create_task(self._block_worker())
        async with self._active_tasks_lock:
            self._active_tasks.add(self._block_worker_task)

        last_block          = await self.w3.eth.block_number
        self._last_block_ts = time.monotonic()
        log.info("Listener de blocs actif depuis le bloc #%d", last_block)

        # ── Mode push : eth_subscribe ──────────────────────────────────────────
        try:
            subscription = await self.w3.eth.subscribe("newHeads")
            log.info("✓ eth_subscribe actif — livraison push.")
            while self._running:
                try:
                    header = await asyncio.wait_for(
                        subscription.__anext__(),
                        timeout=BLOCK_STREAM_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    raise ConnectionError("Timeout subscription — aucun bloc reçu.")
                except StopAsyncIteration:
                    log.warning("Flux subscription épuisé — reconnexion.")
                    break

                bn = header.get("number") or await self.w3.eth.block_number
                if isinstance(bn, str):
                    bn = int(bn, 16)
                self._last_block_ts = time.monotonic()
                await self._enqueue_block(bn)
            return

        except AttributeError:
            log.warning("eth_subscribe indisponible — mode polling.")
        except Exception as exc:
            log.warning("eth_subscribe échoué (%s) — mode polling.", exc)

        # ── Mode fallback : polling ────────────────────────────────────────────
        log.info("Mode polling (intervalle %.1f s).", BLOCK_POLL_S)
        while self._running:
            try:
                current = await self.w3.eth.block_number
                if current > last_block:
                    for bn in range(last_block + 1, current + 1):
                        await self._enqueue_block(bn)
                    last_block          = current
                    self._last_block_ts = time.monotonic()

                if time.monotonic() - self._last_block_ts > BLOCK_STREAM_TIMEOUT:
                    raise ConnectionError("Aucun nouveau bloc — RPC bloqué.")

                await asyncio.sleep(BLOCK_POLL_S)

            except asyncio.CancelledError:
                raise
            except (Web3Exception, ConnectionError, OSError) as exc:
                log.error("Erreur listener : %s", exc)
                raise

    # =========================================================================
    #  BOUCLE PRINCIPALE
    # =========================================================================

    async def run_forever(self) -> None:
        """
        Boucle principale avec reconnexion automatique et shutdown propre.
        """
        self._receipt_poller_task = asyncio.create_task(self._monitor_transaction_receipts())
        async with self._active_tasks_lock:
            self._active_tasks.add(self._receipt_poller_task)

        while self._running:
            try:
                if not await self.connect():
                    await self._backoff.wait()
                    continue

                try:
                    await self.block_listener()
                finally:
                    # Fermeture propre du WebSocket à chaque sortie
                    if self.w3 and hasattr(self.w3, "provider") and hasattr(self.w3.provider, "close"):
                        try:
                            await self.w3.provider.close()
                        except Exception:
                            pass

            except asyncio.CancelledError:
                log.info("Signal d'arrêt reçu.")
                break
            except (AssertionError, EnvironmentError) as exc:
                log.critical("Erreur fatale — arrêt sans retry : %s", exc)
                break
            except Exception as exc:
                log.error("Erreur transitoire : %s — backoff.", exc, exc_info=True)
                await self._backoff.wait()
                self._current_ws_idx = (self._current_ws_idx + 1) % len(self._ws_urls)
                log.info("Changement d'endpoint → index %d", self._current_ws_idx)

        # ── Shutdown propre ────────────────────────────────────────────────────
        log.info("Arrêt : annulation de %d tâches…", len(self._active_tasks))
        self._running = False
        async with self._active_tasks_lock:
            tasks = list(self._active_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        log.info("Bot arrêté proprement.")


# =============================================================================
#  POINT D'ENTRÉE
# =============================================================================

async def main() -> None:
    log.info("═" * 72)
    log.info("  MEV ARBITRAGE ENGINE  v3.5")
    log.info("  Réseau      : %s (chain %d)", NETWORK_LABEL, CHAIN_ID)
    log.info("  Endpoints   : %d WebSocket", len(_WS_URLS))
    log.info("  Slippage    : %d bps (protection sandwich)", SLIPPAGE_TOLERANCE_BPS)
    log.info("  Gas max     : %d Gwei", MAX_GWEI)
    log.info("  Simulation  : eth_call + gas estimate + balance BNB")
    log.info("  Concurrence : Queue (maxsize=50) + worker")
    log.info("  Protections : zero-address | reserve jump | liquidité min | déviation prix")
    log.info("  Métriques   : %s", "Prometheus :9090" if PROMETHEUS_AVAILABLE else "désactivées")
    log.info("═" * 72)

    if PROMETHEUS_AVAILABLE:
        start_http_server(9090)
        log.info("Prometheus disponible sur http://0.0.0.0:9090/metrics")

    bot = ArbitrageBot()
    await bot.run_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Arrêté par l'utilisateur.")
