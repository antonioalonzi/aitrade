import logging
import os
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from ai_data_downloader.market_data.market_data_repository import MarketDataRepository
from ai_trader.openai.openai_client import OpenAIClient
from ai_trader.trade.trade_repository import TradeRepository
from ai_trader.trader.trader import Trader
from ai_trader.trading_strategy.ai_strategy import AiOpenStrategy, AiCloseStrategy
from ai_trader.trading_strategy.ema_momentum_pullback_strategy import (
    EmaMomentumPullbackCloseStrategy,
    EmaMomentumPullbackOpenStrategy,
)
from ai_trader.trading_utils.market_times import is_epic_open

logger = logging.getLogger(__name__)


@pytest.mark.skipif(os.getenv("CI") == "true", reason="Skipping test in CI/GitHub Actions")
def test_trading_engine(
    back_testing_trade_repository: TradeRepository,
    real_market_data_repository: MarketDataRepository,
):
    # given
    epic = "IX.D.SPTRD.DAILY.IP"
    from_dt = datetime.fromisoformat("2026-10-14T08:00:05+00")
    to_dt = datetime.fromisoformat("2026-11-26T21:40:05+00")
    # Other test windows:
    # from_dt, to_dt = datetime.fromisoformat("2026-11-23T08:00:05+00"), datetime.fromisoformat("2026-11-23T21:30:05+00")
    # from_dt, to_dt = datetime.fromisoformat("2026-11-24T14:30:05+00"), datetime.fromisoformat("2026-11-24T21:30:05+00")
    # from_dt, to_dt = datetime.fromisoformat("2026-11-25T14:30:05+00"), datetime.fromisoformat("2026-11-25T21:30:05+00")

    assert to_dt >= from_dt, "`to_dt` must be greater than or equal to `from_dt`"
    total_minutes = int((to_dt - from_dt).total_seconds() // 60)

    ig_trading_client = MagicMock()
    ig_trading_client.fetch_account_balance.return_value = 3_000

    trader_config = {
        "epics": [epic],
        "leverage": 1.2,
        "evaluate_enter_the_market_interval_in_minutes": 1,
        "evaluate_exit_the_market_interval_in_minutes": 1,
        "trade_minimum_length_in_minutes": 4,
    }

    # openai_engine = OpenAIClient('http://server:9402', 'qwen3.6:27b', None, 16384, 0.1, 240)
    # open_strategy_bean = AiOpenStrategy(openai_engine, real_market_data_repository, trader_config)
    # close_strategy_bean = AiCloseStrategy(openai_engine, real_market_data_repository, trader_config)

    # open_strategy_bean = IndicatorOpenStrategy(real_market_data_repository, trader_config)
    # close_strategy_bean = IndicatorCloseStrategy(real_market_data_repository, trader_config)

    open_strategy_bean = EmaMomentumPullbackOpenStrategy(real_market_data_repository, trader_config)
    close_strategy_bean = EmaMomentumPullbackCloseStrategy(real_market_data_repository, trader_config)

    trader = Trader(
        open_strategy_bean,
        close_strategy_bean,
        ig_trading_client,
        back_testing_trade_repository,
        real_market_data_repository,
        trader_config,
    )

    current_dt = from_dt
    trader.backtest_datetime = current_dt
    real_market_data_repository.backtest_datetime = current_dt

    next_deal_id = 1

    def mock_open_position(epic_arg, direction, size, stop_distance, limit_distance):
        nonlocal next_deal_id
        snap_dt = trader.backtest_datetime
        market_data = real_market_data_repository.get_latest_market_data(epic_arg, 1, snap_dt).iloc[-1]
        level = market_data["ask_close"] if direction == "BUY" else market_data["bid_close"]
        deal_id = f"DEAL_{next_deal_id:03d}"
        next_deal_id += 1
        return {
            "dealId": deal_id,
            "level": float(level),
            "createdDate": snap_dt.strftime("%Y-%m-%dT%H:%M:%S"),
        }

    def mock_close_position(deal_id, direction, epic_arg, size):
        snap_dt = trader.backtest_datetime
        open_trade = back_testing_trade_repository.get_trade_by_id(deal_id)
        market_data = real_market_data_repository.get_latest_market_data(epic_arg, 1, snap_dt).iloc[-1]
        if open_trade.direction == "BUY":
            level = market_data["bid_close"]
            diff = level - open_trade.open_price
        else:
            level = market_data["ask_close"]
            diff = open_trade.open_price - level
        ig_trading_client.fetch_account_balance.return_value += diff * size
        return {
            "level": float(level),
            "profit": diff * size,
        }

    ig_trading_client.open_position.side_effect = mock_open_position
    ig_trading_client.close_position.side_effect = mock_close_position

    # when
    open_position = None
    while current_dt < to_dt:
        current_dt += timedelta(minutes=1)
        real_market_data_repository.backtest_datetime = current_dt
        trader.backtest_datetime = current_dt

        if not is_epic_open(epic, current_dt):
            continue

        logger.info(f"backtest_datetime: {current_dt}")
        trader._execute_trade_decision(open_position)

        trades = back_testing_trade_repository.get_all_trades()
        active_trades = [trade for trade in trades if trade.closed_at is None]
        open_position = None
        if active_trades:
            trade = active_trades[0]
            open_position = {
                "epic": trade.epic,
                "dealId": trade.id,
                "direction": trade.direction,
                "size": trade.size,
                "level": trade.open_price,
                "createdDate": trade.opened_at.strftime("%Y-%m-%dT%H:%M:%S"),
            }
