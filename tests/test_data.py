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


@pytest.mark.parametrize("symbol", ["EUR/USD", "#AAPL", "US.500", "金 1?"])
def test_symbols_with_special_characters(symbol: str) -> None:
    """/ や # を含むシンボルが、クライアントと MCP サーバーから取引サーバーまで届く。"""
    from mt5_bridge import mcp_server
    from mt5_bridge.client import BridgeClient

    urls: list[str] = []

    def get(url: str, **_: object) -> MagicMock:
        urls.append(url)
        return MagicMock()

    with patch("httpx.get", side_effect=get):
        BridgeClient("").get_tick(symbol)
    with patch.object(mcp_server, "_request", side_effect=lambda _, path, **__: urls.append(path)):
        getattr(mcp_server.get_tick, "fn", mcp_server.get_tick)(symbol)
        getattr(mcp_server.get_rates, "fn", mcp_server.get_rates)(symbol)
    urls += [u.replace("/tick/", p) for u in urls[:1] for p in ("/book/", "/rates_range/", "/ticks_from/", "/ticks_range/")]
    seen: list[str] = []
    with patch.object(main, "mt5_handler") as handler:
        for name in ("get_tick", "get_rates", "get_market_book", "get_rates_range", "get_ticks_from", "get_ticks_range"):
            getattr(handler, name).side_effect = lambda s, *_: seen.append(s)
        for url in urls:
            api.get(url, params={"timeframe": "M1", "start": "0", "end": "1"})
    assert seen == [symbol] * 7


def test_book_with_market_orders(mt5: FakeMT5) -> None:
    mt5.book = [SimpleNamespace(type=t, price=1.0, volume=1, volume_dbl=1.0) for t in (1, 2, 3, 4)]
    response = api.get("/book/XAUUSD")
    assert response.status_code == 200
    assert [i["type"] for i in response.json()] == ["SELL", "BUY", "SELL_MARKET", "BUY_MARKET"]


def test_symbol_errors_are_not_empty_lists(mt5: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mt5, "symbols_get", lambda: None)
    assert api.get("/symbols").status_code == 500
