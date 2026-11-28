import math
from datetime import datetime

from ai_data_downloader.market_data.market_data_repository import MarketDataRepository
from ai_trader.openai.openai_client import CloseDecision, OpenPositionRecommendation
from ai_trader.trade.trade import Trade, TradeDirection
from ai_trader.trading_strategy.strategy import CloseStrategy, OpenStrategy
from ai_trader.trading_utils import trading_indicators, trading_utils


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
        market_data = self.market_data_repository.get_latest_market_data(epic, 1, now)
        if market_data.empty:
            return OpenPositionRecommendation(direction=TradeDirection.NONE, reasoning="No market data.")

        candles = trading_utils.avg_bid_offer(market_data)
        emas = _ema_values(candles)
        if emas is None or len(candles) < 2:
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning="EMA values unavailable.",
            )

        fast_previous, fast = emas[10]
        medium_previous, medium = emas[30]
        _, slow = emas[90]
        close = _finite(candles["close"].iloc[-1])
        if close is None:
            return OpenPositionRecommendation(
                direction=TradeDirection.NONE,
                reasoning="Latest close is unavailable.",
            )

        if fast_previous <= medium_previous and fast > medium and medium > slow and close > medium:
            return OpenPositionRecommendation(
                direction=TradeDirection.BUY,
                stop_distance=max(close - medium, 0.1),
                reasoning="Long: EMA 10 crossed above EMA 30, EMA 30 is above EMA 90, and price is above EMA 30.",
            )

        if fast_previous >= medium_previous and fast < medium and medium < slow and close < medium:
            return OpenPositionRecommendation(
                direction=TradeDirection.SELL,
                stop_distance=max(medium - close, 0.1),
                reasoning="Short: EMA 10 crossed below EMA 30, EMA 30 is below EMA 90, and price is below EMA 30.",
            )

        return OpenPositionRecommendation(
            direction=TradeDirection.NONE,
            reasoning="No aligned EMA trend.",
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
        emas = _ema_values(candles)
        close = _finite(candles["close"].iloc[-1])
        previous_close = _finite(candles["close"].iloc[-2]) if len(candles) > 1 else None
        if emas is None or close is None or previous_close is None:
            return CloseDecision(should_close=False, reasoning="EMA values unavailable.")

        fast_previous, fast = emas[10]
        medium_previous, medium = emas[30]
        slow_previous, slow = emas[90]
        if open_trade.direction in (TradeDirection.BUY, "BUY") and (
            (fast_previous >= medium_previous and fast < medium)
            or (previous_close >= slow_previous and close < slow)
        ):
            return CloseDecision(
                should_close=True,
                reasoning="Close long: EMA 10 crossed below EMA 30 or price crossed below EMA 90.",
            )
        if open_trade.direction in (TradeDirection.SELL, "SELL") and (
            (fast_previous <= medium_previous and fast > medium)
            or (previous_close <= slow_previous and close > slow)
        ):
            return CloseDecision(
                should_close=True,
                reasoning="Close short: EMA 10 crossed above EMA 30 or price crossed above EMA 90.",
            )

        return CloseDecision(should_close=False, reasoning="EMA exit conditions are not met.")


def _ema_values(candles) -> dict[int, tuple[float, float]] | None:
    if len(candles) < 2:
        return None

    values = {}
    for period in (10, 30, 90):
        ema_values = trading_indicators.window_exponential_average(candles, period, 2)
        if len(ema_values) < 2:
            return None
        previous = _finite(ema_values[-2])
        latest = _finite(ema_values[-1])
        if previous is None or latest is None:
            return None
        values[period] = (previous, latest)
    return values


def _finite(value) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None
