"""
main.py — Entry point and thread orchestration for Kalshi 15-min arbitrage bot.

Thread layout:
  Main thread  : PySide6 GUI (mandatory for Qt)
  Thread 1     : Coinbase WebSocket price feed
  Thread 2     : Binance WebSocket price feed
  Thread 3     : Bot loop (Kalshi poll → signal engine → paper engine) every 5s
  Thread 4     : DB snapshot writer

All GUI updates go through Qt signals emitted from background threads → main thread slots.
"""

import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone

from dotenv import load_dotenv

# ---- must import before any Qt widget creation ----
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

import storage
from gui import BotSignals, MainWindow, QtLogHandler
from kalshi_client import KalshiClient
from paper_engine import PaperEngine
from price_feed import BinanceFeed, CoinbaseFeed, KalshiWebSocket, PriceStore
from signal_engine import SignalEngine

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

def setup_logging(signals: BotSignals) -> None:
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    # Console handler
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    root.addHandler(ch)

    # Qt GUI log handler
    qh = QtLogHandler(signals)
    qh.setFormatter(fmt)
    root.addHandler(qh)


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Bot controller
# ---------------------------------------------------------------------------

class BotController:
    """
    Owns all background threads and the main bot loop.
    GUI calls start() / stop() on the main thread.
    """

    DEMO_BALANCE_REFRESH_SECS = 30
    SNAPSHOT_INTERVAL_SECS = 5

    def __init__(self, signals: BotSignals):
        self._signals = signals
        self._running = False
        self._stop_event = threading.Event()

        # Shared settings dict — GUI settings tab mutates it live
        self._settings: dict = {
            "min_net_edge": 0.04,
            "max_positions": 4,
            "bet_size": 1.00,
            "lag_arb_enabled": True,
            "sum_arb_enabled": True,
            "enabled_coins": {"BTC", "ETH", "SOL", "XRP"},
        }

        # Core components
        self._store = PriceStore()
        self._kalshi: KalshiClient | None = None
        self._paper: PaperEngine | None = None
        self._signal_engine: SignalEngine | None = None
        self._coinbase: CoinbaseFeed | None = None
        self._binance: BinanceFeed | None = None
        self._kalshi_ws: KalshiWebSocket | None = None

        # Reference to GUI window for direct updates (set after window creation)
        self.window: MainWindow | None = None

        self._demo_balance_last_refresh = 0.0
        self._snapshot_last_write = 0.0

    @property
    def settings(self) -> dict:
        return self._settings

    # -----------------------------------------------------------------------
    # Initialise Kalshi client (called once on first start)
    # -----------------------------------------------------------------------

    def _init_kalshi(self) -> bool:
        api_key_id = os.getenv("KALSHI_API_KEY_ID", "")
        pem_path = os.getenv("KALSHI_PRIVATE_KEY_PATH", "")
        if not api_key_id or not pem_path:
            logger.error(
                "Missing KALSHI_API_KEY_ID or KALSHI_PRIVATE_KEY_PATH in .env — cannot start"
            )
            return False
        try:
            self._kalshi = KalshiClient(api_key_id, pem_path)
        except SystemExit:
            return False
        except Exception as e:
            logger.error("KalshiClient init failed: %s", e)
            return False

        # Discover XRP series ticker
        xrp_ticker = self._kalshi.discover_xrp_series()
        if xrp_ticker is None:
            logger.warning("XRP series not found — XRP will be skipped")

        return True

    # -----------------------------------------------------------------------
    # Start / Stop
    # -----------------------------------------------------------------------

    def start(self) -> None:
        if self._running:
            return
        logger.info("Bot starting…")

        if self._kalshi is None:
            if not self._init_kalshi():
                logger.error("Bot failed to start — check credentials")
                return

        # Wire paper engine callbacks → Qt signals
        if self._paper is None:
            self._paper = PaperEngine(self._store, self._settings)
            self._paper.on_trade_completed = lambda t: self._signals.trade_completed.emit(t)
            self._paper.on_balance_updated = lambda b: self._signals.balance_updated.emit(b)

        if self._signal_engine is None:
            self._signal_engine = SignalEngine(self._kalshi, self._store, self._settings)
            self._signal_engine._on_update = self._signal_engine.update_ws_price

        # Wire price store callback → Qt signal
        self._store.on_price_update = lambda coin, price: self._signals.price_updated.emit(coin, price)

        # Start price feeds
        if self._coinbase is None:
            self._coinbase = CoinbaseFeed(self._store)
            self._coinbase.bootstrap_rest()
            self._coinbase.start()

        if self._binance is None:
            self._binance = BinanceFeed(self._store)
            self._binance.start()

        # Start Kalshi WebSocket
        if self._kalshi_ws is None:
            self._kalshi_ws = KalshiWebSocket(
                self._kalshi,
                on_update=self._signal_engine.update_ws_price,
            )
            self._kalshi_ws.start()

        self._running = True
        self._stop_event.clear()

        # Bot loop thread
        t = threading.Thread(target=self._bot_loop, daemon=True, name="bot-loop")
        t.start()

        self._signals.started.emit()
        logger.info("Bot started (PAPER_MODE=True)")

    def stop(self) -> None:
        if not self._running:
            return
        logger.info("Bot stopping (existing positions will settle normally)…")
        self._running = False
        self._stop_event.set()
        self._signals.stopped.emit()

    # -----------------------------------------------------------------------
    # Main bot loop — runs every 5 seconds in background thread
    # -----------------------------------------------------------------------

    def _bot_loop(self) -> None:
        logger.info("Bot loop started")
        while self._running:
            loop_start = time.time()
            try:
                self._bot_tick()
            except Exception as e:
                logger.exception("Bot loop tick error: %s", e)
            elapsed = time.time() - loop_start
            sleep_time = max(0, 5.0 - elapsed)
            self._stop_event.wait(timeout=sleep_time)
            if self._stop_event.is_set():
                break
        logger.info("Bot loop stopped")

    def _bot_tick(self) -> None:
        # 1. Fetch active contracts
        contracts = self._kalshi.get_all_active_contracts()

        # 2. Check settlements
        self._paper.check_settlements()

        # 3. Update Kalshi WS subscriptions with current tickers
        current_tickers = [c.get("ticker") for c in contracts.values() if c.get("ticker")]
        if self._kalshi_ws and current_tickers:
            self._kalshi_ws.subscribe(current_tickers)

        # 4. Run signal engine
        open_tickers = self._paper.open_position_tickers
        signals = self._signal_engine.scan(contracts, open_tickers)

        # 5. Enter paper positions for each signal
        for signal in signals:
            entered = self._paper.enter(signal)
            if entered:
                logger.info(
                    "[PAPER TRADE] %s %s @ YES=%.2f | edge=%.3f | conf=%d%%",
                    signal["coin"], signal["direction"],
                    signal["entry_yes_price"], signal["net_edge"],
                    signal.get("confidence", 0),
                )

        # 6. Emit scanner rows to GUI
        rows = self._signal_engine.get_scanner_rows()
        self._signals.signal_updated.emit(rows)

        # 7. Emit balance
        self._signals.balance_updated.emit(self._paper.balance)

        # 8. Save price snapshots every 5 seconds
        now = time.time()
        if now - self._snapshot_last_write >= self.SNAPSHOT_INTERVAL_SECS:
            for coin in ["BTC", "ETH", "SOL", "XRP"]:
                price = self._store.get_current_price(coin)
                if price is not None:
                    storage.insert_price_snapshot(coin, price)
            storage.insert_pnl_history(self._paper.balance)
            self._snapshot_last_write = now

        # 9. Refresh Kalshi demo balance every 30 seconds
        if now - self._demo_balance_last_refresh >= self.DEMO_BALANCE_REFRESH_SECS:
            try:
                demo_bal = self._kalshi.get_balance()
                # Emit via signal so GUI can update on main thread
                if self.window:
                    # Schedule on main thread via timer (safest approach)
                    QTimer.singleShot(0, lambda b=demo_bal: self.window.set_demo_balance(b))
            except Exception as e:
                logger.debug("Demo balance refresh error: %s", e)
            self._demo_balance_last_refresh = now

        # 10. Update open positions display every tick (via main thread schedule)
        positions = self._paper.open_positions
        if self.window:
            paper_ref = self._paper
            QTimer.singleShot(
                0, lambda p=positions, pe=paper_ref: self.window.update_positions(p, pe)
            )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    load_dotenv()

    # Initialise database
    storage.init_db()

    # Qt application — MUST be on main thread
    app = QApplication(sys.argv)
    app.setApplicationName("Kalshi Arb Bot")

    # Qt signal bridge
    signals = BotSignals()

    # Setup logging (needs signals for Qt log handler)
    setup_logging(signals)

    logger.info("=" * 60)
    logger.info("Kalshi 15-Minute Arbitrage Bot — PAPER MODE")
    logger.info("=" * 60)

    # Bot controller
    bot = BotController(signals)

    # Bot control callbacks for GUI start/stop buttons
    bot_control = {
        "start": bot.start,
        "stop": bot.stop,
    }

    # Create main window
    window = MainWindow(signals, bot.settings, bot_control)
    bot.window = window
    window.show()

    # Refresh P&L chart and trade history once on startup
    QTimer.singleShot(2000, window._refresh_pnl_chart)
    QTimer.singleShot(2000, window._refresh_trade_history)
    QTimer.singleShot(2000, window._refresh_stats)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
