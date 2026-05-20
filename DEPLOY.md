# MEV Arbitrage — Deployment & Infrastructure Guide  v3.0

---

## § 1 — Architecture Overview

```
[Python bot.py]
      │  wss:// WebSocket
      ▼
[BSC RPC Node]  ─── eth_subscribe("newHeads") ──► per-block scan
      │
      │  eth_sendRawTransaction
      ▼
[ArbitrageCore.sol on BSC]
      │  flash-swap trigger
      ▼
[PancakeSwap V2 Pair] ──── pancakeV2Call callback ────►
                                                        │ USDT→WBNB→USDT
                                                       [BiSwap V2 Pair]
                                                        │
                                                        ▼
                                              profit invariant check
                                         (revert(0,0) if unprofitable)
```

---

## § 2 — Smart Contract Deployment

### Constructor Arguments

| Parameter    | Type      | Mainnet Value                                | Notes                         |
|--------------|-----------|----------------------------------------------|-------------------------------|
| `_usdt`      | `address` | `0x55d398326f99059fF775485246999027B3197955` | BSC USDT — 18 decimals        |
| `_wbnb`      | `address` | `0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c` | Wrapped BNB                   |
| `_pancakePair`| `address`| `0x16b9a82891338f9bA80E2D6970FddA79D1eb0daE` | PancakeSwap V2 USDT/WBNB pair |
| `_biswapPair`| `address` | `0x8840C6252e2e86e545dF58Bb66eb6f3d96C4BF5d` | BiSwap V2 USDT/WBNB pair      |
| `_minProfit` | `uint256` | `500000000000000000`                         | = 0.5 USDT (18-decimal wei)   |

### Deploy with Foundry
```bash
forge create src/ArbitrageCore.sol:ArbitrageCore \
  --rpc-url $BSC_RPC \
  --private-key $PRIVATE_KEY \
  --constructor-args \
    0x55d398326f99059fF775485246999027B3197955 \
    0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c \
    0x16b9a82891338f9bA80E2D6970FddA79D1eb0daE \
    0x8840C6252e2e86e545dF58Bb66eb6f3d96C4BF5d \
    500000000000000000
```

### Deploy with Hardhat
```javascript
// scripts/deploy.js
const ArbitrageCore = await ethers.getContractFactory("ArbitrageCore");
const contract = await ArbitrageCore.deploy(
  "0x55d398326f99059fF775485246999027B3197955",  // USDT
  "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c",  // WBNB
  "0x16b9a82891338f9bA80E2D6970FddA79D1eb0daE",  // PancakeSwap USDT/WBNB
  "0x8840C6252e2e86e545dF58Bb66eb6f3d96C4BF5d",  // BiSwap USDT/WBNB
  ethers.utils.parseUnits("0.5", 18)              // 0.5 USDT min profit
);
await contract.deployed();
console.log("Deployed:", contract.address);
```

**After deployment:** copy the contract address into `bot.py` → `ARBITRAGE_CONTRACT_ADDR`.

---

## § 3 — Python Bot Configuration

### .env file (create alongside bot.py)
```
PRIVATE_KEY=0xYourDeployerPrivateKeyHere

# WebSocket RPC endpoints — MUST be wss:// protocol (see §6)
WS_RPC_MAINNET=wss://your.mainnet.bsc.node/ws
WS_RPC_TESTNET=wss://your.testnet.bsc.node/ws
```

### Install dependencies
```bash
pip install "web3[async]>=6.15.0" python-dotenv aiohttp websockets
```

### Run
```bash
python bot.py
```

### Run as persistent background service (Linux systemd)
```ini
# /etc/systemd/system/mev-arb.service
[Unit]
Description=MEV Arbitrage Bot
After=network-online.target

[Service]
User=ubuntu
WorkingDirectory=/home/ubuntu/arb
ExecStart=/usr/bin/python3 /home/ubuntu/arb/bot.py
Restart=on-failure
RestartSec=5
StandardOutput=append:/home/ubuntu/arb/arb_bot.log
StandardError=append:/home/ubuntu/arb/arb_bot.log

[Install]
WantedBy=multi-user.target
```
```bash
sudo systemctl daemon-reload
sudo systemctl enable mev-arb
sudo systemctl start  mev-arb
sudo systemctl status mev-arb
```

---

## § 4 — Testnet Token Requirements  ⚠️ CRITICAL

**MANDATORY: Any mock USDT deployed on BSC Testnet MUST be created with exactly
18 decimals (`decimals() = 18`).**

The bot verifies this on-chain at startup via `_verify_usdt_decimals()`. If the
deployed token reports any other decimal count (commonly 6, like USDC on EVM),
the bot will abort with a fatal error immediately.

**Why 18 decimals is non-negotiable:**

All arithmetic in this system operates on 18-decimal USDT wei integers:
- AMM formula: `amt_out()` uses raw reserve integers from `getReserves()`
- Profit threshold: `MIN_PROFIT_USDT_WEI = int(0.5 * 10**18)`
- Flash-loan repayment: `ceil(borrowed × 1000 / 997)` in 18-decimal wei
- Smart contract invariant: `endBalance < startBalance + MIN_PROFIT` in 18-dec wei

A 6-decimal testnet USDT would make all reserves appear 10^12 × smaller, causing
the profit search to find zero opportunities and the contract invariant to
revert every trade regardless of actual profitability.

**Correct testnet USDT deployment (Solidity):**
```solidity
// MockUSDT.sol — MUST use 18 decimals
contract MockUSDT is ERC20 {
    constructor() ERC20("Mock USDT", "USDT") {
        _mint(msg.sender, 1_000_000 * 10**18);  // 1M USDT (18 decimals)
    }
    function decimals() public pure override returns (uint8) {
        return 18;  // ← this is mandatory
    }
}
```

---

## § 5 — Direction B: Mirrored Contract

The primary `ArbitrageCore.sol` is hardcoded as:
- Flash-swap SOURCE: PancakeSwap V2
- Execution TARGET:  BiSwap V2

To execute Direction B opportunities (BiSwap cheap → PancakeSwap expensive),
deploy a second instance of `ArbitrageCore.sol` with swapped pair addresses:

```
_pancakePair = 0x8840C6252e2e86e545dF58Bb66eb6f3d96C4BF5d  ← BiSwap pair as source
_biswapPair  = 0x16b9a82891338f9bA80E2D6970FddA79D1eb0daE  ← PancakeSwap pair as target
```

Then in `bot.py`, point `ARBITRAGE_CONTRACT_ADDR` to the appropriate contract
depending on which direction is being executed (requires two contract handles).

---

## § 6 — WebSocket RPC Infrastructure  ⚠️ CRITICAL

**This engine requires a WebSocket (wss://) endpoint. HTTP endpoints are not
supported and will cause the bot to fail at startup with a clear error.**

### Why WebSocket is mandatory

- `eth_subscribe("newHeads")` — push block delivery — requires persistent WebSocket
- Without it, the bot falls back to polling every 400 ms, losing ~200–300 ms per
  block against competing MEV bots that use push delivery
- `AsyncWeb3.WebSocketProvider` (used in v3) only accepts `wss://` or `ws://`

### Recommended BSC RPC providers (with WebSocket)

| Provider     | Plan needed   | WS endpoint format                          |
|--------------|---------------|---------------------------------------------|
| QuickNode    | Build+        | `wss://name.bsc.quiknode.pro/token/`        |
| NodeReal     | Standard      | `wss://bsc-mainnet.nodereal.io/ws/v1/token` |
| Ankr         | Premium       | `wss://rpc.ankr.com/bsc/ws/token`           |
| GetBlock     | Shared/Paid   | `wss://bsc.getblock.io/token/mainnet/`      |

**Do NOT use public endpoints** (bsc-dataseed*.binance.org) — they are:
- Rate-limited (5–10 req/s)
- HTTP-only (no WebSocket)
- Shared with all users (variable latency)

### Server co-location

Deploy your VPS in the region closest to BSC validator infrastructure:
- **Singapore** (AWS ap-southeast-1) — primary BSC validator region
- **Tokyo** (AWS ap-northeast-1) — secondary, ~5 ms from SG

Target round-trip to RPC node: **< 2 ms** for competitive MEV.

---

## § 7 — Security Checklist

- [ ] `PRIVATE_KEY` is in `.env`, `.env` is in `.gitignore`
- [ ] Deployed contract is verified on BscScan
- [ ] `MIN_PROFIT` > estimated gas cost at peak gas price
- [ ] Wallet holds enough BNB for gas (recommend ≥ 0.5 BNB buffer)
- [ ] `ARBITRAGE_CONTRACT_ADDR` is set to the deployed contract (not zero address)
- [ ] Testnet dry-run completed with `IS_TESTNET = True` before mainnet
- [ ] Mock USDT on testnet confirmed to have 18 decimals

---

## § 8 — Output Files

| File           | Description                                    |
|----------------|------------------------------------------------|
| `arb_bot.log`  | Structured log with microsecond timestamps     |
| `trades.jsonl` | JSONL trade journal — one record per sent tx   |
