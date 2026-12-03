from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from enum import Enum
from typing import Any

import pandas as pd
from pydantic import BaseModel

from ai_trader.trade.trade import Trade


class OpenStrategy(ABC):
    @abstractmethod
    def evaluate(self, market_data: pd.DataFrame, epic: str) -> OpenDecision:
        raise NotImplementedError


class CloseStrategy(ABC):
    @abstractmethod
    def evaluate(
            self,
            market_data: pd.DataFrame,
            open_position: dict[str, Any],
            open_trade: Trade
    ) -> CloseDecision:
        raise NotImplementedError


def market_data_datetime(market_data: pd.DataFrame) -> datetime:
    if market_data.empty or "datetime" not in market_data.columns:
        raise ValueError("Market data must contain at least one candle with a datetime.")
    return pd.to_datetime(market_data.iloc[-1]["datetime"], utc=True).to_pydatetime()


class OpenDecision(BaseModel):
    reasoning: str | None
    direction: TradeDirection


class CloseDecision(BaseModel):
    reasoning: str
    should_close: bool


class TradeDirection(str, Enum):
    NONE = "NONE"
    BUY = "BUY"
    SELL = "SELL"
