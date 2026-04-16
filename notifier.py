"""
notifier.py — Telegram notifications for FundingFarmer
=======================================================
Follows the same pattern as HyperLiquidBot/notifier.py.
Messages use HTML parse mode to match the rest of the bot fleet.
"""

from __future__ import annotations

import html
import logging
import os
import time
from dataclasses import dataclass
from typing import Optional

import requests
from dotenv import load_dotenv

logger = logging.getLogger(__name__)


@dataclass
class TelegramConfig:
    bot_token: str
    chat_id: str
    enabled: bool = True
    timeout_seconds: int = 10


class TelegramNotifier:
    """Sends formatted Telegram messages for FundingFarmer events."""

    def __init__(self, config: TelegramConfig):
        self.config = config
        self.base_url = f"https://api.telegram.org/bot{self.config.bot_token}"

    @classmethod
    def from_env(cls) -> "TelegramNotifier":
        load_dotenv()
        bot_token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        chat_id   = (os.getenv("TELEGRAM_CHAT_ID")   or "").strip()
        if not bot_token or not chat_id:
            raise ValueError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env")
        return cls(TelegramConfig(bot_token=bot_token, chat_id=chat_id))

    # ── Core send ──────────────────────────────────────────────────────────────

    def send_message(self, text: str, disable_notification: bool = False) -> bool:
        """Send an HTML-formatted message. Returns True on success."""
        if not self.config.enabled:
            return False
        payload = {
            "chat_id":              self.config.chat_id,
            "text":                 text,
            "parse_mode":           "HTML",
            "disable_notification": disable_notification,
        }
        try:
            resp = requests.post(
                f"{self.base_url}/sendMessage",
                json=payload,
                timeout=self.config.timeout_seconds,
            )
            resp.raise_for_status()
            if not resp.json().get("ok"):
                logger.error("Telegram API error: %s", resp.json())
                return False
            return True
        except requests.RequestException as exc:
            logger.error("Telegram send failed: %s", exc)
            return False

    # ── Event-specific messages ────────────────────────────────────────────────

    def send_position_opened(
        self,
        coin: str,
        funding_rate_pct: float,
        size_usd: float,
        entry_price: float,
        entry_fee: float,
    ) -> bool:
        """Alert when a simulated short position is opened."""
        msg = (
            "📥 <b>POSITION OPENED</b> [PAPER]\n"
            f"<b>Coin:</b>         {html.escape(coin)}\n"
            f"<b>Direction:</b>    SHORT (funding farm)\n"
            f"<b>Trigger rate:</b> {funding_rate_pct:.4f}% / hr\n"
            f"<b>Mark price:</b>   ${entry_price:,.4f}\n"
            f"<b>Size:</b>         ${size_usd:,.2f}\n"
            f"<b>Entry fee:</b>    ${entry_fee:.4f}"
        )
        return self.send_message(msg)

    def send_position_closed(
        self,
        coin: str,
        exit_reason: str,
        size_usd: float,
        funding_collected: float,
        entry_fee: float,
        exit_fee: float,
        pnl_usd: float,
        funding_payments: int,
        open_time: str,
    ) -> bool:
        """Alert when a simulated position is closed."""
        emoji = "✅" if pnl_usd >= 0 else "🔴"
        msg = (
            f"{emoji} <b>POSITION CLOSED</b> [PAPER]\n"
            f"<b>Coin:</b>       {html.escape(coin)}\n"
            f"<b>Reason:</b>     {html.escape(exit_reason)}\n"
            f"<b>Funding:</b>    ${funding_collected:.4f} ({funding_payments} payments)\n"
            f"<b>Fees in/out:</b> ${entry_fee:.4f} / ${exit_fee:.4f}\n"
            f"<b>Net P&amp;L:</b>     ${pnl_usd:+.4f}\n"
            f"<b>Opened:</b>     {open_time[:16]} UTC"
        )
        return self.send_message(msg)

    def send_api_error(self, error_msg: str, missed_coins: list[str] | None = None) -> bool:
        """Alert on API errors or missed polling intervals."""
        coins_str = ""
        if missed_coins:
            coins_str = f"\n<b>Affected coins:</b> {', '.join(html.escape(c) for c in missed_coins)}"
        msg = (
            "⚠️ <b>API ERROR</b>\n"
            f"{html.escape(str(error_msg)[:400])}"
            f"{coins_str}"
        )
        return self.send_message(msg)

    def send_daily_digest(
        self,
        total_pnl: float,
        total_funding: float,
        total_fees: float,
        open_positions: list[dict],
        best_coin: Optional[str],
        best_coin_pnl: Optional[float],
        rate_snapshot: dict[str, float],  # {coin: hourly_rate}
        wins: int,
        losses: int,
    ) -> bool:
        """Morning digest sent at 8am UTC."""
        now_label = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
        win_rate   = (wins / (wins + losses) * 100) if (wins + losses) > 0 else 0.0

        # Open positions block
        if open_positions:
            pos_lines = ""
            for p in open_positions:
                pos_lines += (
                    f"  • {html.escape(p['coin'])}: "
                    f"${p['size_usd']:,.0f} | "
                    f"funding so far: ${p['total_funding_collected']:.4f}\n"
                )
        else:
            pos_lines = "  None\n"

        # Funding rate snapshot block
        snap_lines = ""
        for coin, rate in sorted(rate_snapshot.items()):
            rate_pct = rate * 100
            indicator = "🔥" if rate_pct >= 0.05 else ("📉" if rate_pct < 0 else "")
            snap_lines += f"  {html.escape(coin)}: {rate_pct:.4f}%/hr {indicator}\n"

        best_line = (
            f"<b>Best coin:</b>  {html.escape(best_coin)} (${best_coin_pnl:+.2f} net P&amp;L)\n"
            if best_coin else ""
        )

        msg = (
            f"🌅 <b>DAILY DIGEST</b> — {now_label}\n\n"
            f"<b>Total paper P&amp;L:</b>  ${total_pnl:+.2f}\n"
            f"<b>Total funding:</b>    ${total_funding:.2f}\n"
            f"<b>Total fees paid:</b>  ${total_fees:.2f}\n"
            f"<b>Win/Loss:</b>         {wins}W / {losses}L ({win_rate:.1f}%)\n"
            f"{best_line}\n"
            f"<b>Open positions:</b>\n{pos_lines}\n"
            f"<b>Funding snapshot:</b>\n{snap_lines}"
        )
        return self.send_message(msg)


# ── Factory ────────────────────────────────────────────────────────────────────

def build_notifier_or_none() -> Optional[TelegramNotifier]:
    """Return a TelegramNotifier if credentials are configured, else None."""
    try:
        return TelegramNotifier.from_env()
    except Exception as exc:
        logger.warning("Telegram notifier disabled: %s", exc)
        return None
