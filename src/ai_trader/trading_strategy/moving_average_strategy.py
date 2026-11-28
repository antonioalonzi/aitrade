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
FAST_SLOPE_LOOKBACK = 3
ATR_PERIOD = 14

MIN_SLOPE_ATR = 1.1
MIN_SPREAD_ATR = 0.35
MAX_STRETCH_FROM_MED_ATR = 2.0
ATR_STOP_MULTIPLIER = 1.25
MIN_STOP_DISTANCE = 3.0
TRAIL_START_ATR = 2.0
TRAIL_PULLBACK_ATR = 1.25
COOLDOWN_MINUTES = 25
MAX_TRADES_PER_DAY = 3

_PEAK_FAVORABLE_BY_TRADE: dict[str, float] = {}
_LAST_CLOSE_BY_EPIC: dict[str, datetime] = {}
_TRADES_TODAY_BY_EPIC: dict[tuple[str, str], int] = {}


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
        day_key = (epic, now.strftime("%Y-%m-%d"))
        if _TRADES_TODAY_BY_EPIC.get(day_key, 0) >= MAX_TRADES_PER_DAY:
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning=f"Daily trade cap ({MAX_TRADES_PER_DAY}) reached.",
            )

        last_close = _LAST_CLOSE_BY_EPIC.get(epic)
        if last_close is not None and (now - last_close) < timedelta(minutes=COOLDOWN_MINUTES):
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning="Cooldown active after recent trade.",
            )

        market_data = self.market_data_repository.get_latest_market_data(epic, 1, now)
        if market_data.empty:
            return OpenPositionRecommendation(direction=TradeDirection.NONE, reasoning="No market data.")

        candles = trading_utils.avg_bid_offer(market_data)
        min_history = max(SLOW_PERIOD + SLOPE_LOOKBACK, FAST_PERIOD + FAST_SLOPE_LOOKBACK) + 1
        if len(candles) < min_history:
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning="Insufficient candle history.",
            )

        series = _ema_series(candles)
        if series is None:
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning="EMA values unavailable.",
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
        if close is None or close_prev is None or open_price is None or low is None or high is None:
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning="Candle prices unavailable.",
            )

        atr = _latest_atr(candles)
        if atr is None or atr <= 0:
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning="ATR unavailable.",
            )

        slope_delta = slow - slow_ref
        min_slope = atr * MIN_SLOPE_ATR
        has_spread = abs(fast - med) >= (atr * MIN_SPREAD_ATR)
        stop_distance = max(atr * ATR_STOP_MULTIPLIER, MIN_STOP_DISTANCE)

        # Bullish: EMA 90 rising, fast EMA turning/pushing up (not falling), stacked EMAs, pullback & bounce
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

        # Bearish: EMA 90 falling, fast EMA turning/pushing down (not rising), stacked EMAs, bounce & rejection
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

        trade_key = _trade_key(open_trade, open_position)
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
    deal_id = (
        getattr(open_trade, "deal_id", None)
        or getattr(open_trade, "id", None)
        or open_position.get("dealId")
        or open_position.get("id")
    )
    return str(deal_id) if deal_id is not None else f"{open_trade.epic}:{open_trade.direction}"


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


def _finite(value) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None