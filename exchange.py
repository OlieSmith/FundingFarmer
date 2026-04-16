"""
exchange.py — HyperLiquid public API client for funding rates
=============================================================
Only uses the public /info endpoint — no authentication or wallet needed.
The funding rate returned is an hourly rate expressed as a decimal:
  0.0001 = 0.01% per hour
  0.0005 = 0.05% per hour  (typical "elevated" rate)

For a short position receiving funding:
  payment = position_size_usd * funding_rate

If the rate is negative, shorts pay (rate is charged, not earned).
"""

import logging
import time
from typing import Optional

import requests

logger = logging.getLogger(__name__)

HL_INFO_URL = "https://api.hyperliquid.xyz/info"

# How long to cache the universe mapping (coin name → index) in seconds.
# The universe rarely changes so a 10-minute cache is fine.
_UNIVERSE_CACHE_TTL = 600


class HyperLiquidFundingClient:
    """
    Thin wrapper around the HyperLiquid public REST API.
    Fetches funding rates, mark prices, and open interest for a set of coins.
    """

    def __init__(self, timeout: int = 15):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})

        # Cached universe mapping: {"BTC": 0, "ETH": 1, ...}
        self._universe: dict[str, int] = {}
        self._universe_fetched_at: float = 0

    # ── Public methods ─────────────────────────────────────────────────────────

    def get_funding_data(self, coins: list[str]) -> dict[str, dict]:
        """
        Fetch the latest funding rate and market data for the requested coins.

        Returns a dict keyed by coin symbol:
          {
            "BTC": {
              "funding_rate":   0.0001,   # hourly rate as decimal
              "mark_price":     67000.0,
              "open_interest":  12345.6,  # coin units
              "day_volume":     1.2e9,    # USD notional
            },
            ...
          }

        Coins not found in the HL universe are silently omitted.
        Raises requests.RequestException on network errors (let caller handle).
        """
        meta, asset_ctxs = self._fetch_meta_and_ctxs()
        universe = {asset["name"]: i for i, asset in enumerate(meta.get("universe", []))}

        result: dict[str, dict] = {}
        for coin in coins:
            idx = universe.get(coin.upper())
            if idx is None or idx >= len(asset_ctxs):
                logger.warning("Coin %s not found in HL universe", coin)
                continue

            ctx = asset_ctxs[idx]
            try:
                result[coin.upper()] = {
                    "funding_rate": float(ctx.get("funding", 0) or 0),
                    "mark_price":   _safe_float(ctx.get("markPx")),
                    "open_interest": _safe_float(ctx.get("openInterest")),
                    "day_volume":   _safe_float(ctx.get("dayNtlVlm")),
                }
            except (TypeError, ValueError) as exc:
                logger.warning("Failed to parse ctx for %s: %s", coin, exc)

        return result

    def get_all_funding_rates(self) -> dict[str, float]:
        """
        Convenience method: return {coin: hourly_funding_rate} for every
        perpetual listed on HyperLiquid. Useful for debugging / discovery.
        """
        meta, asset_ctxs = self._fetch_meta_and_ctxs()
        universe = meta.get("universe", [])
        result = {}
        for i, asset in enumerate(universe):
            if i >= len(asset_ctxs):
                break
            try:
                result[asset["name"]] = float(asset_ctxs[i].get("funding", 0) or 0)
            except (TypeError, ValueError):
                pass
        return result

    # ── Internal helpers ───────────────────────────────────────────────────────

    def _fetch_meta_and_ctxs(self) -> tuple[dict, list]:
        """
        POST /info with {"type": "metaAndAssetCtxs"}.
        Returns (meta_dict, list_of_asset_contexts).
        """
        payload = {"type": "metaAndAssetCtxs"}
        resp = self.session.post(HL_INFO_URL, json=payload, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()

        # The response is a 2-element list: [meta, [assetCtx, ...]]
        if not isinstance(data, list) or len(data) < 2:
            raise ValueError(f"Unexpected /info response shape: {type(data)}")

        meta = data[0]
        asset_ctxs = data[1]

        if not isinstance(meta, dict) or not isinstance(asset_ctxs, list):
            raise ValueError("Malformed metaAndAssetCtxs response")

        return meta, asset_ctxs


def _safe_float(value) -> Optional[float]:
    """Convert a string or None to float, returning None on failure."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
