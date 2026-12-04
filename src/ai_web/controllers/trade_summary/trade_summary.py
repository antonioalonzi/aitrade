import json
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

class TradeSummaryType(str, Enum):
    DAILY = "%Y-%m-%d"
    WEEKLY = "%Y-%W"
    MONTHLY = "%Y-%m"

@dataclass
class TradeSummary:
    timeframe: str
    total_trades: int
    epics_breakdown: dict
    net_pnl: float
    net_pnl_perc: float
    avg_pnl: float
    balance_at_opening: float

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> TradeSummary:
        epics_breakdown = json.loads(row["epics_breakdown"]) if row["epics_breakdown"] else {}
        for epic_summary in epics_breakdown.values():
            epic_summary["pnl"] = round(epic_summary["pnl"], 2)

        return cls(
            timeframe=row["timeframe"],
            total_trades=row["total_trades"],
            epics_breakdown=epics_breakdown,
            net_pnl=round(row["net_pnl"], 2),
            net_pnl_perc=round(row["net_pnl"] / row["balance_at_opening"] * 100, 2),
            avg_pnl=round(row["avg_pnl"], 2),
            balance_at_opening=row["balance_at_opening"],
        )
