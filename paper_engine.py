"""
paper_engine.py — Paper trading engine.

Simulates order entry and settlement without real money.
PAPER_MODE = True (hardcoded; set to False only when ready for live trading).

Starting balance: $50.00
Bet size: $1.00 per trade (BOTH = $0.50 YES + $0.50 NO)
Max open positions: 4
"""

import logging
import threading
from datetime import datetime, timezone
from typing import Callable

import storage
from kalshi_client import kalshi_fee
from price_feed import PriceStore

logger = logging.getLogger(__name__)

PAPER_MODE = True
STARTING_BALANCE = 50.00


def _parse_dt(iso_str: str) -> datetime:
    s = iso_str.rstrip("Z")
    if "+" in s:
        s = s.split("+")[0]
    dt = datetime.fromisoformat(s)
    return dt.replace(tzinfo=timezone.utc)


class PaperEngine:
    def __init__(self, store: PriceStore, settings: dict):
        self._store = store
        self._settings = settings  # live reference

        self._lock = threading.RLock()  # RLock: balance and positions accessed from nested calls
        self._balance = STARTING_BALANCE
        self._open_positions: dict[str, dict] = {}  # {ticker: position_dict}

        # Callbacks → GUI signals
        self.on_trade_completed: Callable[[dict], None] | None = None
        self.on_balance_updated: Callable[[float], None] | None = None

    # -----------------------------------------------------------------------
    # Public state accessors
    # -----------------------------------------------------------------------

    @property
    def balance(self) -> float:
        with self._lock:
            return self._balance

    @property
    def open_positions(self) -> dict[str, dict]:
        with self._lock:
            return dict(self._open_positions)

    @property
    def open_position_tickers(self) -> set[str]:
        with self._lock:
            return set(self._open_positions.keys())

    # -----------------------------------------------------------------------
    # Enter position
    # -----------------------------------------------------------------------

    def enter(self, signal: dict) -> bool:
        """
        Attempt to enter a paper position based on signal.
        Returns True if entered, False if skipped.
        """
        if not PAPER_MODE:
            raise RuntimeError("enter() called outside PAPER_MODE")

        ticker = signal["ticker"]
        bet_size = self._settings.get("bet_size", 1.00)
        max_positions = self._settings.get("max_positions", 4)

        with self._lock:
            if ticker in self._open_positions:
                logger.debug("Already in position for %s", ticker)
                return False
            if len(self._open_positions) >= max_positions:
                logger.debug("Max positions (%d) reached", max_positions)
                return False
            if self._balance < bet_size:
                logger.warning("Insufficient balance ($%.2f < $%.2f)", self._balance, bet_size)
                return False

            self._balance -= bet_size

            position = {
                "ticker": ticker,
                "series_ticker": signal["series_ticker"],
                "coin": signal["coin"],
                "strategy": signal["strategy"],
                "direction": signal["direction"],
                "entry_yes_price": signal["entry_yes_price"],
                "entry_no_price": signal["entry_no_price"],
                "bet_size": bet_size,
                "open_time": signal.get("open_time", ""),
                "close_time": signal.get("close_time", ""),
                "opening_ref": signal.get("opening_ref"),
                "entry_spot": signal.get("entry_spot"),
                "fee_yes": signal.get("fee_yes", 0.0),
                "fee_no": signal.get("fee_no", 0.0),
                "confidence": signal.get("confidence", 0),
                "net_edge": signal.get("net_edge", 0.0),
                "entered_at": datetime.utcnow().isoformat(),
            }
            self._open_positions[ticker] = position

        logger.info(
            "[PAPER] Entered %s %s @ YES=%.2f NO=%.2f | edge=%.3f | conf=%d%%",
            signal["coin"], signal["direction"],
            signal["entry_yes_price"], signal["entry_no_price"],
            signal["net_edge"], signal.get("confidence", 0),
        )
        return True

    # -----------------------------------------------------------------------
    # Settlement check — call every 5 seconds from bot loop
    # -----------------------------------------------------------------------

    def check_settlements(self) -> None:
        """Settle any positions whose close_time has passed."""
        now = datetime.now(timezone.utc)

        with self._lock:
            to_settle = [
                pos for pos in self._open_positions.values()
                if pos.get("close_time") and _parse_dt(pos["close_time"]) <= now
            ]

        for pos in to_settle:
            self._settle(pos)

    def _settle(self, pos: dict) -> None:
        ticker = pos["ticker"]
        coin = pos["coin"]
        close_time = pos["close_time"]
        opening_ref = pos.get("opening_ref")
        direction = pos["direction"]
        entry_yes = pos["entry_yes_price"]
        entry_no = pos["entry_no_price"]
        fee_yes = pos["fee_yes"]
        fee_no = pos["fee_no"]
        bet_size = pos["bet_size"]

        # Determine final spot price
        final_spot = storage.get_snapshot_price(coin, close_time)
        if final_spot is None:
            final_spot = self._store.get_current_price(coin)

        if direction == "BOTH":
            # Guaranteed $1.00 payout
            pnl = 1.00 - entry_yes - entry_no - fee_yes - fee_no
            outcome = "WIN"
        else:
            # YES wins if final_spot >= opening_ref
            if opening_ref is None or final_spot is None:
                outcome = "UNKNOWN"
                pnl = -entry_yes if direction == "YES" else -entry_no
            else:
                yes_wins = final_spot >= opening_ref
                if direction == "YES":
                    if yes_wins:
                        pnl = 1.00 - entry_yes - fee_yes
                        outcome = "WIN"
                    else:
                        pnl = -entry_yes
                        outcome = "LOSS"
                else:  # direction == "NO"
                    if not yes_wins:
                        pnl = 1.00 - entry_no - fee_no
                        outcome = "WIN"
                    else:
                        pnl = -entry_no
                        outcome = "LOSS"

        with self._lock:
            self._balance += pnl
            balance_after = self._balance
            self._open_positions.pop(ticker, None)

        trade_record = {
            "timestamp": datetime.utcnow().isoformat(),
            "coin": coin,
            "ticker": ticker,
            "series_ticker": pos.get("series_ticker", ""),
            "strategy": pos.get("strategy", ""),
            "direction": direction,
            "entry_price": entry_yes if direction in ("YES", "BOTH") else entry_no,
            "bet_size": bet_size,
            "fee": fee_yes + fee_no,
            "opening_ref": opening_ref,
            "final_spot": final_spot,
            "outcome": outcome,
            "pnl": round(pnl, 4),
            "balance_after": round(balance_after, 4),
            "confidence": pos.get("confidence", 0),
            "net_edge": pos.get("net_edge", 0.0),
        }

        storage.insert_trade(trade_record)
        storage.insert_pnl_history(balance_after)

        logger.info(
            "[PAPER] Settled %s %s | outcome=%s | pnl=$%.4f | balance=$%.2f",
            coin, direction, outcome, pnl, balance_after,
        )

        if self.on_trade_completed:
            try:
                self.on_trade_completed(trade_record)
            except Exception as e:
                logger.debug("on_trade_completed callback error: %s", e)

        if self.on_balance_updated:
            try:
                self.on_balance_updated(balance_after)
            except Exception as e:
                logger.debug("on_balance_updated callback error: %s", e)

    # -----------------------------------------------------------------------
    # Estimated unrealised P&L for a position
    # -----------------------------------------------------------------------

    def estimated_pnl(self, ticker: str) -> float:
        with self._lock:
            pos = self._open_positions.get(ticker)
        if pos is None:
            return 0.0
        direction = pos["direction"]
        if direction == "BOTH":
            return 1.00 - pos["entry_yes_price"] - pos["entry_no_price"] - pos["fee_yes"] - pos["fee_no"]
        elif direction == "YES":
            return 1.00 - pos["entry_yes_price"] - pos["fee_yes"]
        else:
            return 1.00 - pos["entry_no_price"] - pos["fee_no"]
