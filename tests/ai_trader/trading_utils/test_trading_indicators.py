from datetime import datetime, timedelta

import pandas as pd

from ai_trader.trading_utils import trading_indicators


def test_atr():
    # given
    start_time = datetime(2026, 7, 29, 9, 0, 0)
    timestamps = [start_time + timedelta(minutes=i) for i in range(15)]

    df = pd.DataFrame({
        "datetime": timestamps,
        "open": [10.0, 20.0, 30.0] * 5,
        "high": [15.0, 25.0, 35.0] * 5,
        "low": [5.0, 15.0, 25.0] * 5,
        "close": [12.0, 22.0, 32.0] * 5
    })

    # when
    result_atr = trading_indicators.atr(df, 14, 5)

    assert result_atr == [13.84, 13.78, 14.72, 14.6, 14.48]


def test_rsi():
    # given
    start_time = datetime(2026, 7, 29, 9, 0, 0)
    timestamps = [start_time + timedelta(minutes=i) for i in range(30)]

    df = pd.DataFrame({
        "datetime": timestamps,
        "open": [10.0, 20.0, 30.0] * 10,
        "high": [15.0, 25.0, 35.0] * 10,
        "low": [5.0, 15.0, 25.0] * 10,
        "close": [12.0, 22.0, 32.0] * 10
    })

    # when
    result_rsi = trading_indicators.rsi(df, 14, 5)

    assert result_rsi == [56.67, 59.14, 52.69, 55.31, 57.83]


def test_adx():
    # given
    start_time = datetime(2026, 7, 29, 9, 0, 0)
    timestamps = [start_time + timedelta(minutes=i) for i in range(15)]

    df = pd.DataFrame({
        "datetime": timestamps,
        "open": [10.0, 20.0, 30.0] * 5,
        "high": [15.0, 25.0, 35.0] * 5,
        "low": [5.0, 15.0, 25.0] * 5,
        "close": [12.0, 22.0, 32.0] * 5
    })

    # when
    result_adx = trading_indicators.adx(df, 14, 5)

    assert result_adx == [60.81, 57.53, 53.82, 50.24, 47.51]


def test_window_exponential_average():
    # given
    start_time = datetime(2026, 7, 29, 9, 0, 0)
    timestamps = [start_time + timedelta(minutes=i) for i in range(100)]
    closes = list(range(1, 101))

    df = pd.DataFrame({
        "datetime": timestamps,
        "close": closes,
        "volume": [1000] * 100
    })

    # when
    avg_5min = trading_indicators.window_exponential_average(df, 5, 5)
    avg_15min = trading_indicators.window_exponential_average(df, 15, 5)
    avg_1h = trading_indicators.window_exponential_average(df, 60, 5)

    assert avg_5min == [94.0, 95.0, 96.0, 97.0, 98.0]
    assert avg_15min == [89.0, 90.0, 91.0, 92.0, 93.0]
    assert avg_1h == [67.74, 68.7, 69.66, 70.62, 71.59]


def test_range_abs():
    # given
    start_time = datetime(2026, 7, 29, 9, 0, 0)
    timestamps = [start_time + timedelta(minutes=i) for i in range(15)]

    df = pd.DataFrame({
        "datetime": timestamps,
        "open": [10.0, 20.0, 30.0] * 5,
        "high": [15.0, 25.0, 35.0] * 5,
        "low": [5.0, 15.0, 25.0] * 5,
        "close": [12.0, 22.0, 32.0] * 5
    })

    # when
    result_range = trading_indicators.range_abs(df, 14, 5)

    assert result_range == [30.0, 30.0, 30.0, 30.0, 30.0]
