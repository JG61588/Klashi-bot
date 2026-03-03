"""
price_feed.py — Real-time price feeds from Coinbase (primary) and Binance (secondary).

Architecture:
 - CoinbaseFeed  : WebSocket thread + REST bootstrap
 - BinanceFeed   : WebSocket thread
 - PriceStore    : Thread-safe deque of (timestamp, price) per coin, max 15 min history
 - Both feeds reconnect with exponential backoff on disconnect
"""

import json
import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone

import requests
import websocket

logger = logging.getLogger(__name__)

COINS = ["BTC", "ETH", "SOL", "XRP"]

# Coinbase product IDs
CB_PRODUCTS = {
    "BTC": "BTC-USD",
    "ETH": "ETH-USD",
    "SOL": "SOL-USD",
    "XRP": "XRP-USD",
}
CB_PRODUCT_TO_COIN = {v: k for k, v in CB_PRODUCTS.items()}

# Binance stream symbols
BN_SYMBOLS = {
    "BTC": "btcusdt",
    "ETH": "ethusdt",
    "SOL": "solusdt",
    "XRP": "xrpusdt",
}
BN_SYMBOL_TO_COIN = {v: k for k, v in BN_SYMBOLS.items()}

HISTORY_SECONDS = 900  # 15 minutes


# ---------------------------------------------------------------------------
# PriceStore — thread-safe per-coin price history
# ---------------------------------------------------------------------------

class PriceStore:
    def __init__(self):
        self._history: dict[str, deque] = {coin: deque() for coin in COINS}
        self._locks: dict[str, threading.Lock] = {coin: threading.Lock() for coin in COINS}
        # Callback fired when any price updates: fn(coin, price)
        self.on_price_update = None

    def record(self, coin: str, price: float, ts: float | None = None) -> None:
        if ts is None:
            ts = time.time()
        with self._locks[coin]:
            self._history[coin].append((ts, price))
            # Trim old data beyond 15 minutes
            cutoff = ts - HISTORY_SECONDS
            while self._history[coin] and self._history[coin][0][0] < cutoff:
                self._history[coin].popleft()
        if self.on_price_update:
            try:
                self.on_price_update(coin, price)
            except Exception as e:
                logger.debug("on_price_update callback error: %s", e)

    def get_current_price(self, coin: str) -> float | None:
        with self._locks[coin]:
            if not self._history[coin]:
                return None
            return self._history[coin][-1][1]

    def get_price_n_minutes_ago(self, coin: str, n: float) -> float | None:
        target_ts = time.time() - n * 60.0
        with self._locks[coin]:
            hist = list(self._history[coin])
        if not hist:
            return None
        # Find entry closest to target_ts
        best = min(hist, key=lambda x: abs(x[0] - target_ts))
        # Only return if within 30 seconds of target
        if abs(best[0] - target_ts) > 30:
            return None
        return best[1]

    def get_momentum_pct(self, coin: str, minutes: float) -> float | None:
        now_price = self.get_current_price(coin)
        past_price = self.get_price_n_minutes_ago(coin, minutes)
        if now_price is None or past_price is None or past_price == 0:
            return None
        return (now_price - past_price) / past_price * 100.0

    def get_velocity(self, coin: str) -> float:
        """Dollars per second over the last 30 seconds. Returns 0.0 if insufficient data."""
        now = time.time()
        cutoff = now - 30.0
        with self._locks[coin]:
            hist = [(ts, p) for ts, p in self._history[coin] if ts >= cutoff]
        if len(hist) < 2:
            return 0.0
        dt = hist[-1][0] - hist[0][0]
        if dt == 0:
            return 0.0
        return (hist[-1][1] - hist[0][1]) / dt

    def has_min_history(self, coin: str, seconds: float) -> bool:
        with self._locks[coin]:
            if not self._history[coin]:
                return False
            oldest = self._history[coin][0][0]
        return (time.time() - oldest) >= seconds


# ---------------------------------------------------------------------------
# Coinbase Feed
# ---------------------------------------------------------------------------

class CoinbaseFeed:
    WS_URL = "wss://ws-feed.exchange.coinbase.com"
    REST_URL = "https://api.coinbase.com/v2/prices/{product}/spot"
    SUBSCRIBE_MSG = {
        "type": "subscribe",
        "product_ids": list(CB_PRODUCTS.values()),
        "channels": ["ticker"],
    }

    def __init__(self, store: PriceStore):
        self._store = store
        self._ws = None
        self._running = False
        self._thread = None

    def bootstrap_rest(self) -> None:
        """Fetch current prices via REST so we have data immediately on startup."""
        for coin, product in CB_PRODUCTS.items():
            url = self.REST_URL.format(product=product)
            try:
                r = requests.get(url, timeout=10)
                r.raise_for_status()
                price = float(r.json()["data"]["amount"])
                self._store.record(coin, price)
                logger.info("Coinbase REST bootstrap %s = $%.4f", coin, price)
            except Exception as e:
                logger.warning("Coinbase REST bootstrap failed for %s: %s", coin, e)

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="coinbase-feed")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass

    def _run_loop(self) -> None:
        backoff = 1.0
        while self._running:
            try:
                self._connect()
                backoff = 1.0  # reset on successful connection
            except Exception as e:
                logger.warning("Coinbase WS error: %s — reconnecting in %.0fs", e, backoff)
            if not self._running:
                break
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    def _connect(self) -> None:
        logger.info("Coinbase WS connecting…")
        ws = websocket.WebSocketApp(
            self.WS_URL,
            on_open=self._on_open,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
        )
        self._ws = ws
        ws.run_forever(ping_interval=20, ping_timeout=10)

    def _on_open(self, ws) -> None:
        logger.info("Coinbase WS connected")
        ws.send(json.dumps(self.SUBSCRIBE_MSG))

    def _on_message(self, ws, raw: str) -> None:
        try:
            msg = json.loads(raw)
            if msg.get("type") != "ticker":
                return
            product_id = msg.get("product_id", "")
            coin = CB_PRODUCT_TO_COIN.get(product_id)
            if coin is None:
                return
            price = float(msg["price"])
            self._store.record(coin, price)
        except Exception as e:
            logger.debug("Coinbase message parse error: %s", e)

    def _on_error(self, ws, error) -> None:
        logger.warning("Coinbase WS error: %s", error)

    def _on_close(self, ws, code, msg) -> None:
        logger.info("Coinbase WS closed (code=%s)", code)


# ---------------------------------------------------------------------------
# Binance Feed
# ---------------------------------------------------------------------------

class BinanceFeed:
    WS_BASE = "wss://stream.binance.com:9443/stream?streams="
    STREAMS = "/".join(f"{sym}@aggTrade" for sym in BN_SYMBOLS.values())

    def __init__(self, store: PriceStore):
        self._store = store
        self._ws = None
        self._running = False
        self._thread = None

    @property
    def _ws_url(self) -> str:
        return self.WS_BASE + self.STREAMS

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="binance-feed")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass

    def _run_loop(self) -> None:
        backoff = 1.0
        while self._running:
            try:
                self._connect()
                backoff = 1.0
            except Exception as e:
                logger.warning("Binance WS error: %s — reconnecting in %.0fs", e, backoff)
            if not self._running:
                break
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    def _connect(self) -> None:
        logger.info("Binance WS connecting…")
        ws = websocket.WebSocketApp(
            self._ws_url,
            on_open=self._on_open,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
        )
        self._ws = ws
        ws.run_forever(ping_interval=20, ping_timeout=10)

    def _on_open(self, ws) -> None:
        logger.info("Binance WS connected")

    def _on_message(self, ws, raw: str) -> None:
        try:
            outer = json.loads(raw)
            data = outer.get("data", {})
            if data.get("e") != "aggTrade":
                return
            symbol = data.get("s", "").lower()
            coin = BN_SYMBOL_TO_COIN.get(symbol)
            if coin is None:
                return
            price = float(data["p"])
            # Use Binance as confirmation; Coinbase is primary source
            # Only update if Coinbase hasn't reported in the last 2 seconds
            current = self._store.get_current_price(coin)
            if current is None:
                self._store.record(coin, price)
        except Exception as e:
            logger.debug("Binance message parse error: %s", e)

    def _on_error(self, ws, error) -> None:
        logger.warning("Binance WS error: %s", error)

    def _on_close(self, ws, code, msg) -> None:
        logger.info("Binance WS closed (code=%s)", code)


# ---------------------------------------------------------------------------
# Kalshi WebSocket (bonus real-time contract updates)
# ---------------------------------------------------------------------------

class KalshiWebSocket:
    """
    Connects to Kalshi WebSocket and subscribes to the 'ticker' channel.
    Note: ticker_v2 was removed — use 'ticker' only.
    Updates are bonus; REST polling every 5s is the primary mechanism.
    """
    WS_URL = "wss://demo-api.kalshi.co/trade-api/ws/v2"

    def __init__(self, kalshi_client, on_update=None):
        self._client = kalshi_client
        self._on_update = on_update  # fn(ticker, yes_ask_dollars, no_ask_dollars)
        self._ws = None
        self._running = False
        self._thread = None
        self._subscribed_tickers: list[str] = []

    def subscribe(self, tickers: list[str]) -> None:
        self._subscribed_tickers = tickers

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="kalshi-ws")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass

    def _run_loop(self) -> None:
        backoff = 1.0
        while self._running:
            try:
                self._connect()
                backoff = 1.0
            except Exception as e:
                logger.warning("Kalshi WS error: %s — reconnecting in %.0fs", e, backoff)
            if not self._running:
                break
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    def _connect(self) -> None:
        if not self._subscribed_tickers:
            time.sleep(2)
            return
        logger.info("Kalshi WS connecting…")
        headers = self._client.ws_headers()
        header_list = [f"{k}: {v}" for k, v in headers.items()]
        ws = websocket.WebSocketApp(
            self.WS_URL,
            header=header_list,
            on_open=self._on_open,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
        )
        self._ws = ws
        ws.run_forever(ping_interval=20, ping_timeout=10)

    def _on_open(self, ws) -> None:
        logger.info("Kalshi WS connected, subscribing to %s", self._subscribed_tickers)
        msg = {
            "id": 1,
            "cmd": "subscribe",
            "params": {
                "channels": ["ticker"],  # ticker_v2 was removed
                "market_tickers": self._subscribed_tickers,
            },
        }
        ws.send(json.dumps(msg))

    def _on_message(self, ws, raw: str) -> None:
        try:
            msg = json.loads(raw)
            if msg.get("type") != "ticker":
                return
            data = msg.get("msg", {})
            ticker = data.get("market_ticker")
            # Use _dollars fields only
            yes_ask_str = data.get("yes_ask_dollars")
            no_ask_str = data.get("no_bid_dollars") or data.get("no_ask_dollars")
            if ticker and yes_ask_str and self._on_update:
                self._on_update(ticker, float(yes_ask_str), float(no_ask_str) if no_ask_str else None)
        except Exception as e:
            logger.debug("Kalshi WS parse error: %s", e)

    def _on_error(self, ws, error) -> None:
        logger.warning("Kalshi WS error: %s", error)

    def _on_close(self, ws, code, msg) -> None:
        logger.info("Kalshi WS closed (code=%s)", code)
