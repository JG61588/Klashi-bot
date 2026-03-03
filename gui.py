"""
gui.py — PySide6 dark-theme dashboard.

CRITICAL THREADING RULE:
  PySide6 runs on the main thread ONLY.
  Never call widget methods from background threads.
  Background threads emit Qt signals → GUI slots handle all widget updates.

Layout:
  Top bar   : Live coin prices (green/red/white based on 60s delta)
  Left panel: Balances, stats, P&L chart
  Center    : Signal scanner table (4 coins, always visible)
  Right     : Open positions with countdown
  Bottom    : Trade history (last 30)
  Tabs      : Dashboard | Logs | Settings
"""

import logging
import time
from datetime import datetime

from PySide6.QtCore import (
    Qt, QTimer, Signal, QObject, Slot,
)
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDoubleSpinBox, QGridLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QMainWindow, QPlainTextEdit,
    QPushButton, QSpinBox, QSplitter, QTabWidget, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

try:
    from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
    from matplotlib.figure import Figure
    MATPLOTLIB_OK = True
except ImportError:
    MATPLOTLIB_OK = False

logger = logging.getLogger(__name__)

COINS = ["BTC", "ETH", "SOL", "XRP"]

DARK_STYLE = """
QMainWindow, QWidget { background-color: #1a1a2e; color: #e0e0e0; }
QGroupBox { border: 1px solid #333355; border-radius: 4px; margin-top: 8px;
            color: #aaaacc; font-weight: bold; }
QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 4px; }
QTableWidget { background-color: #0f0f1e; gridline-color: #333355;
               color: #e0e0e0; selection-background-color: #2a2a5e; }
QTableWidget QHeaderView::section { background-color: #16213e; color: #aaaaff;
                                    border: 1px solid #333355; padding: 4px; }
QPushButton { border-radius: 4px; padding: 6px 16px; font-weight: bold; color: white; }
QPushButton#start_btn { background-color: #1a7a3e; }
QPushButton#start_btn:hover { background-color: #22a050; }
QPushButton#stop_btn  { background-color: #7a1a1a; }
QPushButton#stop_btn:hover  { background-color: #a02222; }
QPlainTextEdit { background-color: #0a0a18; color: #88ff88; font-family: monospace; }
QDoubleSpinBox, QSpinBox { background-color: #16213e; color: #e0e0e0;
                            border: 1px solid #333355; border-radius: 3px; }
QLabel#price_label { font-size: 14px; font-weight: bold; }
QLabel#balance_label { font-size: 16px; font-weight: bold; color: #88ffcc; }
QLabel#stat_label { font-size: 12px; color: #aaaacc; }
QTabWidget::pane { border: 1px solid #333355; }
QTabBar::tab { background: #16213e; color: #aaaacc; padding: 6px 14px; }
QTabBar::tab:selected { background: #1a1a2e; color: #ffffff; border-bottom: 2px solid #5555ff; }
"""


# ---------------------------------------------------------------------------
# Qt signal bridge — emit from any thread, receive on main thread
# ---------------------------------------------------------------------------

class BotSignals(QObject):
    price_updated        = Signal(str, float)  # coin, price
    signal_updated       = Signal(object)      # scanner row dict — object for cross-thread safety
    trade_completed      = Signal(object)      # settled trade record dict
    balance_updated      = Signal(float)       # new paper balance
    demo_balance_updated = Signal(float)       # Kalshi demo account balance
    positions_refresh    = Signal()            # trigger positions panel refresh
    log_message          = Signal(str)         # log line
    started              = Signal()
    stopped              = Signal()


# ---------------------------------------------------------------------------
# P&L Chart widget
# ---------------------------------------------------------------------------

class PnlChart(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        if MATPLOTLIB_OK:
            self._fig = Figure(figsize=(4, 2), facecolor="#0f0f1e")
            self._ax = self._fig.add_subplot(111)
            self._ax.set_facecolor("#0f0f1e")
            self._ax.tick_params(colors="#aaaacc", labelsize=8)
            for spine in self._ax.spines.values():
                spine.set_edgecolor("#333355")
            self._ax.set_ylabel("Balance $", color="#aaaacc", fontsize=8)
            self._canvas = FigureCanvas(self._fig)
            layout.addWidget(self._canvas)
            self._times: list = []
            self._balances: list = []
        else:
            layout.addWidget(QLabel("Install matplotlib for P&L chart"))

    def update_data(self, times: list, balances: list) -> None:
        if not MATPLOTLIB_OK:
            return
        self._times = times
        self._balances = balances
        self._ax.clear()
        self._ax.set_facecolor("#0f0f1e")
        self._ax.tick_params(colors="#aaaacc", labelsize=8)
        self._ax.set_ylabel("Balance $", color="#aaaacc", fontsize=8)
        if len(balances) >= 2:
            color = "#22dd88" if balances[-1] >= balances[0] else "#dd4444"
            self._ax.plot(balances, color=color, linewidth=1.5)
            self._ax.fill_between(range(len(balances)), balances, alpha=0.15, color=color)
        self._fig.tight_layout(pad=0.5)
        self._canvas.draw()


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self, signals: BotSignals, settings: dict, bot_control=None):
        super().__init__()
        self._signals = signals
        self._settings = settings  # live dict shared with bot
        self._bot_control = bot_control  # {"start": fn, "stop": fn}
        self._bot_running = False

        # Price tracking for colour coding (coin → price 60s ago)
        self._price_60s: dict[str, list] = {c: [] for c in COINS}  # list of (ts, price)
        self._current_prices: dict[str, float] = {}

        self.setWindowTitle("Kalshi 15-Min Arbitrage Bot — Paper Mode")
        self.resize(1400, 900)
        self.setStyleSheet(DARK_STYLE)

        self._build_ui()
        self._connect_signals()
        self._start_timers()

    # -----------------------------------------------------------------------
    # UI construction
    # -----------------------------------------------------------------------

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(8, 8, 8, 8)
        root_layout.setSpacing(6)

        # Top bar
        root_layout.addWidget(self._build_top_bar())

        # Tab widget
        self._tabs = QTabWidget()
        self._tabs.addTab(self._build_dashboard_tab(), "Dashboard")
        self._tabs.addTab(self._build_logs_tab(), "Logs")
        self._tabs.addTab(self._build_settings_tab(), "Settings")
        root_layout.addWidget(self._tabs, stretch=1)

    def _build_top_bar(self) -> QWidget:
        bar = QWidget()
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(4, 4, 4, 4)
        self._price_labels: dict[str, QLabel] = {}
        for coin in COINS:
            lbl = QLabel(f"{coin}  $—")
            lbl.setObjectName("price_label")
            lbl.setAlignment(Qt.AlignCenter)
            lbl.setMinimumWidth(200)
            self._price_labels[coin] = lbl
            layout.addWidget(lbl)
        layout.addStretch()

        # START / STOP
        self._start_btn = QPushButton("▶  START")
        self._start_btn.setObjectName("start_btn")
        self._start_btn.setFixedWidth(110)
        self._stop_btn = QPushButton("■  STOP")
        self._stop_btn.setObjectName("stop_btn")
        self._stop_btn.setFixedWidth(110)
        self._stop_btn.setEnabled(False)
        layout.addWidget(self._start_btn)
        layout.addWidget(self._stop_btn)
        return bar

    def _build_dashboard_tab(self) -> QWidget:
        widget = QWidget()
        # Single layout for this widget — do NOT create a second one
        outer = QVBoxLayout(widget)

        splitter = QSplitter(Qt.Horizontal)
        splitter.addWidget(self._build_left_panel())
        splitter.addWidget(self._build_center_panel())
        splitter.addWidget(self._build_right_panel())
        splitter.setSizes([280, 600, 320])

        outer.addWidget(splitter, stretch=1)
        outer.addWidget(self._build_bottom_panel())
        return widget

    def _build_left_panel(self) -> QWidget:
        w = QGroupBox("Account")
        layout = QVBoxLayout(w)

        self._paper_balance_lbl = QLabel("Paper Balance: $50.00")
        self._paper_balance_lbl.setObjectName("balance_label")
        self._demo_balance_lbl = QLabel("Demo Account: $—")
        self._demo_balance_lbl.setObjectName("stat_label")
        self._total_trades_lbl = QLabel("Total Trades: 0")
        self._total_trades_lbl.setObjectName("stat_label")
        self._win_rate_lbl = QLabel("Win Rate: —%")
        self._win_rate_lbl.setObjectName("stat_label")
        self._net_pnl_lbl = QLabel("Net P&L: $0.00")
        self._net_pnl_lbl.setObjectName("stat_label")

        for lbl in [
            self._paper_balance_lbl, self._demo_balance_lbl,
            self._total_trades_lbl, self._win_rate_lbl, self._net_pnl_lbl,
        ]:
            layout.addWidget(lbl)

        layout.addWidget(QLabel("P&L Chart:"))
        self._pnl_chart = PnlChart()
        layout.addWidget(self._pnl_chart)
        layout.addStretch()
        return w

    def _build_center_panel(self) -> QWidget:
        w = QGroupBox("Signal Scanner")
        layout = QVBoxLayout(w)

        self._scanner_table = QTableWidget(4, 7)
        self._scanner_table.setHorizontalHeaderLabels(
            ["Coin", "Kalshi YES%", "True YES%", "Lag", "Net Edge", "Time Left", "Signal"]
        )
        self._scanner_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self._scanner_table.verticalHeader().setVisible(False)
        self._scanner_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self._scanner_table.setSelectionMode(QTableWidget.NoSelection)
        self._scanner_table.setFixedHeight(160)

        # Pre-populate rows
        for i, coin in enumerate(COINS):
            self._scanner_table.setItem(i, 0, QTableWidgetItem(coin))
            for j in range(1, 7):
                self._scanner_table.setItem(i, j, QTableWidgetItem("—"))

        layout.addWidget(self._scanner_table)

        # Open positions in center-right area
        positions_group = QGroupBox("Open Positions")
        self._positions_layout = QVBoxLayout(positions_group)
        self._position_labels: dict[str, QLabel] = {}
        layout.addWidget(positions_group, stretch=1)
        return w

    def _build_right_panel(self) -> QWidget:
        w = QGroupBox("Open Positions Detail")
        self._right_positions_layout = QVBoxLayout(w)
        self._right_positions_layout.addWidget(QLabel("No open positions"))
        self._right_positions_layout.addStretch()
        return w

    def _build_bottom_panel(self) -> QWidget:
        w = QGroupBox("Trade History (last 30)")
        layout = QVBoxLayout(w)
        self._history_table = QTableWidget(0, 8)
        self._history_table.setHorizontalHeaderLabels(
            ["Time", "Coin", "Strategy", "Dir", "Entry", "Outcome", "P&L", "Balance"]
        )
        self._history_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self._history_table.verticalHeader().setVisible(False)
        self._history_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self._history_table.setFixedHeight(200)
        layout.addWidget(self._history_table)
        return w

    def _build_logs_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setMaximumBlockCount(2000)
        layout.addWidget(self._log_view)
        return w

    def _build_settings_tab(self) -> QWidget:
        w = QWidget()
        layout = QGridLayout(w)
        layout.setColumnStretch(1, 1)

        def add_row(row, label, widget):
            layout.addWidget(QLabel(label), row, 0, Qt.AlignRight)
            layout.addWidget(widget, row, 1)

        # Min net edge
        self._edge_spin = QDoubleSpinBox()
        self._edge_spin.setRange(0.01, 0.50)
        self._edge_spin.setSingleStep(0.01)
        self._edge_spin.setDecimals(3)
        self._edge_spin.setValue(self._settings.get("min_net_edge", 0.04))
        add_row(0, "Min net edge:", self._edge_spin)

        # Max positions
        self._max_pos_spin = QSpinBox()
        self._max_pos_spin.setRange(1, 20)
        self._max_pos_spin.setValue(self._settings.get("max_positions", 4))
        add_row(1, "Max positions:", self._max_pos_spin)

        # Bet size
        self._bet_spin = QDoubleSpinBox()
        self._bet_spin.setRange(0.10, 100.00)
        self._bet_spin.setSingleStep(0.50)
        self._bet_spin.setDecimals(2)
        self._bet_spin.setValue(self._settings.get("bet_size", 1.00))
        add_row(2, "Bet size ($):", self._bet_spin)

        # Strategy toggles
        self._lag_arb_chk = QCheckBox("Lag Arb")
        self._lag_arb_chk.setChecked(self._settings.get("lag_arb_enabled", True))
        layout.addWidget(self._lag_arb_chk, 3, 0, 1, 2)

        self._sum_arb_chk = QCheckBox("Sum Arb")
        self._sum_arb_chk.setChecked(self._settings.get("sum_arb_enabled", True))
        layout.addWidget(self._sum_arb_chk, 4, 0, 1, 2)

        # Coin toggles
        self._coin_checks: dict[str, QCheckBox] = {}
        enabled = self._settings.get("enabled_coins", set(COINS))
        for i, coin in enumerate(COINS):
            chk = QCheckBox(coin)
            chk.setChecked(coin in enabled)
            self._coin_checks[coin] = chk
            layout.addWidget(chk, 5 + i, 0, 1, 2)

        layout.setRowStretch(9, 1)

        # Wire settings changes → live dict
        self._edge_spin.valueChanged.connect(
            lambda v: self._settings.__setitem__("min_net_edge", v)
        )
        self._max_pos_spin.valueChanged.connect(
            lambda v: self._settings.__setitem__("max_positions", v)
        )
        self._bet_spin.valueChanged.connect(
            lambda v: self._settings.__setitem__("bet_size", v)
        )
        self._lag_arb_chk.toggled.connect(
            lambda v: self._settings.__setitem__("lag_arb_enabled", v)
        )
        self._sum_arb_chk.toggled.connect(
            lambda v: self._settings.__setitem__("sum_arb_enabled", v)
        )
        for coin, chk in self._coin_checks.items():
            chk.toggled.connect(lambda v, c=coin: self._toggle_coin(c, v))

        return w

    def _toggle_coin(self, coin: str, enabled: bool) -> None:
        coins = self._settings.get("enabled_coins", set(COINS))
        if enabled:
            coins.add(coin)
        else:
            coins.discard(coin)
        self._settings["enabled_coins"] = coins

    # -----------------------------------------------------------------------
    # Signal connections
    # -----------------------------------------------------------------------

    def _connect_signals(self) -> None:
        self._signals.price_updated.connect(self._on_price_updated)
        self._signals.signal_updated.connect(self._on_scanner_updated)
        self._signals.trade_completed.connect(self._on_trade_completed)
        self._signals.balance_updated.connect(self._on_balance_updated)
        self._signals.demo_balance_updated.connect(self.set_demo_balance)
        self._signals.positions_refresh.connect(self._on_positions_refresh)
        self._signals.log_message.connect(self._on_log_message)
        self._signals.started.connect(self._on_bot_started)
        self._signals.stopped.connect(self._on_bot_stopped)

        self._start_btn.clicked.connect(self._on_start_clicked)
        self._stop_btn.clicked.connect(self._on_stop_clicked)

    # -----------------------------------------------------------------------
    # Timers
    # -----------------------------------------------------------------------

    def _start_timers(self) -> None:
        # Price bar update — 1 second
        t1 = QTimer(self)
        t1.timeout.connect(self._refresh_price_bar)
        t1.start(1000)

        # P&L chart — 30 seconds
        t2 = QTimer(self)
        t2.timeout.connect(self._refresh_pnl_chart)
        t2.start(30_000)

        # Trade history — 10 seconds
        t3 = QTimer(self)
        t3.timeout.connect(self._refresh_trade_history)
        t3.start(10_000)

        # Stats — 5 seconds
        t4 = QTimer(self)
        t4.timeout.connect(self._refresh_stats)
        t4.start(5_000)

        # Position countdown — 1 second
        t5 = QTimer(self)
        t5.timeout.connect(self._refresh_positions)
        t5.start(1_000)

    # -----------------------------------------------------------------------
    # Slots — called on main thread only
    # -----------------------------------------------------------------------

    @Slot(str, float)
    def _on_price_updated(self, coin: str, price: float) -> None:
        self._current_prices[coin] = price
        ts = time.time()
        self._price_60s[coin].append((ts, price))
        # Trim to last 90 seconds
        cutoff = ts - 90
        self._price_60s[coin] = [(t, p) for t, p in self._price_60s[coin] if t >= cutoff]

    @Slot(dict)
    def _on_scanner_updated(self, rows: dict) -> None:
        for i, coin in enumerate(COINS):
            row = rows.get(coin, {})
            if not row:
                continue

            kalshi_yes = row.get("kalshi_yes_pct")
            true_yes = row.get("true_yes_pct")
            lag = row.get("lag")
            net_edge = row.get("net_edge")
            time_rem = row.get("time_remaining")
            signal = row.get("signal", "WAITING")

            def _fmt_pct(v):
                return f"{v:.1f}%" if v is not None else "—"

            def _fmt_val(v, fmt=".3f"):
                return f"{v:{fmt}}" if v is not None else "—"

            def _fmt_time(secs):
                if secs is None:
                    return "—"
                m, s = divmod(int(max(0, secs)), 60)
                return f"{m}m {s:02d}s"

            items = [
                coin,
                _fmt_pct(kalshi_yes),
                _fmt_pct(true_yes),
                _fmt_pct(lag),
                _fmt_val(net_edge),
                _fmt_time(time_rem),
                signal,
            ]
            for j, val in enumerate(items):
                item = QTableWidgetItem(val)
                item.setTextAlignment(Qt.AlignCenter)
                # Colour signal column
                if j == 6:
                    if signal == "SIGNAL":
                        item.setForeground(QColor("#22ff88"))
                    elif signal == "OPEN_POSITION":
                        item.setForeground(QColor("#ffaa22"))
                    else:
                        item.setForeground(QColor("#888888"))
                # Colour lag column
                if j == 3 and lag is not None:
                    if lag > 15:
                        item.setForeground(QColor("#22ff88"))
                    elif lag < -15:
                        item.setForeground(QColor("#ff4444"))
                self._scanner_table.setItem(i, j, item)

    @Slot(dict)
    def _on_trade_completed(self, trade: dict) -> None:
        self._refresh_trade_history()
        self._refresh_stats()

    @Slot(float)
    def _on_balance_updated(self, balance: float) -> None:
        self._paper_balance_lbl.setText(f"Paper Balance: ${balance:.2f}")

    @Slot(str)
    def _on_log_message(self, msg: str) -> None:
        self._log_view.appendPlainText(msg)

    @Slot()
    def _on_bot_started(self) -> None:
        self._bot_running = True
        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)

    @Slot()
    def _on_bot_stopped(self) -> None:
        self._bot_running = False
        self._start_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)

    def _on_start_clicked(self) -> None:
        if self._bot_control and "start" in self._bot_control:
            self._bot_control["start"]()

    def _on_stop_clicked(self) -> None:
        if self._bot_control and "stop" in self._bot_control:
            self._bot_control["stop"]()

    # -----------------------------------------------------------------------
    # Periodic refresh methods (called from QTimers on main thread)
    # -----------------------------------------------------------------------

    def _refresh_price_bar(self) -> None:
        now = time.time()
        for coin in COINS:
            current = self._current_prices.get(coin)
            if current is None:
                self._price_labels[coin].setText(f"{coin}  $—")
                self._price_labels[coin].setStyleSheet("color: white;")
                continue

            # Compare to ~60 seconds ago
            hist = self._price_60s[coin]
            past_price = None
            target = now - 60
            if hist:
                best = min(hist, key=lambda x: abs(x[0] - target))
                if abs(best[0] - target) < 30:
                    past_price = best[1]

            if coin in ("BTC", "ETH"):
                fmt = f"${current:,.2f}"
            elif coin == "SOL":
                fmt = f"${current:,.2f}"
            else:
                fmt = f"${current:.4f}"

            self._price_labels[coin].setText(f"{coin}  {fmt}")

            if past_price is None or abs(current - past_price) < 0.0001:
                color = "white"
            elif current > past_price:
                color = "#22ff88"
            else:
                color = "#ff4444"
            self._price_labels[coin].setStyleSheet(f"color: {color}; font-size: 14px; font-weight: bold;")

    def _refresh_pnl_chart(self) -> None:
        try:
            import storage
            history = storage.fetch_pnl_history(200)
            balances = [h["balance"] for h in history]
            times = [h["timestamp"] for h in history]
            self._pnl_chart.update_data(times, balances)
        except Exception as e:
            logger.debug("P&L chart refresh error: %s", e)

    def _refresh_trade_history(self) -> None:
        try:
            import storage
            trades = storage.fetch_recent_trades(30)
            self._history_table.setRowCount(len(trades))
            for r, trade in enumerate(trades):
                ts = trade.get("timestamp", "")[:19].replace("T", " ")
                pnl = trade.get("pnl", 0) or 0
                bal = trade.get("balance_after", 0) or 0
                outcome = trade.get("outcome", "")
                vals = [
                    ts,
                    trade.get("coin", ""),
                    trade.get("strategy", ""),
                    trade.get("direction", ""),
                    f"${trade.get('entry_price', 0):.2f}",
                    outcome,
                    f"${pnl:+.4f}",
                    f"${bal:.2f}",
                ]
                for c, val in enumerate(vals):
                    item = QTableWidgetItem(val)
                    item.setTextAlignment(Qt.AlignCenter)
                    if c == 6:  # P&L column
                        item.setForeground(QColor("#22ff88") if pnl >= 0 else QColor("#ff4444"))
                    if c == 5:  # Outcome
                        item.setForeground(
                            QColor("#22ff88") if outcome == "WIN"
                            else QColor("#ff4444") if outcome == "LOSS"
                            else QColor("#aaaacc")
                        )
                    self._history_table.setItem(r, c, item)
        except Exception as e:
            logger.debug("Trade history refresh error: %s", e)

    def _refresh_stats(self) -> None:
        try:
            import storage
            stats = storage.fetch_trade_stats()
            self._total_trades_lbl.setText(f"Total Trades: {stats['total']}")
            self._win_rate_lbl.setText(f"Win Rate: {stats['win_rate']:.1f}%")
            pnl = stats['net_pnl']
            self._net_pnl_lbl.setText(f"Net P&L: ${pnl:+.2f}")
            self._net_pnl_lbl.setStyleSheet(
                f"color: {'#22ff88' if pnl >= 0 else '#ff4444'}; font-size: 12px;"
            )
        except Exception as e:
            logger.debug("Stats refresh error: %s", e)

    def set_paper_engine(self, engine) -> None:
        """Store reference to PaperEngine so positions panel can access it."""
        self._paper_engine = engine

    @Slot()
    def _on_positions_refresh(self) -> None:
        """Called via signal from bot loop — always on main thread."""
        engine = getattr(self, "_paper_engine", None)
        if engine is not None:
            self.update_positions(engine.open_positions, engine)

    def _refresh_positions(self) -> None:
        """Called every second by QTimer — refreshes countdown timers."""
        self._on_positions_refresh()

    def update_positions(self, positions: dict, paper_engine=None) -> None:
        """
        Refresh the open positions right panel. Called on main thread only.
        positions: {ticker: position_dict}
        """
        # Clear right panel
        for i in reversed(range(self._right_positions_layout.count())):
            item = self._right_positions_layout.itemAt(i)
            if item and item.widget():
                item.widget().deleteLater()

        from datetime import datetime, timezone

        def _time_left(close_time_str):
            try:
                s = close_time_str.rstrip("Z")
                if "+" in s:
                    s = s.split("+")[0]
                dt = datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
                secs = max(0, (dt - datetime.now(timezone.utc)).total_seconds())
                m, s2 = divmod(int(secs), 60)
                return f"{m}m {s2:02d}s"
            except Exception:
                return "—"

        if not positions:
            self._right_positions_layout.addWidget(QLabel("No open positions"))
        else:
            for ticker, pos in positions.items():
                coin = pos.get("coin", "?")
                direction = pos.get("direction", "?")
                entry_price = pos.get("entry_yes_price", 0) if direction != "NO" else pos.get("entry_no_price", 0)
                tl = _time_left(pos.get("close_time", ""))
                est_pnl = paper_engine.estimated_pnl(ticker) if paper_engine else 0.0
                lbl = QLabel(
                    f"{coin} {direction} @ {entry_price:.2f}  |  {tl}  |  Est P&L: ${est_pnl:.4f}"
                )
                lbl.setObjectName("stat_label")
                self._right_positions_layout.addWidget(lbl)

        self._right_positions_layout.addStretch()

    def set_demo_balance(self, bal: float) -> None:
        """Update the Kalshi demo account balance label."""
        self._demo_balance_lbl.setText(f"Demo Account: ${bal:.2f}")


# ---------------------------------------------------------------------------
# Qt log handler — routes Python logging to GUI log tab
# ---------------------------------------------------------------------------

class QtLogHandler(logging.Handler):
    def __init__(self, signals: BotSignals):
        super().__init__()
        self._signals = signals

    def emit(self, record: logging.LogRecord) -> None:
        msg = self.format(record)
        try:
            self._signals.log_message.emit(msg)
        except RuntimeError:
            pass  # Widget may have been destroyed
