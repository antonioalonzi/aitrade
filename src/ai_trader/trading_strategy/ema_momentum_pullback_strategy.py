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

# --- Indicator & lookback periods (1-minute bars) ---
FAST_PERIOD = 10
MEDIUM_PERIOD = 30
SLOW_PERIOD = 90
SLOPE_LOOKBACK = 20        # Bars back to measure slow EMA trend displacement
FAST_SLOPE_LOOKBACK = 3    # Bars back to confirm fast EMA momentum direction
PULLBACK_LOOKBACK = 3      # Recent bars allowed for the pullback touch into EMA 10/30
ATR_PERIOD = 14

# --- Default entry thresholds (normalized by ATR) & risk/exit parameters ---
MIN_SLOPE_ATR = 1.1              # Minimum 20-bar slow EMA move in ATR units
MIN_SPREAD_ATR = 0.35            # Minimum separation between fast and medium EMAs
MAX_STRETCH_FROM_MED_ATR = 1.5   # Avoid entering far away from EMA 30 after move already ran
ATR_STOP_MULTIPLIER = 2.0        # Wide enough to sit outside normal EMA 30 bounce noise
MIN_STOP_DISTANCE = 5.0          # Floor stop distance in index points
SLOW_EMA_STOP_BUFFER_ATR = 0.5   # Buffer beyond EMA 90 so stop isn't parked right on resistance/support
TRAIL_START_ATR = 2.0            # Favorable move (in ATR) required before trailing activates
TRAIL_PULLBACK_ATR = 1.25        # Max giveback from peak favorable excursion before trailing exit
COOLDOWN_MINUTES = 15            # Minimum gap after a closed trade on the same epic

DEFAULT_EPIC_PARAMS: dict[str, float] = {
    "MIN_SLOPE_ATR": MIN_SLOPE_ATR,
    "MIN_SPREAD_ATR": MIN_SPREAD_ATR,
    "MAX_STRETCH_FROM_MED_ATR": MAX_STRETCH_FROM_MED_ATR,
    "ATR_STOP_MULTIPLIER": ATR_STOP_MULTIPLIER,
    "MIN_STOP_DISTANCE": MIN_STOP_DISTANCE,
    "SLOW_EMA_STOP_BUFFER_ATR": SLOW_EMA_STOP_BUFFER_ATR,
    "TRAIL_START_ATR": TRAIL_START_ATR,
    "TRAIL_PULLBACK_ATR": TRAIL_PULLBACK_ATR,
    "COOLDOWN_MINUTES": COOLDOWN_MINUTES,
}

EPIC_PARAM_OVERRIDES: dict[str, dict[str, float]] = {
    "IX.D.SPTRD.DAILY.IP": {
        "ATR_STOP_MULTIPLIER": 2.0,
        "TRAIL_START_ATR": 2.0,
        "TRAIL_PULLBACK_ATR": 1.25,

    },
    "IX.D.FTSE.DAILY.IP": {
        "ATR_STOP_MULTIPLIER": 1.5,
        "TRAIL_START_ATR": 3.0,
        "TRAIL_PULLBACK_ATR": 2.5,
    },
}

# --- Module-level runtime state (single active trade model) ---
_ACTIVE_STOP_DISTANCE: float | None = None
_ACTIVE_PEAK_FAVORABLE: float = 0.0
_LAST_CLOSE_BY_EPIC: dict[str, datetime] = {}
_TRADES_TODAY_BY_EPIC: dict[tuple[str, str], int] = {}


def _params_for_epic(epic: str) -> dict[str, float]:
    """Resolve configurable parameters for `epic` from defaults, epic overrides, and `config`."""
    resolved = dict(DEFAULT_EPIC_PARAMS)
    if epic in EPIC_PARAM_OVERRIDES:
        resolved.update(EPIC_PARAM_OVERRIDES[epic])

    return resolved


class EmaMomentumPullbackOpenStrategy(OpenStrategy):
    """Enters trend-aligned pullback rejections using 10/30/90 EMAs scaled by ATR."""

    def evaluate(self, market_data: pd.DataFrame, epic: str) -> OpenDecision:
        global _ACTIVE_STOP_DISTANCE, _ACTIVE_PEAK_FAVORABLE

        if market_data.empty:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Insufficient candle/EMA data.",
            )

        now = market_data_datetime(market_data)
        params = _params_for_epic(epic)
        cooldown_minutes = params["COOLDOWN_MINUTES"]
        day_key = (epic, now.strftime("%Y-%m-%d"))

        # Enforce post-exit cooldown per epic to reduce rapid back-to-back whipsaws.
        last_close = _LAST_CLOSE_BY_EPIC.get(epic)
        if last_close is not None and (now - last_close) < timedelta(minutes=cooldown_minutes):
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Cooldown active after recent trade [last_close={last_close}].",
            )

        # Compute EMAs/ATR on mid-price (`avg_bid_offer`).
        candles = trading_utils.avg_bid_offer(market_data)
        series = _ema_series(candles)
        if series is None or len(candles) < PULLBACK_LOOKBACK + 2:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Insufficient candle/EMA data.",
            )

        fast_ref = series[FAST_PERIOD][-1 - FAST_SLOPE_LOOKBACK]
        fast_prev, fast = series[FAST_PERIOD][-2], series[FAST_PERIOD][-1]
        med = series[MEDIUM_PERIOD][-1]
        slow = series[SLOW_PERIOD][-1]
        slow_ref = series[SLOW_PERIOD][-1 - SLOPE_LOOKBACK]

        open_price = _finite(candles["open"].iloc[-1]) if "open" in candles.columns else _finite(candles["close"].iloc[-2])
        close_prev = _finite(candles["close"].iloc[-2])
        close = _finite(candles["close"].iloc[-1])
        low = _finite(candles["low"].iloc[-1]) if "low" in candles.columns else close
        high = _finite(candles["high"].iloc[-1]) if "high" in candles.columns else close
        atr = _latest_atr(candles)
        if None in (open_price, close_prev, close, low, high, atr):
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Missing OHLC or ATR data.",
            )

        # Recent pullback window (last N completed/current bars) to verify price actually
        # tested the EMA 10/30 value zone before rejecting back in trend direction.
        recent_lows = [_finite(v) for v in candles["low"].iloc[-PULLBACK_LOOKBACK:]] if "low" in candles.columns else [close]
        recent_highs = [_finite(v) for v in candles["high"].iloc[-PULLBACK_LOOKBACK:]] if "high" in candles.columns else [close]
        if any(v is None for v in recent_lows) or any(v is None for v in recent_highs):
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Missing recent high/low window data.",
            )

        slope_delta = slow - slow_ref
        min_slope = atr * params["MIN_SLOPE_ATR"]
        has_spread = abs(fast - med) >= (atr * params["MIN_SPREAD_ATR"])

        # Bullish entry: uptrending slow EMA, rising fast EMA, stacked EMAs, genuine pullback
        # into EMA 10/30 zone over the last few bars, followed by a bullish rejection close
        # back above EMA 10 (not chasing an already extended candle).
        fast_rising = fast > fast_prev and fast > fast_ref
        touched_pullback_zone_long = min(recent_lows) <= fast and min(recent_lows) >= (slow - atr * 0.25)
        rejected_upward = close >= fast and close > open_price and close > close_prev
        not_stretched_long = (close - med) <= (atr * params["MAX_STRETCH_FROM_MED_ATR"])
        if slope_delta >= min_slope:
            if (
                fast_rising
                and has_spread
                and fast > med > slow
                and touched_pullback_zone_long
                and rejected_upward
                and not_stretched_long
            ):
                # Place stop beyond the recent pullback swing low and clear of EMA 90 structure.
                structural_stop = max(
                    close - min(recent_lows) + (atr * 0.5),
                    close - slow + (atr * params["SLOW_EMA_STOP_BUFFER_ATR"]),
                    atr * params["ATR_STOP_MULTIPLIER"],
                    params["MIN_STOP_DISTANCE"],
                )
                _ACTIVE_STOP_DISTANCE = structural_stop
                _ACTIVE_PEAK_FAVORABLE = 0.0
                _TRADES_TODAY_BY_EPIC[day_key] = _TRADES_TODAY_BY_EPIC.get(day_key, 0) + 1
                return OpenDecision(
                    direction=TradeDirection.BUY,
                    stop_distance=round(structural_stop, 2),
                    reasoning=(
                        f"{type(self).__name__}: Long: EMA {SLOW_PERIOD} rising (+{slope_delta:.2f}), EMA {FAST_PERIOD} rising, "
                        f"{FAST_PERIOD}>{MEDIUM_PERIOD}>{SLOW_PERIOD}, pullback rejected above EMA {FAST_PERIOD} "
                        f"(stop={structural_stop:.2f})."
                    ),
                )
            else:
                return OpenDecision(
                    direction=TradeDirection.NONE,
                    reasoning=(
                        f"{type(self).__name__}: Long slope met but pullback setup conditions failed: "
                        f"fast_rising={fast_rising}, has_spread={has_spread}, "
                        f"ema_stack={fast > med > slow}, "
                        f"touched_pullback_zone={touched_pullback_zone_long}, "
                        f"rejected_upward={rejected_upward}, "
                        f"not_stretched={not_stretched_long}; "
                        f"fast={fast:.4f}, med={med:.4f}, slow={slow:.4f}, "
                        f"min_recent_low={min(recent_lows):.4f}, close={close:.4f}, "
                        f"open={open_price:.4f}, close_prev={close_prev:.4f}, "
                        f"atr={atr:.4f}, slope_delta={slope_delta:.4f}, min_slope={min_slope:.4f}."
                    ),
                )
        elif -slope_delta >= min_slope:
            # Bearish entry: downtrending slow EMA, falling fast EMA, stacked bearish EMAs,
            # genuine bounce into EMA 10/30 zone over the last few bars, followed by a bearish
            # rejection close back below EMA 10 (instead of shorting the bottom of a drop).
            fast_falling = fast < fast_prev and fast < fast_ref
            touched_pullback_zone_short = max(recent_highs) >= fast and max(recent_highs) <= (slow + atr * 0.25)
            rejected_downward = close <= fast and close < open_price and close < close_prev
            not_stretched_short = (med - close) <= (atr * params["MAX_STRETCH_FROM_MED_ATR"])
            if (
                fast_falling
                and has_spread
                and fast < med < slow
                and touched_pullback_zone_short
                and rejected_downward
                and not_stretched_short
            ):
                # Place stop beyond the recent bounce swing high and clear of EMA 90 resistance.
                structural_stop = max(
                    max(recent_highs) - close + (atr * 0.5),
                    slow - close + (atr * params["SLOW_EMA_STOP_BUFFER_ATR"]),
                    atr * params["ATR_STOP_MULTIPLIER"],
                    params["MIN_STOP_DISTANCE"],
                )
                _ACTIVE_STOP_DISTANCE = structural_stop
                _ACTIVE_PEAK_FAVORABLE = 0.0
                _TRADES_TODAY_BY_EPIC[day_key] = _TRADES_TODAY_BY_EPIC.get(day_key, 0) + 1
                return OpenDecision(
                    direction=TradeDirection.SELL,
                    stop_distance=round(structural_stop, 2),
                    reasoning=(
                        f"{type(self).__name__}: Short: EMA {SLOW_PERIOD} falling ({slope_delta:.2f}), EMA {FAST_PERIOD} falling, "
                        f"{FAST_PERIOD}<{MEDIUM_PERIOD}<{SLOW_PERIOD}, bounce rejected below EMA {FAST_PERIOD} "
                        f"(stop={structural_stop:.2f})."
                    ),
                )
            else:
                return OpenDecision(
                    direction=TradeDirection.NONE,
                    reasoning=(
                        f"{type(self).__name__}: Short slope met but pullback setup conditions failed: "
                        f"fast_falling={fast_falling}, has_spread={has_spread}, "
                        f"ema_stack={fast < med < slow}, "
                        f"touched_pullback_zone={touched_pullback_zone_short}, "
                        f"rejected_downward={rejected_downward}, "
                        f"not_stretched={not_stretched_short}; "
                        f"fast={fast:.4f}, med={med:.4f}, slow={slow:.4f}, "
                        f"max_recent_high={max(recent_highs):.4f}, close={close:.4f}, "
                        f"open={open_price:.4f}, close_prev={close_prev:.4f}, "
                        f"atr={atr:.4f}, slope_delta={slope_delta:.4f}, min_slope={min_slope:.4f}."
                    ),
                )
        else:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=(
                    f"{type(self).__name__}: Minimum EMA slope not reached: slope_delta={slope_delta:.4f}, "
                    f"min_slope={min_slope:.4f}."
                ),
            )


class EmaMomentumPullbackCloseStrategy(CloseStrategy):
    """Exits open positions on internal stop_distance, ATR trailing giveback, or EMA structure breaks."""

    def evaluate(
            self,
            market_data: pd.DataFrame,
            open_position: dict,
            open_trade: Trade
    ) -> CloseDecision:
        global _ACTIVE_STOP_DISTANCE, _ACTIVE_PEAK_FAVORABLE

        if market_data.empty:
            return CloseDecision(should_close=False, reasoning=f"{type(self).__name__}: Insufficient candle/EMA data.")

        now = market_data_datetime(market_data)
        params = _params_for_epic(open_trade.epic)

        candles = trading_utils.avg_bid_offer(market_data)
        series = _ema_series(candles)
        if series is None:
            return CloseDecision(should_close=False, reasoning=f"{type(self).__name__}: Insufficient candle/EMA data.")

        close_price = _finite(candles["close"].iloc[-1])
        previous_close = _finite(candles["close"].iloc[-2]) if len(candles) > 1 else None
        low = _finite(candles["low"].iloc[-1]) if "low" in candles.columns else close_price
        high = _finite(candles["high"].iloc[-1]) if "high" in candles.columns else close_price
        if close_price is None:
            return CloseDecision(should_close=False, reasoning=f"{type(self).__name__}: Missing close price.")

        fast = series[FAST_PERIOD][-1]
        med = series[MEDIUM_PERIOD][-1]
        slow_prev, slow = series[SLOW_PERIOD][-2], series[SLOW_PERIOD][-1]

        entry_price = _finite(
            getattr(open_trade, "open_price", None)
            or getattr(open_trade, "open_level", None)
            or getattr(open_trade, "entry_price", None)
            or open_position.get("level")
            or open_position.get("openLevel")
        )
        atr = _latest_atr(candles) or params["MIN_STOP_DISTANCE"]
        stop_distance = (
            _ACTIVE_STOP_DISTANCE
            if _ACTIVE_STOP_DISTANCE is not None and _ACTIVE_STOP_DISTANCE > 0
            else max(atr * params["ATR_STOP_MULTIPLIER"], params["MIN_STOP_DISTANCE"])
        )
        trail_start = atr * params["TRAIL_START_ATR"]
        trail_giveback = atr * params["TRAIL_PULLBACK_ATR"]

        is_long = open_trade.direction in (TradeDirection.BUY, "BUY")
        is_short = open_trade.direction in (TradeDirection.SELL, "SELL")

        if is_long:
            # 1. Internal hard stop-loss check (using intrabar low if available, else close).
            worst_price = low if low is not None else close_price
            if entry_price is not None and (entry_price - worst_price) >= stop_distance:
                _clear_active_trade_state()
                _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
                return _close_decision(
                    open_trade,
                    True,
                    (
                        f"{type(self).__name__}: Stop-loss exit long: adverse move {(entry_price - worst_price):.2f} "
                        f">= stop_distance {stop_distance:.2f}."
                    ),
                    close_price,
                )

            # 2. Trailing-profit ratchet.
            if entry_price is not None:
                favorable = max(0.0, close_price - entry_price)
                _ACTIVE_PEAK_FAVORABLE = max(_ACTIVE_PEAK_FAVORABLE, favorable)
                if _ACTIVE_PEAK_FAVORABLE >= trail_start and (_ACTIVE_PEAK_FAVORABLE - favorable) >= trail_giveback:
                    peak_snapshot = _ACTIVE_PEAK_FAVORABLE
                    _clear_active_trade_state()
                    _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
                    return _close_decision(
                        open_trade,
                        True,
                        f"{type(self).__name__}: Trailing exit long: peak +{peak_snapshot:.2f}, current +{favorable:.2f}.",
                        close_price,
                    )

            # 3. Structural exit: either 10 EMA is below 30 EMA while price closes below 30 EMA
            # (state-based, not requiring single-bar cross coincidence), or price breaks below 90 EMA.
            ema_10_30_break = fast < med and close_price < med
            ema_90_break = (
                previous_close is not None
                and slow_prev is not None
                and previous_close >= slow_prev
                and close_price < slow
            )
            if ema_10_30_break or ema_90_break:
                _clear_active_trade_state()
                _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
                return _close_decision(
                    open_trade,
                    True,
                    (
                        f"{type(self).__name__}: Close long: trend structure broken "
                        f"(EMA {FAST_PERIOD}<{MEDIUM_PERIOD} with close below EMA {MEDIUM_PERIOD}: "
                        f"{ema_10_30_break}; break below EMA {SLOW_PERIOD}: {ema_90_break})."
                    ),
                    close_price,
                )

            adverse_move = entry_price - worst_price if entry_price is not None else None
            giveback = _ACTIVE_PEAK_FAVORABLE - favorable if entry_price is not None else None
            trailing_exit = (
                giveback is not None
                and _ACTIVE_PEAK_FAVORABLE >= trail_start
                and giveback >= trail_giveback
            )
            return _close_decision(
                open_trade,
                False,
                (
                    f"{type(self).__name__}: Holding long: stop_hit={adverse_move is not None and adverse_move >= stop_distance} "
                    f"(entry={entry_price}, worst_price={worst_price:.4f}, "
                    f"adverse_move={adverse_move}, stop_distance={stop_distance:.4f}); "
                    f"trailing_exit={trailing_exit} "
                    f"(favorable={favorable if entry_price is not None else None}, "
                    f"peak_favorable={_ACTIVE_PEAK_FAVORABLE:.4f}, giveback={giveback}, "
                    f"trail_start={trail_start:.4f}, trail_giveback={trail_giveback:.4f}); "
                    f"ema_10_30_break={ema_10_30_break}, ema_90_break={ema_90_break}; "
                    f"close={close_price:.4f}, EMA{FAST_PERIOD}={fast:.4f}, "
                    f"EMA{MEDIUM_PERIOD}={med:.4f}, EMA{SLOW_PERIOD}={slow:.4f}, "
                    f"previous_close={previous_close}, previous_EMA{SLOW_PERIOD}={slow_prev}, "
                    f"ATR={atr:.4f}."
                ),
                close_price,
            )

        if is_short:
            # 1. Internal hard stop-loss check (using intrabar high if available, else close).
            worst_price = high if high is not None else close_price
            if entry_price is not None and (worst_price - entry_price) >= stop_distance:
                _clear_active_trade_state()
                _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
                return _close_decision(
                    open_trade,
                    True,
                    (
                        f"{type(self).__name__}: Stop-loss exit short: adverse move {(worst_price - entry_price):.2f} "
                        f">= stop_distance {stop_distance:.2f}."
                    ),
                    close_price,
                )

            # 2. Trailing-profit ratchet.
            if entry_price is not None:
                favorable = max(0.0, entry_price - close_price)
                _ACTIVE_PEAK_FAVORABLE = max(_ACTIVE_PEAK_FAVORABLE, favorable)
                if _ACTIVE_PEAK_FAVORABLE >= trail_start and (_ACTIVE_PEAK_FAVORABLE - favorable) >= trail_giveback:
                    peak_snapshot = _ACTIVE_PEAK_FAVORABLE
                    _clear_active_trade_state()
                    _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
                    return _close_decision(
                        open_trade,
                        True,
                        f"{type(self).__name__}: Trailing exit short: peak +{peak_snapshot:.2f}, current +{favorable:.2f}.",
                        close_price,
                    )

            # 3. Structural exit: either 10 EMA is above 30 EMA while price closes above 30 EMA
            # (state-based, not requiring single-bar cross coincidence), or price breaks above 90 EMA.
            ema_10_30_break = fast > med and close_price > med
            ema_90_break = (
                previous_close is not None
                and slow_prev is not None
                and previous_close <= slow_prev
                and close_price > slow
            )
            if ema_10_30_break or ema_90_break:
                _clear_active_trade_state()
                _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
                return _close_decision(
                    open_trade,
                    True,
                    (
                        f"{type(self).__name__}: Close short: trend structure broken "
                        f"(EMA {FAST_PERIOD}>{MEDIUM_PERIOD} with close above EMA {MEDIUM_PERIOD}: "
                        f"{ema_10_30_break}; break above EMA {SLOW_PERIOD}: {ema_90_break})."
                    ),
                    close_price,
                )

            adverse_move = worst_price - entry_price if entry_price is not None else None
            giveback = _ACTIVE_PEAK_FAVORABLE - favorable if entry_price is not None else None
            trailing_exit = (
                giveback is not None
                and _ACTIVE_PEAK_FAVORABLE >= trail_start
                and giveback >= trail_giveback
            )
            return _close_decision(
                open_trade,
                False,
                (
                    f"{type(self).__name__}: Holding short: stop_hit={adverse_move is not None and adverse_move >= stop_distance} "
                    f"(entry={entry_price}, worst_price={worst_price:.4f}, "
                    f"adverse_move={adverse_move}, stop_distance={stop_distance:.4f}); "
                    f"trailing_exit={trailing_exit} "
                    f"(favorable={favorable if entry_price is not None else None}, "
                    f"peak_favorable={_ACTIVE_PEAK_FAVORABLE:.4f}, giveback={giveback}, "
                    f"trail_start={trail_start:.4f}, trail_giveback={trail_giveback:.4f}); "
                    f"ema_10_30_break={ema_10_30_break}, ema_90_break={ema_90_break}; "
                    f"close={close_price:.4f}, EMA{FAST_PERIOD}={fast:.4f}, "
                    f"EMA{MEDIUM_PERIOD}={med:.4f}, EMA{SLOW_PERIOD}={slow:.4f}, "
                    f"previous_close={previous_close}, previous_EMA{SLOW_PERIOD}={slow_prev}, "
                    f"ATR={atr:.4f}."
                ),
                close_price,
            )

        return CloseDecision(
            should_close=False,
            reasoning=(
                f"{type(self).__name__}: Cannot evaluate close conditions for unsupported trade direction "
                f"{open_trade.direction!r}; close_price={close_price:.4f}, "
                f"EMA{FAST_PERIOD}={fast:.4f}, EMA{MEDIUM_PERIOD}={med:.4f}, "
                f"EMA{SLOW_PERIOD}={slow:.4f}."
            ),
        )


def _close_decision(
        open_trade: Trade,
        should_close: bool,
        reasoning: str,
        current_price: float
) -> CloseDecision:
    profit = open_trade.calculate_profit_and_loss(current_price)
    status = f"Profit: {profit:.2f}, Current price: {current_price:.2f}."

    return CloseDecision(
        should_close=should_close,
        reasoning=f"{reasoning} {status}",
    )


def _clear_active_trade_state() -> None:
    """Reset scalar state for the active trade on exit."""
    global _ACTIVE_STOP_DISTANCE, _ACTIVE_PEAK_FAVORABLE
    _ACTIVE_STOP_DISTANCE = None
    _ACTIVE_PEAK_FAVORABLE = 0.0


def _ema_series(candles) -> dict[int, list[float]] | None:
    """Compute finite EMA series for fast, medium, and slow periods; None if insufficient data."""
    if len(candles) < SLOW_PERIOD:
        return None

    result: dict[int, list[float]] = {}
    for period in (FAST_PERIOD, MEDIUM_PERIOD, SLOW_PERIOD):
        raw_values = trading_indicators.window_exponential_average(candles, period, len(candles))
        finite_values = [_finite(v) for v in raw_values]
        if any(v is None for v in finite_values) or len(finite_values) < 2:
            return None
        result[period] = finite_values  # type: ignore[assignment]
    return result


def _latest_atr(candles) -> float | None:
    """Return the latest positive ATR value if available, otherwise None."""
    atr_fn = getattr(trading_indicators, "average_true_range", None) or getattr(
        trading_indicators, "atr", None
    )
    if callable(atr_fn) and len(candles) >= ATR_PERIOD + 1:
        try:
            atr_vals = atr_fn(candles, ATR_PERIOD, 1)
            atr = _finite(atr_vals[-1]) if len(atr_vals) > 0 else None
            if atr is not None and atr > 0:
                return atr
        except Exception:
            pass
    return None


def _finite(value) -> float | None:
    """Convert `value` to a finite `float`, returning `None` for NaN/Inf/invalid inputs."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None