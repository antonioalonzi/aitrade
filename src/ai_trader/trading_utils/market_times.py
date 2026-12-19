from datetime import date, time, datetime
from zoneinfo import ZoneInfo

EPIC_MARKET = {
    # US
    "IX.D.DOW.DAILY.IP": "US",
    "IX.D.NASDAQ.CASH.IP": "US",
    "UD.D.SOXXUS.DAILY.IP": "US",
    "IX.D.SPTRD.DAILY.IP": "US",
    # UK
    "IX.D.FTSE.DAILY.IP": "UK",
    # DE
    "IX.D.DAX.DAILY.IP": "DE",
}

MARKET_TIMES = {
    "US": {
        "timeZone": ZoneInfo("America/New_York"),
        "open": time(9, 30),
        "close": time(16, 0)
    },
    "UK": {
        "timeZone": ZoneInfo("Europe/London"),
        "open": time(8, 0),
        "close": time(16, 30)
    },
    "DE": {
        "timeZone": ZoneInfo("Europe/Berlin"),
        "open": time(9, 0),
        "close": time(17, 30)
    },
}

MARKET_HOLIDAYS = {
    "US": (frozenset({
        date(2026, 4, 3),
        date(2026, 7, 3),
        date(2026, 9, 7),
        date(2026, 11, 26),
        date(2026, 12, 24),
        date(2026, 12, 25),
        date(2026, 12, 28),
        date(2026, 12, 31),
        date(2027, 1, 1),
        date(2027, 1, 18),
        date(2027, 2, 15),
        date(2027, 3, 26),
        date(2027, 5, 31),
        date(2027, 6, 18),
        date(2027, 7, 5),
        date(2027, 9, 6),
        date(2027, 11, 25),
        date(2027, 12, 24),
    })),
    "UK": (frozenset({
        date(2026, 1, 1),
        date(2026, 4, 3),
        date(2026, 4, 6),
        date(2026, 8, 31),
        date(2026, 12, 24),
        date(2026, 12, 25),
        date(2026, 12, 28),
        date(2026, 12, 31),
        date(2027, 1, 1),
        date(2027, 3, 26),
        date(2027, 3, 29),
        date(2027, 5, 3),
        date(2027, 5, 31),
        date(2027, 8, 30),
        date(2027, 12, 27),
        date(2027, 12, 28),
    })),
}

def is_epic_open(epic_id: str, utc_datetime: datetime) -> bool:
    market_code = EPIC_MARKET.get(epic_id, 'US')

    market_info = MARKET_TIMES[market_code]
    tz = market_info["timeZone"]
    open_time = market_info["open"]
    close_time = market_info["close"]

    local_dt = utc_datetime.astimezone(tz)

    if local_dt.weekday() >= 5:
        return False

    if local_dt.date() in MARKET_HOLIDAYS.get(market_code, frozenset()):
        return False

    current_time = local_dt.time()
    return open_time <= current_time <= close_time

def only_open_epics(epics: list[str], utc_datetime: datetime) -> list[str]:
    return [epic for epic in epics if is_epic_open(epic, utc_datetime)]