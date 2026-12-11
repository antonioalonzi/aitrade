import math
from datetime import datetime, timedelta

import pandas as pd

from ai_trader.trade.trade import Trade
from ai_trader.trading_strategy.strategy import (
    CloseStrategy,
    OpenStrategy,
    OpenDecision,
    TradeDirection,
    CloseDecision,
    market_data_datetime,
)
from ai_trader.trading_utils import trading_indicators, trading_utils

# --- Donchian Channel & Trend Filter Parameters (1-minute bars) ---
ENTRY_CHANNEL_PERIOD = 20       # Lookback bars for Donchian upper/lower breakout channel
EXIT_CHANNEL_PERIOD = 10        # Lookback bars for opposite Donchian channel exit
TREND_EMA_PERIOD = 90           # Slow EMA trend direction filter
ATR_PERIOD = 14
STOP_ATR_MULT = 1.5             # Stop-loss distance in ATR units
MIN_STOP_DISTANCE = 5.0         # Minimum stop distance in index points

COOLDOWN_MINUTES = 10
MAX_TRADES_PER_DAY = 12
MAX_CONSECUTIVE_LOSSES_DAY = 3

DEFAULT_EPIC_PARAMS: dict[str, float] = {
    "ENTRY_CHANNEL_PERIOD": ENTRY_CHANNEL_PERIOD,
    "EXIT_CHANNEL_PERIOD": EXIT_CHANNEL_PERIOD,
    "TREND_EMA_PERIOD": TREND_EMA_PERIOD,
    "ATR_PERIOD": ATR_PERIOD,
    "STOP_ATR_MULT": STOP_ATR_MULT,
    "MIN_STOP_DISTANCE": MIN_STOP_DISTANCE,
    "COOLDOWN_MINUTES": COOLDOWN_MINUTES,
    "MAX_TRADES_PER_DAY": MAX_TRADES_PER_DAY,
    "MAX_CONSECUTIVE_LOSSES_DAY": MAX_CONSECUTIVE_LOSSES_DAY,
}

EPIC_PARAM_OVERRIDES: dict[str, dict[str, float]] = {
    "IX.D.SPTRD.DAILY.IP": {
        "MIN_STOP_DISTANCE": 5.0,
        "STOP_ATR_MULT": 1.5,
    },
    "IX.D.FTSE.DAILY.IP": {
        "MIN_STOP_DISTANCE": 4.0,
        "STOP_ATR_MULT": 1.4,
    },
}

# --- Runtime state keyed by epic ---
_ACTIVE_STOP_BY_EPIC: dict[str, float] = {}
_LAST_CLOSE_BY_EPIC: dict[str, datetime] = {}
_TRADES_TODAY_BY_EPIC: dict[tuple[str, str], int] = {}
_CONSECUTIVE_LOSSES_TODAY_BY_EPIC: dict[tuple[str, str], int] = {}


def _params_for_epic(epic: str) -> dict[str, float]:
    resolved = dict(DEFAULT_EPIC_PARAMS)
    if epic in EPIC_PARAM_OVERRIDES:
        resolved.update(EPIC_PARAM_OVERRIDES[epic])
    return resolved


class DonchianBreakoutOpenStrategy(OpenStrategy):
    """Pure Donchian channel breakout strategy filtered by slow EMA trend direction."""

    def evaluate(self, market_data: pd.DataFrame, epic: str) -> OpenDecision:
        if market_data.empty:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Empty market data.",
            )

        now = market_data_datetime(market_data)
        params = _params_for_epic(epic)
        day_key = (epic, now.strftime("%Y-%m-%d"))

        max_trades = int(params["MAX_TRADES_PER_DAY"])
        if _TRADES_TODAY_BY_EPIC.get(day_key, 0) >= max_trades:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Daily trade cap ({max_trades}) reached for {epic}.",
            )

        max_losses = int(params["MAX_CONSECUTIVE_LOSSES_DAY"])
        if _CONSECUTIVE_LOSSES_TODAY_BY_EPIC.get(day_key, 0) >= max_losses:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Daily consecutive-loss cap ({max_losses}) reached for {epic}.",
            )

        cooldown = timedelta(minutes=params["COOLDOWN_MINUTES"])
        last_close = _LAST_CLOSE_BY_EPIC.get(epic)
        if last_close is not None and (now - last_close) < cooldown:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Cooldown active until {last_close + cooldown}.",
            )

        candles = trading_utils.avg_bid_offer(market_data)
        entry_period = int(params["ENTRY_CHANNEL_PERIOD"])
        ema_period = int(params["TREND_EMA_PERIOD"])
        atr_len = int(params["ATR_PERIOD"])
        min_bars = max(entry_period + 2, ema_period, atr_len + 1)
        if len(candles) < min_bars:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Insufficient candles ({len(candles)} < {min_bars}).",
            )

        if "high" not in candles.columns or "low" not in candles.columns or "close" not in candles.columns:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Missing required OHLC columns.",
            )

        prev_close = _finite(candles["close"].iloc[-2])
        close_px = _finite(candles["close"].iloc[-1])
        ema_val = _latest_ema(candles, ema_period)
        atr_val = _latest_atr(candles, atr_len)

        prior_highs = [_finite(v) for v in candles["high"].iloc[-entry_period - 1 : -1]]
        prior_lows = [_finite(v) for v in candles["low"].iloc[-entry_period - 1 : -1]]

        if (
            None in (prev_close, close_px, ema_val)
            or any(v is None for v in prior_highs)
            or any(v is None for v in prior_lows)
        ):
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Missing or non-finite price/EMA values.",
            )

        upper_channel = max(prior_highs)  # type: ignore[arg-type]
        lower_channel = min(prior_lows)    # type: ignore[arg-type]

        stop_dist = (
            max(atr_val * params["STOP_ATR_MULT"], params["MIN_STOP_DISTANCE"])
            if atr_val is not None and atr_val > 0
            else params["MIN_STOP_DISTANCE"]
        )

        # Bullish Donchian breakout above prior N-bar high, aligned with slow EMA
        if close_px > upper_channel and prev_close <= upper_channel and close_px > ema_val:
            _ACTIVE_STOP_BY_EPIC[epic] = stop_dist
            _TRADES_TODAY_BY_EPIC[day_key] = _TRADES_TODAY_BY_EPIC.get(day_key, 0) + 1
            return OpenDecision(
                direction=TradeDirection.BUY,
                stop_distance=round(stop_dist, 2),
                reasoning=(
                    f"{type(self).__name__}: "
                    f"Donchian breakout LONG: close={close_px:.2f} > {entry_period}-high={upper_channel:.2f} "
                    f"and > EMA{ema_period}={ema_val:.2f} (stop={stop_dist:.2f})."
                ),
            )

        # Bearish Donchian breakout below prior N-bar low, aligned with slow EMA
        if close_px < lower_channel and prev_close >= lower_channel and close_px < ema_val:
            _ACTIVE_STOP_BY_EPIC[epic] = stop_dist
            _TRADES_TODAY_BY_EPIC[day_key] = _TRADES_TODAY_BY_EPIC.get(day_key, 0) + 1
            return OpenDecision(
                direction=TradeDirection.SELL,
                stop_distance=round(stop_dist, 2),
                reasoning=(
                    f"{type(self).__name__}: "
                    f"Donchian breakout SHORT: close={close_px:.2f} < {entry_period}-low={lower_channel:.2f} "
                    f"and < EMA{ema_period}={ema_val:.2f} (stop={stop_dist:.2f})."
                ),
            )

        return OpenDecision(
            direction=TradeDirection.NONE,
            reasoning=(
                f"{type(self).__name__}: "
                f"No breakout: close={close_px:.2f}, channel=[{lower_channel:.2f}, {upper_channel:.2f}], "
                f"EMA{ema_period}={ema_val:.2f}."
            ),
        )


class DonchianBreakoutCloseStrategy(CloseStrategy):
    """Exits Donchian breakout trades on opposite M-bar channel break or stop-loss."""

    def evaluate(
        self,
        market_data: pd.DataFrame,
        open_position: dict,
        open_trade: Trade,
    ) -> CloseDecision:
        if market_data.empty:
            return CloseDecision(should_close=False, reasoning=f"{type(self).__name__}: Empty market data.")

        now = market_data_datetime(market_data)
        params = _params_for_epic(open_trade.epic)
        candles = trading_utils.avg_bid_offer(market_data)
        exit_period = int(params["EXIT_CHANNEL_PERIOD"])
        if len(candles) < exit_period + 1:
            return CloseDecision(should_close=False, reasoning=f"{type(self).__name__}: Insufficient candles for exit channel.")

        close_px = _finite(candles["close"].iloc[-1])
        low_px = _finite(candles["low"].iloc[-1]) if "low" in candles.columns else close_px
        high_px = _finite(candles["high"].iloc[-1]) if "high" in candles.columns else close_px
        if close_px is None:
            return CloseDecision(should_close=False, reasoning=f"{type(self).__name__}: Missing close price.")

        entry_px = _finite(
            getattr(open_trade, "open_price", None)
            or getattr(open_trade, "open_level", None)
            or getattr(open_trade, "entry_price", None)
            or open_position.get("level")
            or open_position.get("openLevel")
        )
        atr_val = _latest_atr(candles, int(params["ATR_PERIOD"]))
        stop_dist = _ACTIVE_STOP_BY_EPIC.get(open_trade.epic)
        if stop_dist is None or stop_dist <= 0:
            stop_dist = (
                max(atr_val * params["STOP_ATR_MULT"], params["MIN_STOP_DISTANCE"])
                if atr_val is not None and atr_val > 0
                else params["MIN_STOP_DISTANCE"]
            )

        prior_lows = [_finite(v) for v in candles["low"].iloc[-exit_period - 1 : -1]] if "low" in candles.columns else []
        prior_highs = [_finite(v) for v in candles["high"].iloc[-exit_period - 1 : -1]] if "high" in candles.columns else []
        exit_low = min(prior_lows) if prior_lows and all(v is not None for v in prior_lows) else None   # type: ignore[arg-type]
        exit_high = max(prior_highs) if prior_highs and all(v is not None for v in prior_highs) else None # type: ignore[arg-type]

        is_long = open_trade.direction in (TradeDirection.BUY, "BUY")
        is_short = open_trade.direction in (TradeDirection.SELL, "SELL")

        if is_long:
            worst = low_px if low_px is not None else close_px
            if entry_px is not None and (entry_px - worst) >= stop_dist:
                return _finalize_close(
                    open_trade,
                    now,
                    f"{type(self).__name__}: Stop-loss LONG: adverse={(entry_px - worst):.2f} >= {stop_dist:.2f}.",
                    close_px,
                )
            if exit_low is not None and close_px < exit_low:
                return _finalize_close(
                    open_trade,
                    now,
                    f"{type(self).__name__}: Channel exit LONG: close={close_px:.2f} < {exit_period}-low={exit_low:.2f}.",
                    close_px,
                )
            return _hold_decision(
                open_trade,
                f"{type(self).__name__}: Holding LONG: close={close_px:.2f}, exit_{exit_period}L={exit_low}, stop={stop_dist:.2f}.",
                close_px,
            )

        if is_short:
            worst = high_px if high_px is not None else close_px
            if entry_px is not None and (worst - entry_px) >= stop_dist:
                return _finalize_close(
                    open_trade,
                    now,
                    f"{type(self).__name__}: Stop-loss SHORT: adverse={(worst - entry_px):.2f} >= {stop_dist:.2f}.",
                    close_px,
                )
            if exit_high is not None and close_px > exit_high:
                return _finalize_close(
                    open_trade,
                    now,
                    f"{type(self).__name__}: Channel exit SHORT: close={close_px:.2f} > {exit_period}-high={exit_high:.2f}.",
                    close_px,
                )
            return _hold_decision(
                open_trade,
                f"{type(self).__name__}: Holding SHORT: close={close_px:.2f}, exit_{exit_period}H={exit_high}, stop={stop_dist:.2f}.",
                close_px,
            )

        return CloseDecision(
            should_close=False,
            reasoning=f"{type(self).__name__}: Unsupported trade direction: {open_trade.direction!r}.",
        )


def _finalize_close(
    open_trade: Trade,
    now: datetime,
    reason: str,
    current_price: float,
) -> CloseDecision:
    profit = open_trade.calculate_profit_and_loss(current_price)
    day_key = (open_trade.epic, now.strftime("%Y-%m-%d"))
    if profit < 0:
        _CONSECUTIVE_LOSSES_TODAY_BY_EPIC[day_key] = _CONSECUTIVE_LOSSES_TODAY_BY_EPIC.get(day_key, 0) + 1
    else:
        _CONSECUTIVE_LOSSES_TODAY_BY_EPIC[day_key] = 0

    _ACTIVE_STOP_BY_EPIC.pop(open_trade.epic, None)
    _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
    return CloseDecision(
        should_close=True,
        reasoning=f"{reason} Profit: {profit:.2f}, Current price: {current_price:.2f}.",
    )


def _hold_decision(open_trade: Trade, reason: str, current_price: float) -> CloseDecision:
    profit = open_trade.calculate_profit_and_loss(current_price)
    return CloseDecision(
        should_close=False,
        reasoning=f"{reason} Profit: {profit:.2f}, Current price: {current_price:.2f}.",
    )


def _latest_ema(candles: pd.DataFrame, period: int) -> float | None:
    if len(candles) < period:
        return None
    try:
        vals = trading_indicators.window_exponential_average(candles, period, 1)
        return _finite(vals[-1]) if len(vals) > 0 else None
    except Exception:
        return None


def _latest_atr(candles: pd.DataFrame, period: int) -> float | None:
    atr_fn = getattr(trading_indicators, "average_true_range", None) or getattr(
        trading_indicators, "atr", None
    )
    if not callable(atr_fn) or len(candles) < period + 1:
        return None
    try:
        vals = atr_fn(candles, period, 1)
        val = _finite(vals[-1]) if len(vals) > 0 else None
        return val if val is not None and val > 0 else None
    except Exception:
        return None


def _finite(value) -> float | None:
    try:
        res = float(value)
    except (TypeError, ValueError):
        return None
    return res if math.isfinite(res) else None