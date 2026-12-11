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

# --- Aligned EMA Crossover & Ride Parameters (1-minute bars) ---
FAST_EMA_PERIOD = 10
MEDIUM_EMA_PERIOD = 30
SLOW_EMA_PERIOD = 90
ATR_PERIOD = 14
STOP_ATR_MULT = 1.5
MIN_STOP_DISTANCE = 5.0

COOLDOWN_MINUTES = 10
MAX_TRADES_PER_DAY = 12
MAX_CONSECUTIVE_LOSSES_DAY = 3

DEFAULT_EPIC_PARAMS: dict[str, float] = {
    "FAST_EMA_PERIOD": FAST_EMA_PERIOD,
    "MEDIUM_EMA_PERIOD": MEDIUM_EMA_PERIOD,
    "SLOW_EMA_PERIOD": SLOW_EMA_PERIOD,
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


class AlignedEmaCrossoverOpenStrategy(OpenStrategy):
    """Enters on EMA 10/30 crossovers or full 3-EMA alignment filtered by EMA 90."""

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
        fast_p = int(params["FAST_EMA_PERIOD"])
        med_p = int(params["MEDIUM_EMA_PERIOD"])
        slow_p = int(params["SLOW_EMA_PERIOD"])
        atr_p = int(params["ATR_PERIOD"])

        min_bars = max(fast_p, med_p, slow_p, atr_p + 1) + 1
        if len(candles) < min_bars:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Insufficient candles ({len(candles)} < {min_bars}).",
            )

        fast_vals = _ema_tail(candles, fast_p, 2)
        med_vals = _ema_tail(candles, med_p, 2)
        slow_vals = _ema_tail(candles, slow_p, 2)
        close_px = _finite(candles["close"].iloc[-1]) if "close" in candles.columns else None
        atr_val = _latest_atr(candles, atr_p)

        if (
            fast_vals is None
            or med_vals is None
            or slow_vals is None
            or close_px is None
        ):
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Missing or non-finite EMA/close values.",
            )

        fast_prev, fast_now = fast_vals
        med_prev, med_now = med_vals
        slow_prev, slow_now = slow_vals

        stop_dist = (
            max(atr_val * params["STOP_ATR_MULT"], params["MIN_STOP_DISTANCE"])
            if atr_val is not None and atr_val > 0
            else params["MIN_STOP_DISTANCE"]
        )

        # Bullish entry: EMA 10/30 cross up OR all 3 EMAs aligned bullishly
        crossed_up = fast_prev <= med_prev and fast_now > med_now
        aligned_up = fast_now > med_now and med_now > slow_now
        bullish_trend = (
            fast_now > slow_now
            and med_now > slow_now
            and close_px > slow_now
            and slow_now >= slow_prev
        )
        if (crossed_up or aligned_up) and bullish_trend:
            entry_trigger = "cross+aligned" if (crossed_up and aligned_up) else ("cross" if crossed_up else "3-EMA aligned")
            _ACTIVE_STOP_BY_EPIC[epic] = stop_dist
            _TRADES_TODAY_BY_EPIC[day_key] = _TRADES_TODAY_BY_EPIC.get(day_key, 0) + 1
            return OpenDecision(
                direction=TradeDirection.BUY,
                stop_distance=round(stop_dist, 2),
                reasoning=(
                    f"{type(self).__name__}: "
                    f"Bullish entry ({entry_trigger}) LONG: EMA{fast_p} ({fast_now:.2f}), "
                    f"EMA{med_p} ({med_now:.2f}), EMA{slow_p} ({slow_now:.2f}), stop={stop_dist:.2f}."
                ),
            )

        # Bearish entry: EMA 10/30 cross down OR all 3 EMAs aligned bearishly
        crossed_down = fast_prev >= med_prev and fast_now < med_now
        aligned_down = fast_now < med_now and med_now < slow_now
        bearish_trend = (
            fast_now < slow_now
            and med_now < slow_now
            and close_px < slow_now
            and slow_now <= slow_prev
        )
        if (crossed_down or aligned_down) and bearish_trend:
            entry_trigger = "cross+aligned" if (crossed_down and aligned_down) else ("cross" if crossed_down else "3-EMA aligned")
            _ACTIVE_STOP_BY_EPIC[epic] = stop_dist
            _TRADES_TODAY_BY_EPIC[day_key] = _TRADES_TODAY_BY_EPIC.get(day_key, 0) + 1
            return OpenDecision(
                direction=TradeDirection.SELL,
                stop_distance=round(stop_dist, 2),
                reasoning=(
                    f"{type(self).__name__}: "
                    f"Bearish entry ({entry_trigger}) SHORT: EMA{fast_p} ({fast_now:.2f}), "
                    f"EMA{med_p} ({med_now:.2f}), EMA{slow_p} ({slow_now:.2f}), stop={stop_dist:.2f}."
                ),
            )

        return OpenDecision(
            direction=TradeDirection.NONE,
            reasoning=(
                f"{type(self).__name__}: "
                f"No trigger or alignment: close={close_px:.2f}, EMA{fast_p}={fast_now:.2f}, "
                f"EMA{med_p}={med_now:.2f}, EMA{slow_p}={slow_now:.2f}."
            ),
        )


class AlignedEmaCrossoverCloseStrategy(CloseStrategy):
    """Exits aligned EMA crossover trades on reverse EMA 10/30 cross or stop-loss."""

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
        fast_p = int(params["FAST_EMA_PERIOD"])
        med_p = int(params["MEDIUM_EMA_PERIOD"])

        fast_vals = _ema_tail(candles, fast_p, 2)
        med_vals = _ema_tail(candles, med_p, 2)
        close_px = _finite(candles["close"].iloc[-1]) if "close" in candles.columns else None
        low_px = _finite(candles["low"].iloc[-1]) if "low" in candles.columns else close_px
        high_px = _finite(candles["high"].iloc[-1]) if "high" in candles.columns else close_px

        if fast_vals is None or med_vals is None or close_px is None:
            return CloseDecision(should_close=False, reasoning=f"{type(self).__name__}: Missing or non-finite EMA/close values.")

        fast_prev, fast_now = fast_vals
        med_prev, med_now = med_vals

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
            if fast_prev >= med_prev and fast_now < med_now:
                return _finalize_close(
                    open_trade,
                    now,
                    f"{type(self).__name__}: Reverse cross exit LONG: EMA{fast_p} ({fast_now:.2f}) crossed below EMA{med_p} ({med_now:.2f}).",
                    close_px,
                )
            return _hold_decision(
                open_trade,
                f"{type(self).__name__}: Holding LONG: close={close_px:.2f}, EMA{fast_p}={fast_now:.2f}, EMA{med_p}={med_now:.2f}, stop={stop_dist:.2f}.",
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
            if fast_prev <= med_prev and fast_now > med_now:
                return _finalize_close(
                    open_trade,
                    now,
                    f"{type(self).__name__}: Reverse cross exit SHORT: EMA{fast_p} ({fast_now:.2f}) crossed above EMA{med_p} ({med_now:.2f}).",
                    close_px,
                )
            return _hold_decision(
                open_trade,
                f"{type(self).__name__}: Holding SHORT: close={close_px:.2f}, EMA{fast_p}={fast_now:.2f}, EMA{med_p}={med_now:.2f}, stop={stop_dist:.2f}.",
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


def _ema_tail(candles: pd.DataFrame, period: int, count: int) -> list[float] | None:
    if len(candles) < period + count - 1:
        return None
    try:
        raw = trading_indicators.window_exponential_average(candles, period, count)
        vals = [_finite(x) for x in raw]
        if len(vals) < count or any(v is None for v in vals[-count:]):
            return None
        return vals[-count:]  # type: ignore[return-value]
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