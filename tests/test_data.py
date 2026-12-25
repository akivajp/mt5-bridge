"""Data endpoints / データの取得"""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from fake_mt5 import FakeMT5
from mt5_bridge import main
from mt5_bridge.main import parse_datetime

api = TestClient(main.app, raise_server_exceptions=False)


def test_history_with_only_one_end(mt5: FakeMT5) -> None:
    """片方だけ指定した期間を無視して、直近24時間を返さない。"""
    now = int(time.time())
    start = now - 30 * 86400
    for query in (f"start={start}", f"end={start}", "", "start=0&end=100"):
        assert api.get(f"/history/deals?{query}").status_code == 200
    ranges = [(a - mt5.offset, b - mt5.offset) for a, b in mt5.deal_ranges]
    assert ranges[0] == (start, pytest.approx(now, abs=5))
    assert ranges[1] == (0, start)
    assert ranges[2] == (pytest.approx(now - 86400, abs=5), pytest.approx(now, abs=5))
    assert ranges[3] == (0, 100)


@pytest.mark.parametrize("value", ["1704067200000", "1e20", "inf", "nan", "yesterday-ish"])
def test_bad_dates_are_client_errors(mt5: FakeMT5, value: str) -> None:
    for path in ("rates_range/X?timeframe=M1&end=2026-01-01&", "ticks_from/X?", "ticks_range/X?end=2026-01-01&", "history/deals?"):
        assert api.get(f"/{path}start={value}").status_code == 400, path


def test_time_zone_with_an_unescaped_plus() -> None:
    """URL の中の + は空白になるので、時差の指定が時刻として読まれないようにする。"""
    expected = parse_datetime("2026-01-01T01:00:00Z")
    assert parse_datetime("2026-01-01T10:00:00+09:00") == expected
    assert parse_datetime("2026-01-01T10:00:00 09:00") == expected
    assert parse_datetime("2026-01-01 10:00 0900") == expected


@pytest.mark.parametrize("path", ["ticks_from/X?start=0", "ticks_range/X?start=0&end=1"])
def test_unknown_tick_flags(mt5: FakeMT5, path: str) -> None:
    """綴りを誤った種類を、黙って ALL として扱わない。"""
    response = api.get(f"/{path}&flags=TRADES")
    assert response.status_code == 400 and "TRADES" in response.text


def test_symbol_errors_are_not_empty_lists(mt5: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mt5, "symbols_get", lambda: None)
    assert api.get("/symbols").status_code == 500
