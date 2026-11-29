import math
from datetime import datetime, timedelta

from ai_data_downloader.market_data.market_data_repository import MarketDataRepository
from ai_trader.openai.openai_client import CloseDecision, OpenPositionRecommendation
from ai_trader.trade.trade import Trade, TradeDirection
from ai_trader.trading_strategy.strategy import CloseStrategy, OpenStrategy
from ai_trader.trading_utils import trading_indicators, trading_utils

# --- Indicator & lookback periods (1-minute bars) ---
FAST_PERIOD = 10
MEDIUM_PERIOD = 30
SLOW_PERIOD = 90
SLOPE_LOOKBACK = 20       # Bars back to measure slow EMA trend displacement
FAST_SLOPE_LOOKBACK = 3   # Bars back to confirm fast EMA momentum direction
ATR_PERIOD = 14

# --- Entry thresholds (normalized by ATR) & risk/exit parameters ---
MIN_SLOPE_ATR = 1.1             # Minimum 20-bar slow EMA move in ATR units
MIN_SPREAD_ATR = 0.35           # Minimum separation between fast and medium EMAs
MAX_STRETCH_FROM_MED_ATR = 2.0  # Guards against chasing price overextended from EMA 30
ATR_STOP_MULTIPLIER = 1.25
MIN_STOP_DISTANCE = 3.0         # Floor stop distance in index points
TRAIL_START_ATR = 2.0           # Favorable move (in ATR) required before trailing activates
TRAIL_PULLBACK_ATR = 1.25       # Max giveback from peak favorable excursion before trailing exit
COOLDOWN_MINUTES = 15           # Minimum gap after a closed trade on the same epic

# --- Module-level runtime state across evaluations ---
_PEAK_FAVORABLE_BY_TRADE: dict[str, float] = {}
_LAST_CLOSE_BY_EPIC: dict[str, datetime] = {}
_TRADES_TODAY_BY_EPIC: dict[tuple[str, str], int] = {}


class EmaMomentumPullbackOpenStrategy(OpenStrategy):
    """Enters trend-aligned pullback bounces using 10/30/90 EMAs scaled by ATR."""

    def __init__(
            self,
            market_data_repository: MarketDataRepository,
            config: dict
    ):
        self.market_data_repository = market_data_repository
        self.config = config
        self.backtest_datetime = None

    def evaluate(self, now: datetime, epic: str) -> OpenPositionRecommendation:
        day_key = (epic, now.strftime("%Y-%m-%d"))

        # Enforce post-exit cooldown per epic to reduce rapid back-to-back whipsaws.
        last_close = _LAST_CLOSE_BY_EPIC.get(epic)
        if last_close is not None and (now - last_close) < timedelta(minutes=COOLDOWN_MINUTES):
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning=f"Cooldown active after recent trade [last_close={last_close}].",
            )

        # Fetch candles up to `now` on mid-price (`avg_bid_offer`) and compute EMAs/ATR.
        market_data = self.market_data_repository.get_latest_market_data(epic, 1, now)
        candles = trading_utils.avg_bid_offer(market_data)
        series = _ema_series(candles)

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

        slope_delta = slow - slow_ref
        min_slope = atr * MIN_SLOPE_ATR
        has_spread = abs(fast - med) >= (atr * MIN_SPREAD_ATR)
        stop_distance = max(atr * ATR_STOP_MULTIPLIER, MIN_STOP_DISTANCE)

        # Bullish entry: uptrending slow EMA, rising fast EMA, stacked EMAs, pullback to fast EMA
        # holding >= medium EMA, not over-stretched above medium EMA, and bullish close.
        fast_rising = fast > fast_prev and fast > fast_ref
        pulled_back_long = low <= fast and close >= med
        not_stretched_long = (close - med) <= (atr * MAX_STRETCH_FROM_MED_ATR)
        bull_candle = close > open_price and close > close_prev
        if (
            slope_delta >= min_slope
            and fast_rising
            and has_spread
            and fast > med > slow
            and pulled_back_long
            and not_stretched_long
            and bull_candle
        ):
            _TRADES_TODAY_BY_EPIC[day_key] = _TRADES_TODAY_BY_EPIC.get(day_key, 0) + 1
            return OpenPositionRecommendation(
                direction=TradeDirection.BUY,
                stop_distance=stop_distance,
                reasoning=(
                    f"Long: EMA {SLOW_PERIOD} rising (+{slope_delta:.2f}), EMA {FAST_PERIOD} rising, "
                    f"{FAST_PERIOD}>{MEDIUM_PERIOD}>{SLOW_PERIOD}, pullback confirmed."
                ),
            )

        # Bearish entry: mirror conditions for downtrending slow EMA, falling fast EMA,
        # stacked bearish EMAs, bounce into fast EMA rejecting <= medium EMA, and bearish close.
        fast_falling = fast < fast_prev and fast < fast_ref
        pulled_back_short = high >= fast and close <= med
        not_stretched_short = (med - close) <= (atr * MAX_STRETCH_FROM_MED_ATR)
        bear_candle = close < open_price and close < close_prev
        if (
            -slope_delta >= min_slope
            and fast_falling
            and has_spread
            and fast < med < slow
            and pulled_back_short
            and not_stretched_short
            and bear_candle
        ):
            _TRADES_TODAY_BY_EPIC[day_key] = _TRADES_TODAY_BY_EPIC.get(day_key, 0) + 1
            return OpenPositionRecommendation(
                direction=TradeDirection.SELL,
                stop_distance=stop_distance,
                reasoning=(
                    f"Short: EMA {SLOW_PERIOD} falling ({slope_delta:.2f}), EMA {FAST_PERIOD} falling, "
                    f"{FAST_PERIOD}<{MEDIUM_PERIOD}<{SLOW_PERIOD}, bounce confirmed."
                ),
            )

        return OpenPositionRecommendation(
            direction=TradeDirection.NONE,
            reasoning="No clean 3-EMA pullback setup.",
        )


class EmaMomentumPullbackCloseStrategy(CloseStrategy):
    """Exits open positions on ATR trailing giveback or medium/slow EMA trend-structure breaks."""

    def __init__(
            self,
            market_data_repository: MarketDataRepository,
            config: dict
    ):
        self.market_data_repository = market_data_repository
        self.config = config
        self.backtest_datetime = None

    def evaluate(
            self,
            now: datetime,
            config: dict,
            open_position: dict,
            open_trade: Trade
    ) -> CloseDecision:
        market_data = self.market_data_repository.get_latest_market_data(open_trade.epic, 1, now)
        candles = trading_utils.avg_bid_offer(market_data)
        series = _ema_series(candles)
        close = _finite(candles["close"].iloc[-1])
        previous_close = _finite(candles["close"].iloc[-2]) if len(candles) > 1 else None

        fast_prev, fast = series[FAST_PERIOD][-2], series[FAST_PERIOD][-1]
        med_prev, med = series[MEDIUM_PERIOD][-2], series[MEDIUM_PERIOD][-1]
        slow_prev, slow = series[SLOW_PERIOD][-2], series[SLOW_PERIOD][-1]

        trade_key = _trade_key(open_trade, open_position)
        # Support multiple field names across Trade objects and broker/backtest position dicts.
        entry_price = _finite(
            getattr(open_trade, "open_level", None)
            or getattr(open_trade, "entry_price", None)
            or open_position.get("level")
            or open_position.get("openLevel")
        )
        atr = _latest_atr(candles) or MIN_STOP_DISTANCE
        trail_start = atr * TRAIL_START_ATR
        trail_giveback = atr * TRAIL_PULLBACK_ATR

        is_long = open_trade.direction in (TradeDirection.BUY, "BUY")
        is_short = open_trade.direction in (TradeDirection.SELL, "SELL")

        if is_long:
            # Track peak favorable excursion and exit if price pulls back by `trail_giveback`
            # once the trade has reached `trail_start`.
            if entry_price is not None:
                favorable = max(0.0, close - entry_price)
                peak = max(_PEAK_FAVORABLE_BY_TRADE.get(trade_key, 0.0), favorable)
                _PEAK_FAVORABLE_BY_TRADE[trade_key] = peak
                if peak >= trail_start and (peak - favorable) >= trail_giveback:
                    _PEAK_FAVORABLE_BY_TRADE.pop(trade_key, None)
                    _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
                    return CloseDecision(
                        should_close=True,
                        reasoning=f"Trailing exit long: peak +{peak:.2f}, current +{favorable:.2f}.",
                    )

            # Structural exit: fast EMA crosses below medium EMA with close below medium,
            # or price closes below slow EMA after previously closing at/above it.
            if (
                (fast_prev >= med_prev and fast < med and close < med)
                or (previous_close >= slow_prev and close < slow)
            ):
                _PEAK_FAVORABLE_BY_TRADE.pop(trade_key, None)
                _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
                return CloseDecision(
                    should_close=True,
                    reasoning=f"Close long: trend structure broken below EMA {MEDIUM_PERIOD}/{SLOW_PERIOD}.",
                )

        if is_short:
            # Mirror trailing-profit ratchet for short positions.
            if entry_price is not None:
                favorable = max(0.0, entry_price - close)
                peak = max(_PEAK_FAVORABLE_BY_TRADE.get(trade_key, 0.0), favorable)
                _PEAK_FAVORABLE_BY_TRADE[trade_key] = peak
                if peak >= trail_start and (peak - favorable) >= trail_giveback:
                    _PEAK_FAVORABLE_BY_TRADE.pop(trade_key, None)
                    _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
                    return CloseDecision(
                        should_close=True,
                        reasoning=f"Trailing exit short: peak +{peak:.2f}, current +{favorable:.2f}.",
                    )

            # Structural exit for shorts: fast EMA crosses above medium EMA with close above medium,
            # or price closes above slow EMA after previously closing at/below it.
            if (
                (fast_prev <= med_prev and fast > med and close > med)
                or (previous_close <= slow_prev and close > slow)
            ):
                _PEAK_FAVORABLE_BY_TRADE.pop(trade_key, None)
                _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
                return CloseDecision(
                    should_close=True,
                    reasoning=f"Close short: trend structure broken above EMA {MEDIUM_PERIOD}/{SLOW_PERIOD}.",
                )

        return CloseDecision(should_close=False, reasoning="Holding position.")


def _trade_key(open_trade: Trade, open_position: dict) -> str:
    """Resolve a stable per-trade key for tracking peak favorable excursion."""
    deal_id = (
        getattr(open_trade, "deal_id", None)
        or getattr(open_trade, "id", None)
        or open_position.get("dealId")
        or open_position.get("id")
    )
    return str(deal_id) if deal_id is not None else f"{open_trade.epic}:{open_trade.direction}"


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