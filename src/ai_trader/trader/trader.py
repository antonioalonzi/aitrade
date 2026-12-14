import os
from datetime import datetime, timezone, timedelta
import random
import time
import logging
import pandas as pd

from ai_data_downloader.market_data.market_data_repository import MarketDataRepository
from ai_trader.trade.trade import Trade
from ai_trader.trade.trade_repository import TradeRepository
from ai_trader.trading_strategy.strategy import (
    CloseDecision,
    CloseStrategy,
    OpenDecision,
    OpenStrategy,
    TradeDirection,
)
from ai_trader.trading_platform.ig_trading_client import IGTradingClient
from ai_trader.trading_utils.market_times import only_open_epics, is_epic_open

logger = logging.getLogger(__name__)

class Trader:
    def __init__(
            self,
            ai_open_strategy: OpenStrategy,
            ai_close_strategy: CloseStrategy,
            ig_trading_client: IGTradingClient,
            trade_repository: TradeRepository,
            market_data_repository: MarketDataRepository,
            config: dict
    ):
        self.ai_open_strategy = ai_open_strategy
        self.ai_close_strategy = ai_close_strategy
        self.ig_trading_client = ig_trading_client
        self.trade_repository = trade_repository
        self.market_data_repository = market_data_repository
        self.config = config
        self.backtest_datetime = None
        self.ig_consecutive_connection_failures = 0

    def run(self):
        if not self._connect_if_required():
            return

        open_position = self.ig_trading_client.get_first_open_position()

        # wait few secs to make sure the data has been downloaded for this minute
        time.sleep(1)

        self._execute_trade_decision(open_position)


    def _execute_trade_decision(self, open_position):
        if open_position:
            if self._now().minute % self.config['evaluate_exit_the_market_interval_in_minutes'] > 0:
                return

            logger.info(f"Evaluating exit for open position: {open_position['dealId']}, {open_position['epic']}")

            last_ticks = self.market_data_repository.get_last_ticks(self.config['epics'])
            tradable_epics = self._get_tradable_epics('close', last_ticks)

            if open_position['epic'] in tradable_epics:
                open_trade = self.trade_repository.get_trade_by_id(open_position['dealId'])
                if open_trade:
                    if not is_epic_open(open_position['epic'], self._now() + timedelta(minutes=5)):
                        logger.info(f"5 minutes before end of market and position {open_position['dealId']} is still open. Forcing a close.")
                        close_recommendation = CloseDecision(should_close=True, reasoning='5 minutes before end of market and position is still open. Forcing a close.')

                    elif (self._now() - open_trade.opened_at) < timedelta(minutes=self.config['trade_minimum_length_in_minutes']):
                        close_recommendation = CloseDecision(should_close=False, reasoning=f'Trade has been open for less than {self.config['trade_minimum_length_in_minutes']} minutes.')

                    else:
                        market_data = self.market_data_repository.get_latest_market_data(
                            open_position['epic'], 1, self._now()
                        )
                        close_recommendation = self.ai_close_strategy.evaluate(
                            market_data, open_position, open_trade
                        )
                        logger.info(f"CloseRecommendation for {open_position['epic']}: {close_recommendation}")

                    if close_recommendation.should_close:
                        self._exit_the_market(open_position, close_recommendation.reasoning or '-')

        else:
            if self._now().minute % self.config['evaluate_enter_the_market_interval_in_minutes'] > 0:
                return

            logger.info(f"Evaluating entering the market for epics: {self.config['epics']}")

            last_ticks = self.market_data_repository.get_last_ticks(self.config['epics'])
            tradable_epics = self._get_tradable_epics('open', last_ticks)
            trading_recommendations = []

            for epic in tradable_epics:
                market_data = self.market_data_repository.get_latest_market_data(epic, 1, self._now())
                trading_recommendation = self.ai_open_strategy.evaluate(market_data, epic)
                logger.info(f"OpenRecommendation for {epic}: {trading_recommendation}")
                if trading_recommendation and trading_recommendation.direction != TradeDirection.NONE:
                    trading_recommendations.append({"epic": epic, "recommendation": trading_recommendation})

            if trading_recommendations:
                selected_recommendation = random.choice(trading_recommendations)
                self._enter_the_market(
                    selected_recommendation['epic'],
                    selected_recommendation['recommendation'],
                    last_ticks
                )


    def _connect_if_required(self):
        if not self.ig_trading_client.is_connected():
            try:
                self.ig_trading_client.connect()
                logger.info("IG client connected successfully.")
                self.ig_consecutive_connection_failures = 0

            except Exception as e:
                logger.error(f"Could not connect to IG: {str(e)}")
                self.ig_consecutive_connection_failures += 1
                if self.ig_consecutive_connection_failures > 3:
                    logger.error("Failed to connect to IG 3 times in a row. Exiting.")
                    os._exit(1)
                return False

        return True

    def _get_tradable_epics(self, trade_type: str, last_ticks) -> list:
        oldest_allowed_time = self._now() - timedelta(minutes=5)
        tradable_epics = []

        for epic in self.config['epics']:
            epic_str = str(epic)
            epic_row = last_ticks[last_ticks['epic'].astype(str) == epic_str]
            
            if epic_row.empty:
                logger.info(f"Epic {epic_str} excluded: No tick data found.")
                continue
                
            row = epic_row.iloc[0]
            
            tick_time = pd.to_datetime(row['datetime'], utc=True)
            if tick_time < oldest_allowed_time:
                logger.warning(f"Epic {epic_str} excluded: Last tick is stale ({row['datetime']}).")
                continue
            
            if row['market_state'] not in ['DEAL']:
                # logger.info(f"Epic {epic_str} excluded: Market state is '{row['market_state']}' (required: 'DEAL').")
                continue
                
            tradable_epics.append(epic_str)

        now = self._now()
        open_now = only_open_epics(tradable_epics, now)
        # for epic in set(tradable_epics) - set(open_now):
            # logger.info(f"Epic {epic} excluded: Market is closed right now.")
        tradable_epics = open_now

        if trade_type == 'close':
            return tradable_epics

        else:
            # do not trade the last 30 minutes
            future_time = now + timedelta(minutes=30)
            tradable_epics = only_open_epics(tradable_epics, future_time)

            # do not trade the first 10 minutes
            past_time = now - timedelta(minutes=10)
            tradable_epics = only_open_epics(tradable_epics, past_time)

            return tradable_epics


    def _enter_the_market(self, epic: str, recommendation: OpenDecision, last_ticks):
        balance = self.ig_trading_client.fetch_account_balance()
        logger.info(f"Available Balance is: {balance}")

        epic_row = last_ticks[last_ticks['epic'].astype(str) == epic]
        current_price = (epic_row.iloc[0]['bid_close'] + epic_row.iloc[0]['ask_close']) / 2
        stop_distance = current_price * 0.05
        limit_distance = current_price * 0.10
        size = round((balance * self.config['leverage']) / current_price, 2)
        amount = current_price * size
        logger.info(f"enter_the_market calculated: current_price={current_price}, stop_distance={stop_distance}, limit_distance={limit_distance}, size={size}, amount={amount}")

        response = self.ig_trading_client.open_position(epic, recommendation.direction, size, stop_distance, limit_distance)
        logger.info(f"Opened position: {response}")
        trade = Trade(id=response.get('dealId'), epic=epic, amount=amount, direction=recommendation.direction, size=size,
                      opened_at=self._now(), open_price=response.get('level'), open_comment=recommendation.reasoning or '', balance_at_opening=balance)
        self.trade_repository.insert_trade(trade)

    def _exit_the_market(self, position, comment: str):
        close_direction = TradeDirection.SELL if position['direction'] == TradeDirection.BUY else TradeDirection.BUY
        response = self.ig_trading_client.close_position(position['dealId'], close_direction, position['epic'], position['size'])
        logger.info(f"Closed position: {response}")

        self.trade_repository.close_trade(position['dealId'], self._now(), response['level'], response['profit'], comment)

    def _now(self) -> datetime:
        return self.backtest_datetime or datetime.now(timezone.utc)
