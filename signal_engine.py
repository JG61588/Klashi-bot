"""
signal_engine.py — Arbitrage signal detection.

Two strategies:
  1. SPOT PRICE LAG ARBITRAGE
     Kalshi's order book lags real spot moves. Buy when implied prob ≠ true prob by >15%.
  2. YES+NO SUM ARBITRAGE
     If YES price + NO price + fees < $1.00, buying both guarantees profit.

All price fields use *_dollars strings from Kalshi (integer cent fields removed March 5 2026).
"""

import logging
import math
import threading
import time
from datetime import datetime, timezone, timedelta

from kalshi_client import KalshiClient, kalshi_fee
from price_feed import PriceStore

logger = logging.getLogger(__name__)

COINS = ["BTC", "ETH", "SOL", "XRP"]


def _parse_dt(iso_str: str) -> datetime:
    """Parse ISO8601 string to timezone-aware UTC datetime."""
    s = iso_str.rstrip("Z")
    if "+" in s:
        s = s.split("+")[0]
    dt = datetime.fromisoformat(s)
    return dt.replace(tzinfo=timezone.utc)


def _time_remaining_seconds(close_time_str: str) -> float:
    now = datetime.now(timezone.utc)
    close = _parse_dt(close_time_str)
    return (close - now).total_seconds()


class SignalEngine:
    def __init__(
        self,
        kalshi: KalshiClient,
        store: PriceStore,
        settings: dict,
    ):
        self._kalshi = kalshi
        self._store = store
        self._settings = settings  # live reference — mutations take effect immediately

        # {ticker: price_float} — Coinbase price at the moment a contract opened
        self._coinbase_open_ref: dict[str, float] = {}
        # {coin: ticker} — track which contract is currently active per coin
        self._active_tickers: dict[str, str] = {}

        # Optional WebSocket price override: {ticker: (yes_ask_dollars, no_ask_dollars)}
        self._ws_prices: dict[str, tuple[float, float]] = {}
        self._ws_lock = threading.Lock()

        # Last computed scanner rows — {coin: row_dict}
        self._scanner_rows: dict[str, dict] = {}
        self._scanner_lock = threading.Lock()

    # -----------------------------------------------------------------------
    # WebSocket price injection (from KalshiWebSocket callback)
    # -----------------------------------------------------------------------

    def update_ws_price(self, ticker: str, yes_ask: float, no_ask: float | None) -> None:
        with self._ws_lock:
            self._ws_prices[ticker] = (yes_ask, no_ask or 0.0)

    def _get_contract_prices(self, contract: dict) -> tuple[float, float]:
        """
        Return (yes_ask_dollars, no_ask_dollars).
        Uses WebSocket real-time price if available and fresh, otherwise REST response.
        Only *_dollars fields are used — integer cent fields removed March 5 2026.
        """
        ticker = contract.get("ticker", "")
        with self._ws_lock:
            ws = self._ws_prices.get(ticker)
        if ws:
            return ws
        yes_ask = float(contract["yes_ask_dollars"])
        no_ask = float(contract["no_ask_dollars"])
        return yes_ask, no_ask

    # -----------------------------------------------------------------------
    # Opening reference management
    # -----------------------------------------------------------------------

    def _update_open_ref(self, coin: str, ticker: str) -> None:
        """Set or update the Coinbase open reference price for a contract."""
        price = self._store.get_current_price(coin)
        if price is None:
            logger.warning("Cannot set open ref for %s — no price data yet", coin)
            return
        is_new = ticker not in self._coinbase_open_ref
        self._coinbase_open_ref[ticker] = price
        if is_new:
            active = self._active_tickers.get(coin)
            if active and active != ticker:
                logger.info(
                    "New %s contract detected: %s, ref price: $%.4f",
                    coin, ticker, price
                )
            else:
                logger.info(
                    "Mid-contract startup: using current price as ref for %s (%s) = $%.4f",
                    coin, ticker, price
                )

    # -----------------------------------------------------------------------
    # Core signal logic
    # -----------------------------------------------------------------------

    def _strategy_lag_arb(self, coin: str, contract: dict) -> dict | None:
        """
        Strategy 1: Spot price lag arbitrage.
        Returns a signal dict or None.
        """
        ticker = contract["ticker"]
        close_time = contract.get("close_time", "")
        time_remaining = _time_remaining_seconds(close_time) if close_time else 0

        # Gate: time window 3–12 minutes
        if not (180 <= time_remaining <= 720):
            return None

        # Gate: minimum price history
        if not self._store.has_min_history(coin, 90):
            return None

        yes_ask, no_ask = self._get_contract_prices(contract)
        kalshi_yes_prob = yes_ask

        # Opening reference
        opening_ref = self._coinbase_open_ref.get(ticker)
        if opening_ref is None:
            return None

        spot_now = self._store.get_current_price(coin)
        if spot_now is None:
            return None

        pct_from_open = (spot_now - opening_ref) / opening_ref * 100.0
        mom_1m = self._store.get_momentum_pct(coin, 1) or 0.0
        mom_2m = self._store.get_momentum_pct(coin, 2) or 0.0

        # Logistic true probability
        raw = pct_from_open * 3.0 + mom_1m * 5.0
        true_yes_prob = 1.0 / (1.0 + math.exp(-raw))

        lag = true_yes_prob - kalshi_yes_prob
        min_edge = self._settings.get("min_net_edge", 0.04)

        if lag > 0.15:
            direction = "YES"
            entry_price = yes_ask
            fee = kalshi_fee(entry_price)
            net_edge = (true_yes_prob * 1.00) - entry_price - fee
        elif lag < -0.15:
            direction = "NO"
            entry_price = no_ask
            true_no_prob = 1.0 - true_yes_prob
            fee = kalshi_fee(entry_price)
            net_edge = (true_no_prob * 1.00) - entry_price - fee
        else:
            return None

        if net_edge <= min_edge:
            return None

        confidence = min(99, int(net_edge * 300))

        return {
            "coin": coin,
            "ticker": ticker,
            "series_ticker": contract.get("series_ticker", ""),
            "strategy": "LAG_ARB",
            "direction": direction,
            "entry_yes_price": yes_ask,
            "entry_no_price": no_ask,
            "kalshi_yes_prob": kalshi_yes_prob,
            "true_yes_prob": true_yes_prob,
            "lag": lag,
            "net_edge": net_edge,
            "time_remaining": time_remaining,
            "opening_ref": opening_ref,
            "entry_spot": spot_now,
            "confidence": confidence,
            "open_time": contract.get("open_time", ""),
            "close_time": close_time,
            "fee_yes": kalshi_fee(yes_ask),
            "fee_no": kalshi_fee(no_ask),
        }

    def _strategy_sum_arb(self, coin: str, contract: dict) -> dict | None:
        """
        Strategy 2: YES+NO sum arbitrage.
        If total cost < $1.00 after fees, buy both for guaranteed profit.
        """
        ticker = contract["ticker"]
        close_time = contract.get("close_time", "")
        time_remaining = _time_remaining_seconds(close_time) if close_time else 0

        if not (180 <= time_remaining <= 720):
            return None

        yes_ask, no_ask = self._get_contract_prices(contract)
        fee_yes = kalshi_fee(yes_ask)
        fee_no = kalshi_fee(no_ask)
        total = yes_ask + no_ask + fee_yes + fee_no
        net_profit = 1.00 - total

        if net_profit <= 0.03:
            return None

        confidence = min(99, int(net_profit * 500))

        return {
            "coin": coin,
            "ticker": ticker,
            "series_ticker": contract.get("series_ticker", ""),
            "strategy": "SUM_ARB",
            "direction": "BOTH",
            "entry_yes_price": yes_ask,
            "entry_no_price": no_ask,
            "kalshi_yes_prob": yes_ask,
            "true_yes_prob": 0.5,
            "lag": 0.0,
            "net_edge": net_profit,
            "time_remaining": time_remaining,
            "opening_ref": self._coinbase_open_ref.get(ticker),
            "entry_spot": self._store.get_current_price(coin),
            "confidence": confidence,
            "open_time": contract.get("open_time", ""),
            "close_time": close_time,
            "fee_yes": fee_yes,
            "fee_no": fee_no,
        }

    # -----------------------------------------------------------------------
    # Main scan — call every 5 seconds from bot loop
    # -----------------------------------------------------------------------

    def scan(self, active_contracts: dict[str, dict], open_position_tickers: set[str]) -> list[dict]:
        """
        Scan all active contracts for signals.
        Returns a list of signal dicts (may be empty).
        Also updates internal scanner rows for GUI display.
        """
        signals = []
        scanner_data = {}

        lag_arb_enabled = self._settings.get("lag_arb_enabled", True)
        sum_arb_enabled = self._settings.get("sum_arb_enabled", True)
        enabled_coins = self._settings.get("enabled_coins", set(COINS))

        for coin in COINS:
            contract = active_contracts.get(coin)
            if contract is None:
                scanner_data[coin] = {
                    "coin": coin,
                    "kalshi_yes_pct": None,
                    "true_yes_pct": None,
                    "lag": None,
                    "net_edge": None,
                    "time_remaining": None,
                    "signal": "NO_CONTRACT",
                }
                continue

            ticker = contract["ticker"]

            # Manage opening reference
            prev_ticker = self._active_tickers.get(coin)
            if prev_ticker != ticker:
                self._active_tickers[coin] = ticker
                self._update_open_ref(coin, ticker)
            elif ticker not in self._coinbase_open_ref:
                self._update_open_ref(coin, ticker)

            # Build scanner row (always shown in GUI)
            try:
                yes_ask, no_ask = self._get_contract_prices(contract)
                opening_ref = self._coinbase_open_ref.get(ticker)
                spot_now = self._store.get_current_price(coin)
                time_remaining = _time_remaining_seconds(contract.get("close_time", ""))

                true_yes_prob = None
                lag = None
                if opening_ref and spot_now:
                    pct_from_open = (spot_now - opening_ref) / opening_ref * 100.0
                    mom_1m = self._store.get_momentum_pct(coin, 1) or 0.0
                    raw = pct_from_open * 3.0 + mom_1m * 5.0
                    true_yes_prob = 1.0 / (1.0 + math.exp(-raw))
                    lag = true_yes_prob - yes_ask

                scanner_data[coin] = {
                    "coin": coin,
                    "kalshi_yes_pct": yes_ask * 100,
                    "true_yes_pct": true_yes_prob * 100 if true_yes_prob is not None else None,
                    "lag": lag * 100 if lag is not None else None,
                    "net_edge": None,
                    "time_remaining": time_remaining,
                    "signal": "WAITING",
                }
            except Exception as e:
                logger.debug("Scanner row build error for %s: %s", coin, e)
                scanner_data[coin] = {"coin": coin, "signal": "ERROR"}

            # Skip disabled coins
            if coin not in enabled_coins:
                continue

            # Skip if already in open position
            if ticker in open_position_tickers:
                scanner_data[coin]["signal"] = "OPEN_POSITION"
                continue

            # Run strategies
            signal = None
            if lag_arb_enabled:
                signal = self._strategy_lag_arb(coin, contract)

            if signal is None and sum_arb_enabled:
                signal = self._strategy_sum_arb(coin, contract)

            if signal:
                scanner_data[coin]["signal"] = "SIGNAL"
                scanner_data[coin]["net_edge"] = signal["net_edge"]
                signals.append(signal)

        with self._scanner_lock:
            self._scanner_rows = scanner_data

        return signals

    def get_scanner_rows(self) -> dict[str, dict]:
        with self._scanner_lock:
            return dict(self._scanner_rows)
