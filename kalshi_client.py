"""
kalshi_client.py — Kalshi Demo API client.

Key facts:
 - Base URL  : https://demo-api.kalshi.co
 - Path prefix: /trade-api/v2
 - Auth      : RSA-PSS SHA256 headers (no OAuth)
 - Balance   : returned in cents — divide by 100 for dollars
 - Prices    : only *_dollars fields are valid (integer cent fields removed March 5 2026)
 - Orders    : limit orders only (market orders removed Feb 2026)
"""

import base64
import datetime
import logging
import math
import sys
import time
import uuid
from pathlib import Path

import requests
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

logger = logging.getLogger(__name__)

BASE_URL = "https://demo-api.kalshi.co"
PATH_PREFIX = "/trade-api/v2"

COINS = ["BTC", "ETH", "SOL", "XRP"]
SERIES_TICKERS = {
    "BTC": "KXBTC15M",
    "ETH": "KXETH15M",
    "SOL": "KXSOL15M",
    # XRP is discovered at runtime via /series?asset_ticker=XRP
}


# ---------------------------------------------------------------------------
# PEM validation
# ---------------------------------------------------------------------------

def validate_pem(path: str) -> None:
    """Validate PEM file structure. Exit loudly if malformed."""
    p = Path(path)
    if not p.exists():
        print(f"ERROR: PEM file not found at {path}")
        sys.exit(1)
    lines = p.read_text().strip().splitlines()
    if not lines[0].startswith("-----BEGIN"):
        print(
            "ERROR: PEM file is malformed. Each line must be 64 chars.\n"
            "Re-download your key from demo.kalshi.com"
        )
        sys.exit(1)
    body_lines = lines[1:-1]
    for line in body_lines:
        if len(line) != 64:
            print(
                "ERROR: PEM file is malformed. Each line must be 64 chars.\n"
                "Re-download your key from demo.kalshi.com"
            )
            sys.exit(1)
    logger.info("PEM file validated OK: %s", path)


# ---------------------------------------------------------------------------
# Key loading & signing
# ---------------------------------------------------------------------------

def load_private_key(path: str):
    with open(path, "rb") as f:
        return serialization.load_pem_private_key(
            f.read(), password=None, backend=default_backend()
        )


def make_headers(private_key, api_key_id: str, method: str, path: str) -> dict:
    """Build the 3 required Kalshi auth headers for a request."""
    ts = str(int(datetime.datetime.now().timestamp() * 1000))
    # CRITICAL: strip query params before signing
    path_no_query = path.split("?")[0]
    msg = f"{ts}{method}{path_no_query}".encode("utf-8")
    sig = private_key.sign(
        msg,
        padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()),
            salt_length=padding.PSS.DIGEST_LENGTH,
        ),
        hashes.SHA256(),
    )
    return {
        "KALSHI-ACCESS-KEY": api_key_id,
        "KALSHI-ACCESS-TIMESTAMP": ts,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode("utf-8"),
        "Content-Type": "application/json",
    }


# ---------------------------------------------------------------------------
# Fee formula (confirmed from Kalshi docs)
# ---------------------------------------------------------------------------

def kalshi_fee(price_dollars: float) -> float:
    """
    Kalshi per-contract fee in dollars.
    fee = ceil(0.07 * p * (1-p) * 100) / 100
    """
    p = price_dollars
    return math.ceil(0.07 * p * (1 - p) * 100) / 100


# ---------------------------------------------------------------------------
# KalshiClient
# ---------------------------------------------------------------------------

class KalshiClient:
    def __init__(self, api_key_id: str, private_key_path: str):
        validate_pem(private_key_path)
        self._api_key_id = api_key_id
        self._private_key = load_private_key(private_key_path)
        self._session = requests.Session()
        self._session.headers.update({"Accept": "application/json"})
        # Discovered at runtime for XRP
        self._xrp_series_ticker: str | None = None

    # -----------------------------------------------------------------------
    # Internal HTTP helpers
    # -----------------------------------------------------------------------

    def _get(self, path: str, params: dict | None = None, retries: int = 3) -> dict:
        """Authenticated GET. path is the full /trade-api/v2/... path."""
        url = BASE_URL + path
        for attempt in range(retries):
            headers = make_headers(self._private_key, self._api_key_id, "GET", path)
            try:
                r = self._session.get(url, headers=headers, params=params, timeout=10)
                r.raise_for_status()
                return r.json()
            except requests.HTTPError as e:
                logger.warning("GET %s attempt %d HTTP error: %s", path, attempt + 1, e)
                if attempt == retries - 1:
                    raise
                time.sleep(0.5 * (attempt + 1))
            except requests.RequestException as e:
                logger.warning("GET %s attempt %d error: %s", path, attempt + 1, e)
                if attempt == retries - 1:
                    raise
                time.sleep(0.5 * (attempt + 1))
        return {}

    def _post(self, path: str, body: dict) -> dict:
        """Authenticated POST."""
        url = BASE_URL + path
        headers = make_headers(self._private_key, self._api_key_id, "POST", path)
        r = self._session.post(url, headers=headers, json=body, timeout=10)
        r.raise_for_status()
        return r.json()

    # -----------------------------------------------------------------------
    # Balance
    # -----------------------------------------------------------------------

    def get_balance(self) -> float:
        """Return demo account balance in dollars."""
        try:
            data = self._get(f"{PATH_PREFIX}/portfolio/balance")
            cents = data.get("balance", 0)
            return cents / 100.0
        except Exception:
            try:
                data = self._get(f"{PATH_PREFIX}/account/balance")
                cents = data.get("balance", 0)
                return cents / 100.0
            except Exception as e:
                logger.error("Failed to fetch balance: %s", e)
                return 0.0

    # -----------------------------------------------------------------------
    # Series / market discovery
    # -----------------------------------------------------------------------

    def discover_xrp_series(self) -> str | None:
        """
        Discover the XRP 15-minute series ticker at runtime.
        GET /trade-api/v2/series?asset_ticker=XRP
        """
        try:
            data = self._get(f"{PATH_PREFIX}/series", params={"asset_ticker": "XRP"})
            series_list = data.get("series", [])
            for s in series_list:
                freq = (s.get("frequency") or "").lower()
                title = (s.get("title") or "").lower()
                ticker = s.get("ticker", "")
                if "15m" in freq or "15 min" in title or "15m" in ticker.lower():
                    logger.info("XRP 15m series discovered: %s (title=%s)", ticker, s.get("title"))
                    print(f"[XRP Series] Discovered: {ticker} | title={s.get('title')}")
                    self._xrp_series_ticker = ticker
                    return ticker
            logger.warning("No XRP 15m series found. Available: %s", [s.get("ticker") for s in series_list])
        except Exception as e:
            logger.error("discover_xrp_series failed: %s", e)
        return None

    def get_series_ticker(self, coin: str) -> str | None:
        if coin == "XRP":
            return self._xrp_series_ticker
        return SERIES_TICKERS.get(coin)

    # -----------------------------------------------------------------------
    # Active contract fetching
    # -----------------------------------------------------------------------

    def get_active_contract(self, coin: str) -> dict | None:
        """
        Return the current active 15-minute contract for a coin, or None.
        Uses only *_dollars price fields (integer cent fields removed March 5 2026).
        """
        series_ticker = self.get_series_ticker(coin)
        if not series_ticker:
            logger.warning("No series ticker for %s", coin)
            return None
        path = f"{PATH_PREFIX}/markets"
        params = {"series_ticker": series_ticker, "status": "active", "limit": 1}
        try:
            time.sleep(0.1)  # light throttle — well within 20 req/s limit
            data = self._get(path, params=params)
            markets = data.get("markets", [])
            if not markets:
                return None
            contract = markets[0]
            # Validate required _dollars fields exist
            if "yes_ask_dollars" not in contract or "no_ask_dollars" not in contract:
                logger.warning(
                    "Contract for %s missing _dollars fields: %s",
                    coin, list(contract.keys())
                )
                return None
            return contract
        except Exception as e:
            logger.error("get_active_contract(%s) failed: %s", coin, e)
            return None

    def get_all_active_contracts(self) -> dict[str, dict]:
        """Return {coin: contract} for all four coins."""
        result = {}
        for coin in COINS:
            contract = self.get_active_contract(coin)
            if contract:
                result[coin] = contract
        return result

    # -----------------------------------------------------------------------
    # Order placement (paper mode – included for future real trading)
    # -----------------------------------------------------------------------

    def place_limit_order(
        self,
        ticker: str,
        action: str,
        side: str,
        count: int,
        yes_price_cents: int,
    ) -> dict:
        """
        Place a LIMIT order (market orders removed Feb 2026).
        yes_price is in CENTS (integer) for order placement only.
        action: "buy" | "sell"
        side  : "yes" | "no"
        """
        body = {
            "ticker": ticker,
            "action": action,
            "side": side,
            "count": count,
            "type": "limit",
            "yes_price": yes_price_cents,
            "client_order_id": str(uuid.uuid4()),
        }
        return self._post(f"{PATH_PREFIX}/portfolio/orders", body)

    # -----------------------------------------------------------------------
    # WebSocket auth helper
    # -----------------------------------------------------------------------

    def ws_headers(self) -> dict:
        """Headers for authenticating the Kalshi WebSocket connection."""
        return make_headers(
            self._private_key,
            self._api_key_id,
            "GET",
            "/trade-api/ws/v2",
        )
