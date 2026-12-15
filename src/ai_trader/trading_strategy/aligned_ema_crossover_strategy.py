import math
from datetime import datetime, timedelta

import numpy as np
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
ADX_PERIOD = 14

STOP_ATR_MULT = 1.5
MIN_STOP_DISTANCE = 5.0
STOP_ON_CLOSE = True
STOP_CONFIRM_BARS = 1
USE_REVERSE_CROSS_EXIT = False

MIN_ADX = 20.0
MIN_ATR = 1.8
SLOW_SLOPE_BARS = 6
MIN_SLOW_SLOPE = 0.25
MIN_EMA_SPREAD = 0.75

MIN_HOLD_MINUTES = 3
EXIT_CONFIRM_BARS = 2
COOLDOWN_MINUTES = 10
MAX_CONSECUTIVE_LOSSES_DAY = 4

DEFAULT_EPIC_PARAMS: dict[str, float | bool] = {
    "FAST_EMA_PERIOD": FAST_EMA_PERIOD,
    "MEDIUM_EMA_PERIOD": MEDIUM_EMA_PERIOD,
    "SLOW_EMA_PERIOD": SLOW_EMA_PERIOD,
    "ATR_PERIOD": ATR_PERIOD,
    "ADX_PERIOD": ADX_PERIOD,
    "STOP_ATR_MULT": STOP_ATR_MULT,
    "MIN_STOP_DISTANCE": MIN_STOP_DISTANCE,
    "STOP_ON_CLOSE": STOP_ON_CLOSE,
    "STOP_CONFIRM_BARS": STOP_CONFIRM_BARS,
    "USE_REVERSE_CROSS_EXIT": USE_REVERSE_CROSS_EXIT,
    "MIN_ADX": MIN_ADX,
    "MIN_ATR": MIN_ATR,
    "SLOW_SLOPE_BARS": SLOW_SLOPE_BARS,
    "MIN_SLOW_SLOPE": MIN_SLOW_SLOPE,
    "MIN_EMA_SPREAD": MIN_EMA_SPREAD,
    "MIN_HOLD_MINUTES": MIN_HOLD_MINUTES,
    "EXIT_CONFIRM_BARS": EXIT_CONFIRM_BARS,
    "COOLDOWN_MINUTES": COOLDOWN_MINUTES,
    "MAX_CONSECUTIVE_LOSSES_DAY": MAX_CONSECUTIVE_LOSSES_DAY,
}

EPIC_PARAM_OVERRIDES: dict[str, dict[str, float | bool]] = {
    "IX.D.SPTRD.DAILY.IP": {
        "MIN_STOP_DISTANCE": 5.0,
        "STOP_ATR_MULT": 1.5,
        "MIN_ATR": 1.8,
        "MIN_EMA_SPREAD": 0.75,
    },
    "IX.D.FTSE.DAILY.IP": {
        "MIN_STOP_DISTANCE": 4.0,
        "STOP_ATR_MULT": 1.4,
        "MIN_ATR": 1.2,
        "MIN_EMA_SPREAD": 0.5,
    },
}

# --- Runtime state keyed by epic / (epic, YYYY-MM-DD) ---
_ACTIVE_STOP_BY_EPIC: dict[str, float] = {}
_OPEN_TIME_BY_EPIC: dict[str, datetime] = {}
_STOP_STREAK_BY_EPIC: dict[str, int] = {}
_REVERSE_CROSS_STREAK_BY_EPIC: dict[str, int] = {}
_LAST_CLOSE_BY_EPIC: dict[str, datetime] = {}
_CONSECUTIVE_LOSSES_TODAY_BY_EPIC: dict[tuple[str, str], int] = {}


def _params_for_epic(epic: str) -> dict[str, float | bool]:
    resolved = dict(DEFAULT_EPIC_PARAMS)
    if epic in EPIC_PARAM_OVERRIDES:
        resolved.update(EPIC_PARAM_OVERRIDES[epic])
    return resolved


def _extract_open_time(open_trade: Trade, open_position: dict, fallback_now: datetime) -> datetime:
    cached = _OPEN_TIME_BY_EPIC.get(open_trade.epic)
    if cached is not None:
        return cached

    for attr in ("open_time", "opened_at", "created_at", "timestamp", "datetime"):
        val = getattr(open_trade, attr, None)
        if isinstance(val, datetime):
            return val
        if isinstance(val, str):
            try:
                return datetime.fromisoformat(val)
            except ValueError:
                pass

    if isinstance(open_position, dict):
        for key in ("open_time", "opened_at", "createdDateUTC", "created_date"):
            val = open_position.get(key)
            if isinstance(val, datetime):
                return val
            if isinstance(val, str):
                try:
                    return datetime.fromisoformat(val)
                except ValueError:
                    pass

    return fallback_now


# Enters (BUY/SELL): outside cooldown and daily consecutive-loss limit, when:
#  - ATR >= MIN_ATR,
#  - ADX >= MIN_ADX,
#  - EMA spreads >= MIN_EMA_SPREAD,
#  - slow EMA slope meets threshold,
#  - price and fast/medium EMAs sit on the trend side of the slow EMA,
#  - fast/medium EMAs cross or align in that direction.
class AlignedEmaCrossoverOpenStrategy(OpenStrategy):
    """Enters on EMA 10/30 crossovers or 3-EMA alignment with ADX, ATR, and EMA separation filters."""

    def evaluate(self, market_data: pd.DataFrame, epic: str) -> OpenDecision:
        if market_data.empty:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Empty market data.",
            )

        now = market_data_datetime(market_data)
        params = _params_for_epic(epic)
        day_key = (epic, now.strftime("%Y-%m-%d"))

        max_losses = int(params["MAX_CONSECUTIVE_LOSSES_DAY"])
        if _CONSECUTIVE_LOSSES_TODAY_BY_EPIC.get(day_key, 0) >= max_losses:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=(
                    f"{type(self).__name__}: Daily consecutive-loss cap ({max_losses}) reached for {epic}."
                ),
            )

        # Cooldown is tracked and configured per epic (does not block other epics).
        cooldown = timedelta(minutes=float(params["COOLDOWN_MINUTES"]))
        last_close = _LAST_CLOSE_BY_EPIC.get(epic)
        if last_close is not None and (now - last_close) < cooldown:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Cooldown active for {epic} until {last_close + cooldown}.",
            )

        candles = trading_utils.avg_bid_offer(market_data)
        fast_p = int(params["FAST_EMA_PERIOD"])
        med_p = int(params["MEDIUM_EMA_PERIOD"])
        slow_p = int(params["SLOW_EMA_PERIOD"])
        atr_p = int(params["ATR_PERIOD"])
        adx_p = int(params["ADX_PERIOD"])
        slope_bars = max(1, int(params["SLOW_SLOPE_BARS"]))

        min_bars = max(fast_p, med_p, slow_p + slope_bars, atr_p + 1, adx_p * 2) + 2
        if len(candles) < min_bars:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Insufficient candles ({len(candles)} < {min_bars}).",
            )

        fast_vals = _ema_tail(candles, fast_p, 2)
        med_vals = _ema_tail(candles, med_p, 2)
        slow_vals = _ema_tail(candles, slow_p, slope_bars + 1)
        close_px = _finite(candles["close"].iloc[-1]) if "close" in candles.columns else None
        atr_val = _latest_atr(candles, atr_p)
        adx_val = _latest_adx(candles, adx_p)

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

        if atr_val is None or atr_val < float(params["MIN_ATR"]):
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=(
                    f"{type(self).__name__}: Low volatility: ATR={atr_val or 0.0:.2f} < {float(params['MIN_ATR']):.2f}."
                ),
            )

        if adx_val is None or adx_val < float(params["MIN_ADX"]):
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=(
                    f"{type(self).__name__}: Weak trend: ADX={adx_val or 0.0:.2f} < {float(params['MIN_ADX']):.2f}."
                ),
            )

        fast_prev, fast_now = fast_vals
        med_prev, med_now = med_vals
        slow_now = slow_vals[-1]
        slow_slope = slow_now - slow_vals[0]

        fast_med_spread = abs(fast_now - med_now)
        med_slow_spread = abs(med_now - slow_now)
        min_spread = float(params["MIN_EMA_SPREAD"])
        has_spread = fast_med_spread >= min_spread and med_slow_spread >= min_spread

        stop_dist = (
            max(atr_val * float(params["STOP_ATR_MULT"]), float(params["MIN_STOP_DISTANCE"]))
            if atr_val is not None and atr_val > 0
            else float(params["MIN_STOP_DISTANCE"])
        )

        # Bullish entry: EMA 10/30 cross up OR all 3 EMAs aligned bullishly
        crossed_up = fast_prev <= med_prev and fast_now > med_now
        aligned_up = fast_now > med_now and med_now > slow_now
        bullish_trend = (
            fast_now > slow_now
            and med_now > slow_now
            and close_px > slow_now
            and slow_slope >= float(params["MIN_SLOW_SLOPE"])
            and has_spread
        )
        if (crossed_up or aligned_up) and bullish_trend:
            entry_trigger = (
                "cross+aligned"
                if (crossed_up and aligned_up)
                else ("cross" if crossed_up else "3-EMA aligned")
            )
            _ACTIVE_STOP_BY_EPIC[epic] = stop_dist
            _OPEN_TIME_BY_EPIC[epic] = now
            _STOP_STREAK_BY_EPIC.pop(epic, None)
            _REVERSE_CROSS_STREAK_BY_EPIC.pop(epic, None)
            return OpenDecision(
                direction=TradeDirection.BUY,
                stop_distance=round(stop_dist, 2),
                reasoning=(
                    f"{type(self).__name__}: "
                    f"Bullish entry ({entry_trigger}) LONG: EMA{fast_p} ({fast_now:.2f}), "
                    f"EMA{med_p} ({med_now:.2f}), EMA{slow_p} ({slow_now:.2f}), "
                    f"slope={slow_slope:.2f}, ADX={adx_val:.2f}, ATR={atr_val:.2f}, stop={stop_dist:.2f}."
                ),
            )

        # Bearish entry: EMA 10/30 cross down OR all 3 EMAs aligned bearishly
        crossed_down = fast_prev >= med_prev and fast_now < med_now
        aligned_down = fast_now < med_now and med_now < slow_now
        bearish_trend = (
            fast_now < slow_now
            and med_now < slow_now
            and close_px < slow_now
            and slow_slope <= -float(params["MIN_SLOW_SLOPE"])
            and has_spread
        )
        if (crossed_down or aligned_down) and bearish_trend:
            entry_trigger = (
                "cross+aligned"
                if (crossed_down and aligned_down)
                else ("cross" if crossed_down else "3-EMA aligned")
            )
            _ACTIVE_STOP_BY_EPIC[epic] = stop_dist
            _OPEN_TIME_BY_EPIC[epic] = now
            _STOP_STREAK_BY_EPIC.pop(epic, None)
            _REVERSE_CROSS_STREAK_BY_EPIC.pop(epic, None)
            return OpenDecision(
                direction=TradeDirection.SELL,
                stop_distance=round(stop_dist, 2),
                reasoning=(
                    f"{type(self).__name__}: "
                    f"Bearish entry ({entry_trigger}) SHORT: EMA{fast_p} ({fast_now:.2f}), "
                    f"EMA{med_p} ({med_now:.2f}), EMA{slow_p} ({slow_now:.2f}), "
                    f"slope={slow_slope:.2f}, ADX={adx_val:.2f}, ATR={atr_val:.2f}, stop={stop_dist:.2f}."
                ),
            )

        return OpenDecision(
            direction=TradeDirection.NONE,
            reasoning=(
                f"{type(self).__name__}: "
                f"No setup: close={close_px:.2f}, EMA{fast_p}={fast_now:.2f}, "
                f"EMA{med_p}={med_now:.2f}, EMA{slow_p}={slow_now:.2f}, "
                f"slope={slow_slope:.2f}, spread=({fast_med_spread:.2f},{med_slow_spread:.2f}), "
                f"ADX={adx_val:.2f}, ATR={atr_val:.2f}."
            ),
        )


# Exits (should_close=True): when
#  - adverse move reaches stop_dist for STOP_CONFIRM_BARS (measured against close if STOP_ON_CLOSE is True, else low for longs / high for shorts),
# or
#  - USE_REVERSE_CROSS_EXIT is True
#  - MIN_HOLD_MINUTES has elapsed
#  - and fast/medium EMAs cross in the opposite direction for EXIT_CONFIRM_BARS.
class AlignedEmaCrossoverCloseStrategy(CloseStrategy):
    """Relaxed exit strategy: checks stops on close (with bar confirmation) and optionally on reverse cross."""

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
                max(atr_val * float(params["STOP_ATR_MULT"]), float(params["MIN_STOP_DISTANCE"]))
                if atr_val is not None and atr_val > 0
                else float(params["MIN_STOP_DISTANCE"])
            )

        open_time = _extract_open_time(open_trade, open_position, now)
        min_hold = timedelta(minutes=float(params["MIN_HOLD_MINUTES"]))
        hold_elapsed = (now - open_time) >= min_hold
        confirm_bars = max(1, int(params["EXIT_CONFIRM_BARS"]))
        stop_confirm_bars = max(1, int(params["STOP_CONFIRM_BARS"]))
        stop_on_close = bool(params["STOP_ON_CLOSE"])
        use_reverse_exit = bool(params["USE_REVERSE_CROSS_EXIT"])

        is_long = open_trade.direction in (TradeDirection.BUY, "BUY")
        is_short = open_trade.direction in (TradeDirection.SELL, "SELL")

        if is_long:
            ref_px = close_px if stop_on_close else (low_px if low_px is not None else close_px)
            adverse = (entry_px - ref_px) if entry_px is not None else 0.0
            stop_breached = entry_px is not None and adverse >= stop_dist
            stop_streak = (_STOP_STREAK_BY_EPIC.get(open_trade.epic, 0) + 1) if stop_breached else 0
            _STOP_STREAK_BY_EPIC[open_trade.epic] = stop_streak

            if stop_streak >= stop_confirm_bars:
                return _finalize_close(
                    open_trade,
                    now,
                    (
                        f"{type(self).__name__}: Stop-loss LONG ({stop_streak}/{stop_confirm_bars}): "
                        f"adverse={adverse:.2f} >= {stop_dist:.2f}."
                    ),
                    close_px,
                )

            reverse_cross = fast_prev >= med_prev and fast_now < med_now
            streak = (_REVERSE_CROSS_STREAK_BY_EPIC.get(open_trade.epic, 0) + 1) if reverse_cross else 0
            _REVERSE_CROSS_STREAK_BY_EPIC[open_trade.epic] = streak

            if use_reverse_exit and hold_elapsed and streak >= confirm_bars:
                return _finalize_close(
                    open_trade,
                    now,
                    (
                        f"{type(self).__name__}: Reverse cross exit LONG ({streak}/{confirm_bars} bars): "
                        f"EMA{fast_p} ({fast_now:.2f}) < EMA{med_p} ({med_now:.2f})."
                    ),
                    close_px,
                )

            return _hold_decision(
                open_trade,
                (
                    f"{type(self).__name__}: Holding LONG: close={close_px:.2f}, "
                    f"adverse={adverse:.2f}, stop_streak={stop_streak}/{stop_confirm_bars}, "
                    f"rev_exit={use_reverse_exit}, stop={stop_dist:.2f}."
                ),
                close_px,
            )

        if is_short:
            ref_px = close_px if stop_on_close else (high_px if high_px is not None else close_px)
            adverse = (ref_px - entry_px) if entry_px is not None else 0.0
            stop_breached = entry_px is not None and adverse >= stop_dist
            stop_streak = (_STOP_STREAK_BY_EPIC.get(open_trade.epic, 0) + 1) if stop_breached else 0
            _STOP_STREAK_BY_EPIC[open_trade.epic] = stop_streak

            if stop_streak >= stop_confirm_bars:
                return _finalize_close(
                    open_trade,
                    now,
                    (
                        f"{type(self).__name__}: Stop-loss SHORT ({stop_streak}/{stop_confirm_bars}): "
                        f"adverse={adverse:.2f} >= {stop_dist:.2f}."
                    ),
                    close_px,
                )

            reverse_cross = fast_prev <= med_prev and fast_now > med_now
            streak = (_REVERSE_CROSS_STREAK_BY_EPIC.get(open_trade.epic, 0) + 1) if reverse_cross else 0
            _REVERSE_CROSS_STREAK_BY_EPIC[open_trade.epic] = streak

            if use_reverse_exit and hold_elapsed and streak >= confirm_bars:
                return _finalize_close(
                    open_trade,
                    now,
                    (
                        f"{type(self).__name__}: Reverse cross exit SHORT ({streak}/{confirm_bars} bars): "
                        f"EMA{fast_p} ({fast_now:.2f}) > EMA{med_p} ({med_now:.2f})."
                    ),
                    close_px,
                )

            return _hold_decision(
                open_trade,
                (
                    f"{type(self).__name__}: Holding SHORT: close={close_px:.2f}, "
                    f"adverse={adverse:.2f}, stop_streak={stop_streak}/{stop_confirm_bars}, "
                    f"rev_exit={use_reverse_exit}, stop={stop_dist:.2f}."
                ),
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
    _OPEN_TIME_BY_EPIC.pop(open_trade.epic, None)
    _STOP_STREAK_BY_EPIC.pop(open_trade.epic, None)
    _REVERSE_CROSS_STREAK_BY_EPIC.pop(open_trade.epic, None)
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


def _latest_adx(candles: pd.DataFrame, period: int) -> float | None:
    adx_fn = getattr(trading_indicators, "average_directional_index", None) or getattr(
        trading_indicators, "adx", None
    )
    if callable(adx_fn) and len(candles) >= period + 1:
        try:
            vals = adx_fn(candles, period, 1)
            val = _finite(vals[-1]) if len(vals) > 0 else None
            if val is not None:
                return val
        except Exception:
            pass

    if not all(col in candles.columns for col in ("high", "low", "close")):
        return None
    if len(candles) < period * 2 + 1:
        return None

    high = candles["high"].astype(float).to_numpy()
    low = candles["low"].astype(float).to_numpy()
    close = candles["close"].astype(float).to_numpy()

    up_move = high[1:] - high[:-1]
    down_move = low[:-1] - low[1:]

    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    tr1 = high[1:] - low[1:]
    tr2 = np.abs(high[1:] - close[:-1])
    tr3 = np.abs(low[1:] - close[:-1])
    tr = np.maximum.reduce([tr1, tr2, tr3])

    alpha = 1.0 / period

    def _wilder_smooth(arr: np.ndarray) -> np.ndarray:
        out = np.empty_like(arr, dtype=float)
        out[0] = arr[0]
        for i in range(1, len(arr)):
            out[i] = (1.0 - alpha) * out[i - 1] + alpha * arr[i]
        return out

    atr_s = _wilder_smooth(tr)
    plus_di = 100.0 * _wilder_smooth(plus_dm) / np.where(atr_s == 0, np.nan, atr_s)
    minus_di = 100.0 * _wilder_smooth(minus_dm) / np.where(atr_s == 0, np.nan, atr_s)
    dx = 100.0 * np.abs(plus_di - minus_di) / np.where((plus_di + minus_di) == 0, np.nan, (plus_di + minus_di))
    dx_clean = np.nan_to_num(dx, nan=0.0)
    adx_s = _wilder_smooth(dx_clean)
    return _finite(adx_s[-1])


def _finite(value) -> float | None:
    try:
        res = float(value)
    except (TypeError, ValueError):
        return None
    return res if math.isfinite(res) else None