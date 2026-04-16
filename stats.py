"""
stats.py — FundingFarmer performance summary CLI
=================================================
Run manually from the bot directory:
  cd ~/bots/hl_paper && python3 stats.py

Prints a summary table covering:
  - Overall P&L, win rate, total positions
  - Per-coin breakdown (P&L, wins/losses, avg entry rate, avg funding/pos)
  - Best and worst coin
  - Currently open positions and their unrealised funding income
  - Last 10 funding events (most recent payments)
"""

import os
import sqlite3
from datetime import datetime, timezone

DB_PATH = os.path.join(os.path.dirname(__file__), "hl_paper.db")


def get_conn() -> sqlite3.Connection:
    if not os.path.exists(DB_PATH):
        print(f"Database not found at {DB_PATH}")
        print("Has the bot run yet? Start main.py first.")
        raise SystemExit(1)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# ── Formatting helpers ─────────────────────────────────────────────────────────

def pnl_str(val: float) -> str:
    sign = "+" if val >= 0 else ""
    return f"{sign}${val:.4f}"


def pct_str(wins: int, total: int) -> str:
    if total == 0:
        return "N/A"
    return f"{wins / total * 100:.1f}%"


def box(title: str, width: int = 62) -> str:
    pad = width - 4
    return (
        f"╔{'═' * (width - 2)}╗\n"
        f"║  {title.ljust(pad)}║\n"
        f"╠{'═' * (width - 2)}╣"
    )


def divider(width: int = 62) -> str:
    return f"╠{'═' * (width - 2)}╣"


def row(label: str, value: str, width: int = 62) -> str:
    content = f"  {label:<24}{value}"
    return f"║{content.ljust(width - 2)}║"


def footer(width: int = 62) -> str:
    return f"╚{'═' * (width - 2)}╝"


# ── Main display ───────────────────────────────────────────────────────────────

def main():
    conn = get_conn()
    now_label = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # ── Overall stats ──────────────────────────────────────────────────────────
    overall = conn.execute("""
        SELECT
          COUNT(*)                                              AS total_closed,
          SUM(CASE WHEN pnl_usd > 0  THEN 1 ELSE 0 END)       AS wins,
          SUM(CASE WHEN pnl_usd <= 0 THEN 1 ELSE 0 END)       AS losses,
          COALESCE(SUM(pnl_usd), 0)                            AS total_pnl,
          COALESCE(SUM(total_funding_collected), 0)            AS total_funding,
          COALESCE(SUM(entry_fee + COALESCE(exit_fee, 0)), 0)  AS total_fees,
          COALESCE(AVG(total_funding_collected), 0)            AS avg_funding_per_pos,
          COALESCE(AVG(funding_payments), 0)                   AS avg_payments_per_pos
        FROM positions WHERE status = 'closed'
    """).fetchone()

    open_count = conn.execute(
        "SELECT COUNT(*) AS n FROM positions WHERE status = 'open'"
    ).fetchone()["n"]

    total_closed = overall["total_closed"] or 0
    wins   = overall["wins"]   or 0
    losses = overall["losses"] or 0

    print()
    print(box(f"FundingFarmer — Performance Summary  ({now_label})"))
    print(row("Total paper P&L:",    pnl_str(overall["total_pnl"] or 0)))
    print(row("Total funding earned:", f"${overall['total_funding']:.4f}"))
    print(row("Total fees paid:",    f"${overall['total_fees']:.4f}"))
    print(row("Closed positions:",   f"{total_closed}  (W:{wins}  L:{losses})"))
    print(row("Win rate:",           pct_str(wins, total_closed)))
    print(row("Open positions:",     str(open_count)))
    print(row("Avg funding/pos:",    f"${overall['avg_funding_per_pos']:.4f}"))
    print(row("Avg payments/pos:",   f"{overall['avg_payments_per_pos']:.1f} hrs"))

    # ── Per-coin breakdown ─────────────────────────────────────────────────────
    coins = conn.execute("""
        SELECT
          coin,
          COUNT(*)                                              AS total_closed,
          SUM(CASE WHEN pnl_usd > 0  THEN 1 ELSE 0 END)       AS wins,
          SUM(CASE WHEN pnl_usd <= 0 THEN 1 ELSE 0 END)       AS losses,
          COALESCE(SUM(pnl_usd), 0)                            AS total_pnl,
          COALESCE(AVG(entry_rate) * 100, 0)                   AS avg_entry_rate_pct,
          COALESCE(AVG(total_funding_collected), 0)            AS avg_funding
        FROM positions
        WHERE status = 'closed'
        GROUP BY coin
        ORDER BY total_pnl DESC
    """).fetchall()

    if coins:
        print(divider())
        header = f"  {'Coin':<6}  {'P&L':>10}  {'W/L':>8}  {'Win%':>6}  {'AvgEntry%':>10}  {'AvgFund':>9}"
        print(f"║{header.ljust(60)}║")
        print(f"║{'  ' + '─' * 57}║")
        for c in coins:
            wr = pct_str(c["wins"] or 0, c["total_closed"] or 0)
            line = (
                f"  {c['coin']:<6}  {pnl_str(c['total_pnl']):>10}  "
                f"{(c['wins'] or 0)}W/{(c['losses'] or 0)}L{' ':>2}  "
                f"{wr:>6}  "
                f"{c['avg_entry_rate_pct']:>9.4f}%  "
                f"${c['avg_funding']:>8.4f}"
            )
            print(f"║{line.ljust(60)}║")

        best  = coins[0]
        worst = coins[-1]
        print(divider())
        print(row("Best coin:",  f"{best['coin']} ({pnl_str(best['total_pnl'])})"))
        print(row("Worst coin:", f"{worst['coin']} ({pnl_str(worst['total_pnl'])})"))

    # ── Open positions ─────────────────────────────────────────────────────────
    open_pos = conn.execute("""
        SELECT coin, size_usd, entry_rate, entry_price, open_time,
               total_funding_collected, funding_payments, entry_fee
        FROM positions
        WHERE status = 'open'
        ORDER BY open_time
    """).fetchall()

    if open_pos:
        print(divider())
        print(f"║  {'Open positions:':<58}║")
        for p in open_pos:
            unrealised_net = p["total_funding_collected"] - p["entry_fee"]
            age_hrs = ""
            try:
                opened = datetime.fromisoformat(p["open_time"].replace("Z", "+00:00"))
                delta  = datetime.now(timezone.utc) - opened.replace(tzinfo=timezone.utc) if opened.tzinfo is None else datetime.now(timezone.utc) - opened
                age_hrs = f"{delta.total_seconds() / 3600:.1f}h"
            except Exception:
                pass
            line = (
                f"  {p['coin']:<6}  ${p['size_usd']:,.0f}  "
                f"entry@{p['entry_rate']*100:.4f}%  "
                f"fund=${p['total_funding_collected']:.4f}  "
                f"net≈{pnl_str(unrealised_net)}  "
                f"age:{age_hrs}"
            )
            print(f"║{line.ljust(60)}║")

    # ── Recent funding events ──────────────────────────────────────────────────
    events = conn.execute("""
        SELECT fe.coin, fe.funding_rate, fe.payment_usd, fe.event_time,
               p.id AS pos_id
        FROM funding_events fe
        JOIN positions p ON fe.position_id = p.id
        ORDER BY fe.event_time DESC LIMIT 10
    """).fetchall()

    if events:
        print(divider())
        print(f"║  {'Last 10 funding events:':<58}║")
        for e in events:
            sign = "+" if e["payment_usd"] >= 0 else ""
            line = (
                f"  {e['coin']:<6}  "
                f"rate={e['funding_rate']*100:.4f}%  "
                f"pay={sign}${abs(e['payment_usd']):.5f}  "
                f"{e['event_time'][:16]}"
            )
            print(f"║{line.ljust(60)}║")

    print(footer())
    print()
    conn.close()


if __name__ == "__main__":
    main()
