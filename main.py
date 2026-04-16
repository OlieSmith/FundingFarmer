"""
FundingFarmer — HyperLiquid Funding Rate Paper Trading Bot
===========================================================
Strategy:
  1. Every hour, poll HyperLiquid for funding rates on configured coins.
  2. When a coin's hourly funding rate exceeds ENTRY_THRESHOLD (%), simulate
     opening a SHORT perpetual position (longs are paying shorts, so a short
     receives the funding payment).
  3. Each hour the position is open, credit the simulated funding income.
  4. When the rate drops below EXIT_THRESHOLD (%), close the position.
  5. Net P&L = total funding collected − entry fee − exit fee.

No real orders are placed. All positions are fully simulated.
"""

import html
import logging
import os
import sys
import time
from datetime import datetime, timezone

from dotenv import load_dotenv

load_dotenv()

# ── Logging setup (matches pattern of other bots) ──────────────────────────────
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler("bot.log"),
        logging.StreamHandler(sys.stdout),   # journalctl picks this up
    ],
)
logger = logging.getLogger("main")

import database as db
from exchange import HyperLiquidFundingClient
from notifier import TelegramNotifier, build_notifier_or_none

# ── Config from .env ───────────────────────────────────────────────────────────
# Thresholds are in percent (e.g., 0.05 means 0.05% per hour)
ENTRY_THRESHOLD_PCT = float(os.getenv("ENTRY_THRESHOLD", "0.05"))
EXIT_THRESHOLD_PCT  = float(os.getenv("EXIT_THRESHOLD",  "0.01"))
ENTRY_THRESHOLD     = ENTRY_THRESHOLD_PCT / 100   # decimal for API comparison
EXIT_THRESHOLD      = EXIT_THRESHOLD_PCT  / 100

POSITION_SIZE_USD   = float(os.getenv("POSITION_SIZE_USD", "1000"))
TAKER_FEE_RATE      = float(os.getenv("TAKER_FEE_PCT", "0.035")) / 100  # 0.035% → decimal
COINS               = [c.strip().upper() for c in os.getenv("COINS", "BTC,ETH,SOL").split(",") if c.strip()]

# How often to poll in seconds (default: 3600 = 1 hour, which matches HL's funding interval)
POLL_INTERVAL       = int(os.getenv("POLL_INTERVAL_SECONDS", "3600"))
# UTC hour to send the daily Telegram digest (0-23)
DAILY_DIGEST_HOUR   = int(os.getenv("DAILY_DIGEST_HOUR", "8"))

# How often the main loop wakes up to check timing (60 s is fine — mostly sleeping)
TICK_SECONDS        = 60


def main():
    db.init_db()

    client: HyperLiquidFundingClient = HyperLiquidFundingClient()
    notifier: TelegramNotifier | None = build_notifier_or_none()

    startup_msg = (
        f"FundingFarmer started — coins: {', '.join(COINS)} | "
        f"entry: {ENTRY_THRESHOLD_PCT:.3f}% | exit: {EXIT_THRESHOLD_PCT:.3f}% | "
        f"size: ${POSITION_SIZE_USD:,.0f}"
    )
    logger.info(startup_msg)
    if notifier:
        notifier.send_message(f"ℹ️ {startup_msg}")

    last_poll_time   = 0.0          # unix timestamp of last successful poll
    last_digest_date = None         # date object of last daily digest sent

    # Restore last_poll_time from DB state so a restart doesn't immediately re-poll
    saved_poll_time = db.get_state("last_poll_time")
    if saved_poll_time:
        try:
            last_poll_time = float(saved_poll_time)
        except ValueError:
            pass

    while True:
        try:
            now    = time.time()
            now_dt = datetime.now(timezone.utc)
            today  = now_dt.date()

            # ── Daily digest at DAILY_DIGEST_HOUR UTC ─────────────────────────
            if last_digest_date != today and now_dt.hour >= DAILY_DIGEST_HOUR:
                _send_daily_digest(notifier)
                last_digest_date = today

            # ── Hourly funding poll ────────────────────────────────────────────
            if now - last_poll_time >= POLL_INTERVAL:
                _run_poll_cycle(client, notifier, now_dt)
                last_poll_time = now
                db.set_state("last_poll_time", str(now))

        except KeyboardInterrupt:
            logger.info("Shutdown requested, exiting cleanly.")
            if notifier:
                notifier.send_message("ℹ️ FundingFarmer stopped (manual shutdown)")
            break

        except Exception as exc:
            # Catch-all so a single crash doesn't take down the service
            logger.exception("Unexpected error in main loop: %s", exc)
            if notifier:
                notifier.send_api_error(str(exc))

        time.sleep(TICK_SECONDS)


# ── Poll cycle ─────────────────────────────────────────────────────────────────

def _run_poll_cycle(
    client: HyperLiquidFundingClient,
    notifier: TelegramNotifier | None,
    now_dt: datetime,
) -> None:
    """
    One complete hourly cycle:
      1. Fetch funding rates for all configured coins
      2. Log raw rates to the DB
      3. Apply funding payments to open positions
      4. Evaluate exit conditions
      5. Evaluate entry conditions
      6. Print a console summary (visible in journalctl)
    """
    logger.info("=== Polling funding rates at %s ===", now_dt.strftime("%Y-%m-%d %H:%M UTC"))

    # Fetch rates — propagate exceptions so the outer loop can notify on failure
    try:
        funding_data = client.get_funding_data(COINS)
    except Exception as exc:
        logger.error("API fetch failed: %s", exc)
        if notifier:
            notifier.send_api_error(str(exc), missed_coins=COINS)
        return

    if not funding_data:
        logger.warning("No funding data returned for any configured coin")
        if notifier:
            notifier.send_api_error("Empty response from HyperLiquid /info", missed_coins=COINS)
        return

    # Log all polled rates
    missed: list[str] = []
    for coin in COINS:
        if coin not in funding_data:
            logger.warning("No data for %s in API response", coin)
            missed.append(coin)
            continue
        d = funding_data[coin]
        db.log_funding_poll(
            coin=coin,
            funding_rate=d["funding_rate"],
            mark_price=d.get("mark_price"),
            open_interest=d.get("open_interest"),
            day_volume=d.get("day_volume"),
        )
        rate_pct = d["funding_rate"] * 100
        logger.info("  %s: rate=%.4f%%/hr  mark=$%s", coin, rate_pct,
                    f"{d['mark_price']:,.2f}" if d.get("mark_price") else "N/A")

    if missed and notifier:
        notifier.send_api_error(f"Missing data for: {', '.join(missed)}", missed_coins=missed)

    # Process each coin that has data
    for coin, d in funding_data.items():
        rate       = d["funding_rate"]
        mark_price = d.get("mark_price")

        # Step 1: Apply funding payment to any open position on this coin
        pos = db.get_open_position_for_coin(coin)
        if pos:
            _apply_funding(pos, coin, rate, mark_price)

        # Re-fetch pos after funding update
        pos = db.get_open_position_for_coin(coin)

        # Step 2: Exit if rate has dropped below threshold
        if pos and rate < EXIT_THRESHOLD:
            _close_position(pos, coin, funding_data, notifier, reason=f"rate {rate*100:.4f}% < exit threshold {EXIT_THRESHOLD_PCT}%")
            pos = None  # position is now closed

        # Step 3: Enter if rate is above threshold and no position open
        if pos is None and rate >= ENTRY_THRESHOLD:
            _open_position(coin, rate, d, notifier)

    # Daily stdout summary (always printed so it appears in journalctl)
    _print_console_summary(funding_data)


# ── Position management helpers ────────────────────────────────────────────────

def _open_position(
    coin: str,
    rate: float,
    market_data: dict,
    notifier: TelegramNotifier | None,
) -> None:
    """Simulate opening a short position and notify."""
    mark_price = market_data.get("mark_price") or 0.0
    entry_fee  = POSITION_SIZE_USD * TAKER_FEE_RATE

    pos_id = db.open_position(
        coin=coin,
        entry_price=mark_price,
        size_usd=POSITION_SIZE_USD,
        entry_fee=entry_fee,
        entry_rate=rate,
    )
    rate_pct = rate * 100
    logger.info(
        "OPENED short %s | rate=%.4f%%/hr | size=$%.2f | fee=$%.4f | pos_id=%d",
        coin, rate_pct, POSITION_SIZE_USD, entry_fee, pos_id,
    )
    if notifier:
        notifier.send_position_opened(
            coin=coin,
            funding_rate_pct=rate_pct,
            size_usd=POSITION_SIZE_USD,
            entry_price=mark_price,
            entry_fee=entry_fee,
        )


def _close_position(
    pos: dict,
    coin: str,
    funding_data: dict,
    notifier: TelegramNotifier | None,
    reason: str,
) -> None:
    """Simulate closing an open position and notify."""
    mark_price = (funding_data.get(coin) or {}).get("mark_price") or 0.0
    exit_fee   = POSITION_SIZE_USD * TAKER_FEE_RATE

    closed = db.close_position(
        position_id=pos["id"],
        exit_price=mark_price,
        exit_fee=exit_fee,
        exit_reason=reason,
    )
    pnl = closed.get("pnl_usd", 0.0)
    logger.info(
        "CLOSED short %s | reason=%s | funding=$%.4f | fees=$%.4f | pnl=$%+.4f",
        coin, reason, pos["total_funding_collected"], pos["entry_fee"] + exit_fee, pnl,
    )
    if notifier:
        notifier.send_position_closed(
            coin=coin,
            exit_reason=reason,
            size_usd=pos["size_usd"],
            funding_collected=pos["total_funding_collected"],
            entry_fee=pos["entry_fee"],
            exit_fee=exit_fee,
            pnl_usd=pnl,
            funding_payments=pos["funding_payments"],
            open_time=pos["open_time"],
        )


def _apply_funding(
    pos: dict,
    coin: str,
    rate: float,
    mark_price: float | None,
) -> None:
    """
    Credit (or debit) one hourly funding payment to an open position.
    For a short receiving positive funding: payment = size_usd * rate.
    """
    payment = pos["size_usd"] * rate   # positive = income for short when rate > 0
    db.apply_funding_payment(
        position_id=pos["id"],
        coin=coin,
        funding_rate=rate,
        payment_usd=payment,
        mark_price=mark_price,
    )
    sign = "+" if payment >= 0 else ""
    logger.debug(
        "Funding: %s pos %d | rate=%.4f%% | payment=%s$%.5f",
        coin, pos["id"], rate * 100, sign, abs(payment),
    )


# ── Console / Telegram summary helpers ────────────────────────────────────────

def _print_console_summary(funding_data: dict[str, dict]) -> None:
    """Print a compact summary to stdout so it's visible in journalctl."""
    stats     = db.get_overall_stats()
    open_pos  = db.get_open_positions()
    total_pnl = stats.get("total_pnl") or 0.0

    rate_summary = "  ".join(
        f"{c}:{d['funding_rate']*100:.3f}%"
        for c, d in sorted(funding_data.items())
    )
    open_summary = ", ".join(
        f"{p['coin']} (${p['total_funding_collected']:.3f} funding)"
        for p in open_pos
    ) or "none"

    logger.info(
        "SUMMARY | total_pnl=$%+.4f | wins=%d losses=%d | open: %s | rates: %s",
        total_pnl,
        stats.get("wins") or 0,
        stats.get("losses") or 0,
        open_summary,
        rate_summary,
    )


def _send_daily_digest(notifier: TelegramNotifier | None) -> None:
    """Send the morning Telegram digest and log to stdout."""
    if not notifier:
        return
    try:
        stats      = db.get_overall_stats()
        open_pos   = db.get_open_positions_summary()
        coin_stats = db.get_per_coin_stats()
        rates      = db.get_recent_funding_rates(COINS)

        # Find best-performing coin from closed positions
        best_coin     = None
        best_coin_pnl = None
        if coin_stats:
            best = coin_stats[0]   # already sorted by total_pnl DESC
            if best["total_pnl"] != 0:
                best_coin     = best["coin"]
                best_coin_pnl = best["total_pnl"]

        notifier.send_daily_digest(
            total_pnl=stats.get("total_pnl") or 0.0,
            total_funding=stats.get("total_funding") or 0.0,
            total_fees=stats.get("total_fees") or 0.0,
            open_positions=open_pos,
            best_coin=best_coin,
            best_coin_pnl=best_coin_pnl,
            rate_snapshot=rates,
            wins=stats.get("wins") or 0,
            losses=stats.get("losses") or 0,
        )
        logger.info("Daily digest sent.")
    except Exception as exc:
        logger.warning("Failed to send daily digest: %s", exc)


# ── PID lock ───────────────────────────────────────────────────────────────────

def _acquire_pid_lock(pid_file: str = "/tmp/hl_funding_farmer.pid") -> None:
    """Prevent duplicate bot instances by writing a PID lockfile."""
    if os.path.exists(pid_file):
        try:
            existing_pid = int(open(pid_file).read().strip())
            os.kill(existing_pid, 0)   # signal 0: check if process exists
            print(f"FundingFarmer already running (PID {existing_pid}). Exiting.")
            sys.exit(1)
        except (ProcessLookupError, ValueError):
            pass   # stale lockfile — safe to overwrite
    with open(pid_file, "w") as f:
        f.write(str(os.getpid()))
    import atexit
    atexit.register(os.remove, pid_file)


if __name__ == "__main__":
    _acquire_pid_lock()
    main()
