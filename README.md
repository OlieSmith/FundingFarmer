# FundingFarmer

A paper trading simulator for funding rate farming on HyperLiquid perpetuals.

## Strategy

On HyperLiquid, perpetual funding is settled every hour. When the hourly funding rate is **positive**, longs pay shorts. This bot simulates being on the receiving side of that flow by tracking a hypothetical short position.

```
Enter short  → funding rate > ENTRY_THRESHOLD (default 0.05%/hr)
Earn income  → size_usd × funding_rate  every hour
Exit short   → funding rate < EXIT_THRESHOLD  (default 0.01%/hr)
Net P&L      → total funding collected − entry fee − exit fee
```

No real orders are ever placed. The bot only reads public HyperLiquid data.

---

## Setup

### 1. Install dependencies

```bash
cd ~/bots/hl_paper
pip3 install -r requirements.txt
```

### 2. Configure

```bash
cp .env.example .env
nano .env
```

Fill in your Telegram bot token and chat ID. Adjust thresholds if needed.

| Variable | Default | Description |
|---|---|---|
| `ENTRY_THRESHOLD` | `0.05` | Hourly rate % to open a simulated short |
| `EXIT_THRESHOLD` | `0.01` | Hourly rate % below which the short closes |
| `POSITION_SIZE_USD` | `1000` | Simulated position size in USD |
| `COINS` | `BTC,ETH,SOL` | Comma-separated list of coins to watch |
| `TAKER_FEE_PCT` | `0.035` | Simulated taker fee per side (%) |
| `POLL_INTERVAL_SECONDS` | `3600` | How often to poll (matches HL's hourly funding) |
| `DAILY_DIGEST_HOUR` | `8` | UTC hour to send the morning Telegram digest |
| `TELEGRAM_BOT_TOKEN` | — | Your Telegram bot token |
| `TELEGRAM_CHAT_ID` | — | Your Telegram chat ID |

### 3. Test the API connection

```bash
python3 -c "
from exchange import HyperLiquidFundingClient
c = HyperLiquidFundingClient()
data = c.get_funding_data(['BTC','ETH','SOL'])
for coin, d in data.items():
    print(f'{coin}: {d[\"funding_rate\"]*100:.4f}%/hr')
"
```

### 4. Run manually

```bash
python3 main.py
```

### 5. Install as a systemd service

```bash
sudo cp hl_paper.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable hl_paper
sudo systemctl start hl_paper
```

Check logs:

```bash
sudo journalctl -u hl_paper -f
```

---

## Reading the stats

Run `python3 stats.py` from the bot directory for a full performance table:

```
╔══════════════════════════════════════════════════════════════╗
║  FundingFarmer — Performance Summary  (2026-04-16 08:00 UTC) ║
╠══════════════════════════════════════════════════════════════╣
║  Total paper P&L:        +$47.2300                          ║
║  Total funding earned:   $49.1200                           ║
║  Total fees paid:        $1.8900                            ║
║  Closed positions:       14  (W:11  L:3)                    ║
║  Win rate:               78.6%                              ║
╠══════════════════════════════════════════════════════════════╣
║  Coin    P&L          W/L       Win%   AvgEntry%   AvgFund  ║
║  ────────────────────────────────────────────────────────── ║
║  BTC    +$23.4500  5W/1L    83.3%    0.0620%    $4.0200    ║
║  ETH    +$18.9000  4W/1L    80.0%    0.0580%    $3.5100    ║
║  SOL     +$4.8800  2W/1L    66.7%    0.0510%    $1.8200    ║
╚══════════════════════════════════════════════════════════════╝
```

**Columns explained:**

| Column | Meaning |
|---|---|
| P&L | Net profit/loss after fees for all closed positions on this coin |
| W/L | Number of winning (net positive) and losing positions |
| Win% | Percentage of positions that were net positive after fees |
| AvgEntry% | Average hourly funding rate at the time of entry |
| AvgFund | Average total funding collected per position (before fees) |

A position is a **win** if `total_funding_collected > entry_fee + exit_fee`.  
A position is a **loss** if the fees exceeded the funding collected (e.g., position closed quickly before enough funding accumulated).

---

## Telegram notifications

### Position opened
Sent immediately when a simulated short is entered.

```
📥 POSITION OPENED [PAPER]
Coin:         BTC
Direction:    SHORT (funding farm)
Trigger rate: 0.0621% / hr
Mark price:   $67,045.00
Size:         $1,000.00
Entry fee:    $0.3500
```

### Position closed
Sent when the rate drops below EXIT_THRESHOLD.

```
✅ POSITION CLOSED [PAPER]
Coin:       BTC
Reason:     rate 0.0082% < exit threshold 0.01%
Funding:    $4.1200 (12 payments)
Fees in/out: $0.3500 / $0.3500
Net P&L:    +$3.4200
Opened:     2026-04-10 14:00 UTC
```

### API error / missed poll
Sent when the HyperLiquid API is unreachable or returns unexpected data.

```
⚠️ API ERROR
Connection timeout: ('api.hyperliquid.xyz', 443)
Affected coins: BTC, ETH, SOL
```

### Daily digest (8am UTC)
Sent automatically every morning.

```
🌅 DAILY DIGEST — 2026-04-16 08:00 UTC

Total paper P&L:  +$47.23
Total funding:    $49.12
Total fees paid:  $1.89
Win/Loss:         11W / 3L (78.6%)
Best coin:        BTC (+$23.45 net P&L)

Open positions:
  • ETH: $1,000 | funding so far: $1.2300

Funding snapshot:
  BTC: 0.0480%/hr
  ETH: 0.0510%/hr 🔥
  SOL: 0.0090%/hr
```

🔥 = rate above ENTRY_THRESHOLD  
📉 = rate is negative (shorts would pay)

---

## Database schema

The SQLite database `hl_paper.db` contains four tables:

| Table | Contents |
|---|---|
| `funding_polls` | Raw funding rate + price snapshot from every hourly poll |
| `positions` | All simulated positions (open and closed) with P&L breakdown |
| `funding_events` | Every individual hourly funding payment per position |
| `bot_state` | Internal key/value state (e.g. last poll timestamp) |

Query examples:

```bash
sqlite3 hl_paper.db "SELECT coin, funding_rate*100 AS rate_pct, polled_at FROM funding_polls ORDER BY polled_at DESC LIMIT 20;"

sqlite3 hl_paper.db "SELECT coin, pnl_usd, total_funding_collected, open_time, close_time FROM positions ORDER BY open_time DESC LIMIT 10;"
```

---

## Notes

- **This is simulation only.** No HyperLiquid account or API key is required.
- The funding rate from the API is the **predicted** rate for the current interval. The actual settled rate may differ slightly.
- The bot does not model price risk. In a real delta-neutral strategy you would hedge the short with a spot long. This simulator tracks only the funding P&L component.
- HyperLiquid funding rates can go negative (shorts pay longs). When this happens the bot will not enter, and if an existing position experiences negative funding it will pay rather than receive — this is tracked correctly.
