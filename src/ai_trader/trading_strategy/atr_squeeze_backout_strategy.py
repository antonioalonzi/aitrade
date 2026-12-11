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

# --- Strategy configuration (1-minute bars) ---
BREAKOUT_LOOKBACK = 20          # Bars for recent range high/low breakout channel
COMPRESSION_WINDOW = 30         # Bars to evaluate volatility squeeze (low recent ATR vs window)
ATR_PERIOD = 14
ATR_SQUEEZE_RATIO = 0.85        # Current ATR <= 0.85 * rolling median ATR indicates compression
MIN_ATR = 1.5                   # Minimum ATR floor in index points
BREAKOUT_BUFFER_ATR = 0.05      # Slight buffer above/below range extreme to reduce false clips

STOP_ATR_MULT = 1.4             # Initial ATR stop distance
MIN_STOP_DISTANCE = 4.0         # Minimum stop distance in index points
TRAIL_START_ATR = 1.4           # Favorable move (in ATR) before trailing activates
TRAIL_GIVEBACK_ATR = 0.75       # Max giveback from peak favorable move on trailing exit
MAX_HOLD_MINUTES = 35           # Hard time exit if breakout stalls

COOLDOWN_MINUTES = 12
MAX_TRADES_PER_DAY = 10
MAX_CONSECUTIVE_LOSSES_DAY = 3

DEFAULT_EPIC_PARAMS: dict[str, float] = {
    "BREAKOUT_LOOKBACK": BREAKOUT_LOOKBACK,
    "COMPRESSION_WINDOW": COMPRESSION_WINDOW,
    "ATR_SQUEEZE_RATIO": ATR_SQUEEZE_RATIO,
    "MIN_ATR": MIN_ATR,
    "BREAKOUT_BUFFER_ATR": BREAKOUT_BUFFER_ATR,
    "STOP_ATR_MULT": STOP_ATR_MULT,
    "MIN_STOP_DISTANCE": MIN_STOP_DISTANCE,
    "TRAIL_START_ATR": TRAIL_START_ATR,
    "TRAIL_GIVEBACK_ATR": TRAIL_GIVEBACK_ATR,
    "MAX_HOLD_MINUTES": MAX_HOLD_MINUTES,
    "COOLDOWN_MINUTES": COOLDOWN_MINUTES,
    "MAX_TRADES_PER_DAY": MAX_TRADES_PER_DAY,
    "MAX_CONSECUTIVE_LOSSES_DAY": MAX_CONSECUTIVE_LOSSES_DAY,
}

EPIC_PARAM_OVERRIDES: dict[str, dict[str, float]] = {
    "IX.D.SPTRD.DAILY.IP": {
        "MIN_ATR": 2.0,
        "MIN_STOP_DISTANCE": 5.0,
    },
    "IX.D.FTSE.DAILY.IP": {
        "MIN_ATR": 1.5,
        "MIN_STOP_DISTANCE": 4.0,
    },
}

# --- Runtime state keyed by epic ---
_ACTIVE_STOP_BY_EPIC: dict[str, float] = {}
_ACTIVE_PEAK_FAVORABLE_BY_EPIC: dict[str, float] = {}
_ACTIVE_ENTRY_TIME_BY_EPIC: dict[str, datetime] = {}
_LAST_CLOSE_BY_EPIC: dict[str, datetime] = {}
_TRADES_TODAY_BY_EPIC: dict[tuple[str, str], int] = {}
_CONSECUTIVE_LOSSES_TODAY_BY_EPIC: dict[tuple[str, str], int] = {}


def _params_for_epic(epic: str) -> dict[str, float]:
    resolved = dict(DEFAULT_EPIC_PARAMS)
    if epic in EPIC_PARAM_OVERRIDES:
        resolved.update(EPIC_PARAM_OVERRIDES[epic])
    return resolved


class AtrSqueezeBreakoutOpenStrategy(OpenStrategy):
    """Enters on range breakouts following a volatility (ATR) squeeze."""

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
                reasoning=f"{type(self).__name__}: Daily trade limit ({max_trades}) reached for {epic}.",
            )

        max_losses = int(params["MAX_CONSECUTIVE_LOSSES_DAY"])
        if _CONSECUTIVE_LOSSES_TODAY_BY_EPIC.get(day_key, 0) >= max_losses:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Daily consecutive loss stop ({max_losses}) reached for {epic}.",
            )

        cooldown = timedelta(minutes=params["COOLDOWN_MINUTES"])
        last_close = _LAST_CLOSE_BY_EPIC.get(epic)
        if last_close is not None and (now - last_close) < cooldown:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: In cooldown until {last_close + cooldown}.",
            )

        candles = trading_utils.avg_bid_offer(market_data)
        lookback = int(params["BREAKOUT_LOOKBACK"])
        comp_window = int(params["COMPRESSION_WINDOW"])
        required_bars = max(lookback + 2, comp_window + ATR_PERIOD + 1)
        if len(candles) < required_bars:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Need at least {required_bars} candles, got {len(candles)}.",
            )

        open_px = _finite(candles["open"].iloc[-1]) if "open" in candles.columns else _finite(candles["close"].iloc[-2])
        prev_close = _finite(candles["close"].iloc[-2])
        close_px = _finite(candles["close"].iloc[-1])
        atr_series = _atr_series(candles, comp_window)
        if None in (open_px, prev_close, close_px) or atr_series is None or len(atr_series) < 2:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Missing OHLC or ATR series.",
            )

        atr_now = atr_series[-1]
        if atr_now < params["MIN_ATR"] or atr_now <= 0:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: ATR {atr_now:.2f} below minimum {params['MIN_ATR']:.2f}.",
            )

        # Check whether ATR compressed recently (within the last 5 bars) relative to rolling median ATR
        recent_atrs = atr_series[-5:]
        med_atr = _median(atr_series[-comp_window:])
        if med_atr is None or med_atr <= 0:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Invalid rolling median ATR.",
            )

        min_recent_atr = min(recent_atrs)
        squeeze_ratio = min_recent_atr / med_atr
        if squeeze_ratio > params["ATR_SQUEEZE_RATIO"]:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=(
                    f"{type(self).__name__}: "
                    f"No volatility squeeze: min_recent_atr/med_atr={squeeze_ratio:.2f} "
                    f"> {params['ATR_SQUEEZE_RATIO']:.2f}."
                ),
            )

        if "high" not in candles.columns or "low" not in candles.columns:
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Missing high/low candle columns.",
            )

        prior_highs = [_finite(v) for v in candles["high"].iloc[-lookback - 1 : -1]]
        prior_lows = [_finite(v) for v in candles["low"].iloc[-lookback - 1 : -1]]
        if any(v is None for v in prior_highs) or any(v is None for v in prior_lows):
            return OpenDecision(
                direction=TradeDirection.NONE,
                reasoning=f"{type(self).__name__}: Non-finite high/low values in lookback range.",
            )

        range_high = max(prior_highs)  # type: ignore[arg-type]
        range_low = min(prior_lows)    # type: ignore[arg-type]
        buffer = atr_now * params["BREAKOUT_BUFFER_ATR"]
        stop_dist = max(atr_now * params["STOP_ATR_MULT"], params["MIN_STOP_DISTANCE"])

        bullish_breakout = (
            close_px > (range_high + buffer)
            and prev_close <= (range_high + buffer)
            and close_px > open_px
        )
        if bullish_breakout:
            _set_trade_state(epic, stop_dist, now)
            _TRADES_TODAY_BY_EPIC[day_key] = _TRADES_TODAY_BY_EPIC.get(day_key, 0) + 1
            return OpenDecision(
                direction=TradeDirection.BUY,
                stop_distance=round(stop_dist, 2),
                reasoning=(
                    f"{type(self).__name__}: "
                    f"Squeeze breakout LONG: close={close_px:.2f} > range_high={range_high:.2f} "
                    f"(squeeze_ratio={squeeze_ratio:.2f}, atr={atr_now:.2f}, stop={stop_dist:.2f})."
                ),
            )

        bearish_breakout = (
            close_px < (range_low - buffer)
            and prev_close >= (range_low - buffer)
            and close_px < open_px
        )
        if bearish_breakout:
            _set_trade_state(epic, stop_dist, now)
            _TRADES_TODAY_BY_EPIC[day_key] = _TRADES_TODAY_BY_EPIC.get(day_key, 0) + 1
            return OpenDecision(
                direction=TradeDirection.SELL,
                stop_distance=round(stop_dist, 2),
                reasoning=(
                    f"{type(self).__name__}: "
                    f"Squeeze breakout SHORT: close={close_px:.2f} < range_low={range_low:.2f} "
                    f"(squeeze_ratio={squeeze_ratio:.2f}, atr={atr_now:.2f}, stop={stop_dist:.2f})."
                ),
            )

        return OpenDecision(
            direction=TradeDirection.NONE,
            reasoning=(
                f"{type(self).__name__}: "
                f"Squeeze active ({squeeze_ratio:.2f}), awaiting range breakout: "
                f"range=[{range_low:.2f}, {range_high:.2f}], close={close_px:.2f}."
            ),
        )


class AtrSqueezeBreakoutCloseStrategy(CloseStrategy):
    """Exits squeeze breakout trades via hard stop, trailing profit giveback, or max hold time."""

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
        if candles.empty:
            return CloseDecision(should_close=False, reasoning=f"{type(self).__name__}: Empty candles.")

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
        atr_series = _atr_series(candles, 2)
        atr = atr_series[-1] if atr_series else params["MIN_STOP_DISTANCE"]

        stop_dist = _ACTIVE_STOP_BY_EPIC.get(open_trade.epic)
        if stop_dist is None or stop_dist <= 0:
            stop_dist = max(atr * params["STOP_ATR_MULT"], params["MIN_STOP_DISTANCE"])

        entry_time = _ACTIVE_ENTRY_TIME_BY_EPIC.get(open_trade.epic)
        max_hold = timedelta(minutes=int(params["MAX_HOLD_MINUTES"]))
        if entry_time is not None and (now - entry_time) >= max_hold:
            return _close_and_record(
                open_trade,
                now,
                f"{type(self).__name__}: Time exit after {int(params['MAX_HOLD_MINUTES'])}m.",
                close_px,
            )

        trail_start = atr * params["TRAIL_START_ATR"]
        trail_giveback = atr * params["TRAIL_GIVEBACK_ATR"]
        peak_fav = _ACTIVE_PEAK_FAVORABLE_BY_EPIC.get(open_trade.epic, 0.0)

        is_long = open_trade.direction in (TradeDirection.BUY, "BUY")
        is_short = open_trade.direction in (TradeDirection.SELL, "SELL")

        if is_long:
            worst = low_px if low_px is not None else close_px
            if entry_px is not None and (entry_px - worst) >= stop_dist:
                return _close_and_record(
                    open_trade,
                    now,
                    f"{type(self).__name__}: Stop-loss LONG: adverse={(entry_px - worst):.2f} >= {stop_dist:.2f}.",
                    close_px,
                )
            if entry_px is not None:
                fav = max(0.0, close_px - entry_px)
                peak_fav = max(peak_fav, fav)
                _ACTIVE_PEAK_FAVORABLE_BY_EPIC[open_trade.epic] = peak_fav
                if peak_fav >= trail_start and (peak_fav - fav) >= trail_giveback:
                    return _close_and_record(
                        open_trade,
                        now,
                        f"{type(self).__name__}: Trailing exit LONG: peak=+{peak_fav:.2f}, current=+{fav:.2f}.",
                        close_px,
                    )
            return _hold_decision(
                open_trade,
                f"{type(self).__name__}: Holding LONG: close={close_px:.2f}, peak=+{peak_fav:.2f}, stop={stop_dist:.2f}.",
                close_px,
            )

        if is_short:
            worst = high_px if high_px is not None else close_px
            if entry_px is not None and (worst - entry_px) >= stop_dist:
                return _close_and_record(
                    open_trade,
                    now,
                    f"{type(self).__name__}: Stop-loss SHORT: adverse={(worst - entry_px):.2f} >= {stop_dist:.2f}.",
                    close_px,
                )
            if entry_px is not None:
                fav = max(0.0, entry_px - close_px)
                peak_fav = max(peak_fav, fav)
                _ACTIVE_PEAK_FAVORABLE_BY_EPIC[open_trade.epic] = peak_fav
                if peak_fav >= trail_start and (peak_fav - fav) >= trail_giveback:
                    return _close_and_record(
                        open_trade,
                        now,
                        f"{type(self).__name__}: Trailing exit SHORT: peak=+{peak_fav:.2f}, current=+{fav:.2f}.",
                        close_px,
                    )
            return _hold_decision(
                open_trade,
                f"{type(self).__name__}: Holding SHORT: close={close_px:.2f}, peak=+{peak_fav:.2f}, stop={stop_dist:.2f}.",
                close_px,
            )

        return CloseDecision(
            should_close=False,
            reasoning=f"{type(self).__name__}: Unsupported trade direction: {open_trade.direction!r}.",
        )


def _set_trade_state(epic: str, stop_distance: float, entry_time: datetime) -> None:
    _ACTIVE_STOP_BY_EPIC[epic] = stop_distance
    _ACTIVE_PEAK_FAVORABLE_BY_EPIC[epic] = 0.0
    _ACTIVE_ENTRY_TIME_BY_EPIC[epic] = entry_time


def _clear_trade_state(epic: str) -> None:
    _ACTIVE_STOP_BY_EPIC.pop(epic, None)
    _ACTIVE_PEAK_FAVORABLE_BY_EPIC.pop(epic, None)
    _ACTIVE_ENTRY_TIME_BY_EPIC.pop(epic, None)


def _close_and_record(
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

    _clear_trade_state(open_trade.epic)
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


def _atr_series(candles: pd.DataFrame, count: int) -> list[float] | None:
    atr_fn = getattr(trading_indicators, "average_true_range", None) or getattr(
        trading_indicators, "atr", None
    )
    if not callable(atr_fn) or len(candles) < ATR_PERIOD + 1:
        return None
    try:
        raw = atr_fn(candles, ATR_PERIOD, count)
        if isinstance(raw, (list, tuple, pd.Series)):
            vals = [_finite(x) for x in raw]
        else:
            single = _finite(raw)
            vals = [single] if single is not None else []
        if not vals or any(v is None for v in vals):
            return None
        return vals  # type: ignore[return-value]
    except Exception:
        return None


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / 2.0


def _finite(value) -> float | None:
    try:
        res = float(value)
    except (TypeError, ValueError):
        return None
    return res if math.isfinite(res) else None
