from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel

from ai_trader.trade.trade import Trade


class OpenStrategy(ABC):
    @abstractmethod
    def evaluate(self, now: datetime, epic: str) -> OpenDecision:
        raise NotImplementedError


class CloseStrategy(ABC):
    @abstractmethod
    def evaluate(self, now: datetime, config: dict, open_position: dict[str, Any], open_trade: Trade) -> CloseDecision:
        raise NotImplementedError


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
