import math
from datetime import datetime, timedelta

from ai_data_downloader.market_data.market_data_repository import MarketDataRepository
from ai_trader.openai.openai_client import CloseDecision, OpenPositionRecommendation
from ai_trader.trade.trade import Trade, TradeDirection
from ai_trader.trading_strategy.strategy import CloseStrategy, OpenStrategy
from ai_trader.trading_utils import trading_indicators, trading_utils

FAST_PERIOD = 10
MEDIUM_PERIOD = 30
SLOW_PERIOD = 90
SLOPE_LOOKBACK = 20
ATR_PERIOD = 14
ADX_PERIOD = 14
MIN_ADX = 20.0
MIN_SLOPE_ATR_RATIO = 0.75
MIN_SLOPE_PCT = 0.0008
MIN_EMA_SPREAD_ATR_RATIO = 0.35
ATR_STOP_MULTIPLIER = 1.5
MIN_STOP_DISTANCE = 0.25
COOLDOWN_MINUTES = 15

_LAST_CLOSE_BY_EPIC: dict[str, datetime] = {}


class MovingAverageOpenStrategy(OpenStrategy):
    def __init__(
            self,
            market_data_repository: MarketDataRepository,
            config: dict
    ):
        self.market_data_repository = market_data_repository
        self.config = config
        self.backtest_datetime = None

    def evaluate(self, now: datetime, epic: str) -> OpenPositionRecommendation:
        last_close = _LAST_CLOSE_BY_EPIC.get(epic)
        if last_close is not None and (now - last_close) < timedelta(minutes=COOLDOWN_MINUTES):
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning="Cooldown active after recent trade close.",
            )

        market_data = self.market_data_repository.get_latest_market_data(epic, 1, now)
        if market_data.empty:
            return OpenPositionRecommendation(direction=TradeDirection.NONE, reasoning="No market data.")

        candles = trading_utils.avg_bid_offer(market_data)
        if len(candles) < SLOW_PERIOD + SLOPE_LOOKBACK:
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning="Insufficient candle history for 3-EMA trend evaluation.",
            )

        series = _ema_series(candles)
        if series is None:
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning="EMA values unavailable.",
            )

        fast_prev, fast = series[FAST_PERIOD][-2], series[FAST_PERIOD][-1]
        med_prev, med = series[MEDIUM_PERIOD][-2], series[MEDIUM_PERIOD][-1]
        slow_slope_ref = series[SLOW_PERIOD][-1 - SLOPE_LOOKBACK]
        slow_prev, slow = series[SLOW_PERIOD][-2], series[SLOW_PERIOD][-1]

        close_prev = _finite(candles["close"].iloc[-2])
        close = _finite(candles["close"].iloc[-1])
        if close is None or close_prev is None or slow == 0:
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning="Latest close or slow EMA is unavailable.",
            )

        atr = _latest_atr(candles)
        slope_delta = slow - slow_slope_ref
        min_slope = max(
            abs(slow) * MIN_SLOPE_PCT,
            (atr * MIN_SLOPE_ATR_RATIO) if atr is not None else 0.0,
        )
        min_spread = (atr * MIN_EMA_SPREAD_ATR_RATIO) if atr is not None else 0.0
        has_min_spread = abs(fast - med) >= min_spread

        if not _has_trend_strength(candles):
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning="Trend strength below threshold (chop/range filter).",
            )

        stop_distance = _compute_stop_distance(candles, close, med, atr)

        # Bullish: clear rising EMA 90, non-trivial EMA separation, 10 > 30 > 90, and reclaim/cross
        slow_rising = slope_delta >= min_slope and slow >= slow_prev
        bull_cross = fast_prev <= med_prev and fast > med
        bull_reclaim = close_prev <= fast_prev and close > fast
        if slow_rising and has_min_spread and fast > med > slow and close > fast and (bull_cross or bull_reclaim):
            return OpenPositionRecommendation(
                direction=TradeDirection.BUY,
                stop_distance=stop_distance,
                reasoning=(
                    f"Long: EMA {SLOW_PERIOD} rising cleanly, {FAST_PERIOD}>{MEDIUM_PERIOD}>{SLOW_PERIOD} "
                    f"aligned, and price above EMA {FAST_PERIOD}."
                ),
            )

        # Bearish: clear falling EMA 90, non-trivial EMA separation, 10 < 30 < 90, and break/cross
        slow_falling = -slope_delta >= min_slope and slow <= slow_prev
        bear_cross = fast_prev >= med_prev and fast < med
        bear_break = close_prev >= fast_prev and close < fast
        if slow_falling and has_min_spread and fast < med < slow and close < fast and (bear_cross or bear_break):
            return OpenPositionRecommendation(
                direction=TradeDirection.SELL,
                stop_distance=stop_distance,
                reasoning=(
                    f"Short: EMA {SLOW_PERIOD} falling cleanly, {FAST_PERIOD}<{MEDIUM_PERIOD}<{SLOW_PERIOD} "
                    f"aligned, and price below EMA {FAST_PERIOD}."
                ),
            )

        return OpenPositionRecommendation(
            direction=TradeDirection.NONE,
            reasoning="No confirmed 3-EMA trend setup.",
        )


class MovingAverageCloseStrategy(CloseStrategy):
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
        if market_data.empty:
            return CloseDecision(should_close=False, reasoning="No market data.")

        candles = trading_utils.avg_bid_offer(market_data)
        series = _ema_series(candles)
        close = _finite(candles["close"].iloc[-1])
        previous_close = _finite(candles["close"].iloc[-2]) if len(candles) > 1 else None
        if series is None or close is None or previous_close is None:
            return CloseDecision(should_close=False, reasoning="EMA values unavailable.")

        fast_prev, fast = series[FAST_PERIOD][-2], series[FAST_PERIOD][-1]
        med_prev, med = series[MEDIUM_PERIOD][-2], series[MEDIUM_PERIOD][-1]
        slow_prev, slow = series[SLOW_PERIOD][-2], series[SLOW_PERIOD][-1]

        trend_broken_long = (
            (previous_close >= slow_prev and close < slow)
            or (fast_prev >= med_prev and fast < med and close < med)
        )
        if open_trade.direction in (TradeDirection.BUY, "BUY") and trend_broken_long:
            _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
            return CloseDecision(
                should_close=True,
                reasoning=f"Close long: price crossed EMA {SLOW_PERIOD} or momentum rolled over below EMA {MEDIUM_PERIOD}.",
            )

        trend_broken_short = (
            (previous_close <= slow_prev and close > slow)
            or (fast_prev <= med_prev and fast > med and close > med)
        )
        if open_trade.direction in (TradeDirection.SELL, "SELL") and trend_broken_short:
            _LAST_CLOSE_BY_EPIC[open_trade.epic] = now
            return CloseDecision(
                should_close=True,
                reasoning=f"Close short: price crossed EMA {SLOW_PERIOD} or momentum flipped above EMA {MEDIUM_PERIOD}.",
            )

        return CloseDecision(should_close=False, reasoning="Trend structure remains intact.")


def _ema_series(candles) -> dict[int, list[float]] | None:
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


def _has_trend_strength(candles) -> bool:
    adx_fn = getattr(trading_indicators, "adx", None) or getattr(
        trading_indicators, "average_directional_index", None
    )
    if callable(adx_fn) and len(candles) >= ADX_PERIOD * 2:
        try:
            adx_vals = adx_fn(candles, ADX_PERIOD, 1)
            adx = _finite(adx_vals[-1]) if len(adx_vals) > 0 else None
            if adx is not None:
                return adx >= MIN_ADX
        except Exception:
            pass
    return True


def _compute_stop_distance(candles, close: float, medium: float, atr: float | None) -> float:
    if atr is not None and atr > 0:
        return max(atr * ATR_STOP_MULTIPLIER, abs(close - medium) * 0.5, MIN_STOP_DISTANCE)
    return max(abs(close - medium), MIN_STOP_DISTANCE)


def _finite(value) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None