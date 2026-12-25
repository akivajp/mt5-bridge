"""Status codes and limits of the API / API のステータスコードと上限"""

import threading
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fake_mt5 import FakeMT5
from mt5_bridge import main

api = TestClient(main.app, raise_server_exceptions=False)

DATA = [
    "/rates/{}?timeframe=M1", "/rates_range/{}?timeframe=M1&start=0&end=1", "/tick/{}", "/book/{}",
    "/ticks_from/{}?start=0", "/ticks_range/{}?start=0&end=1",
]
TRADES: list[tuple[str, dict[str, Any]]] = [
    ("/order", {"symbol": "XAUUSD", "type": "BUY", "volume": 0.1}),
    ("/close", {"ticket": 5}),
    ("/modify", {"ticket": 5, "sl": 1.0, "update_sl": True}),
]


@pytest.fixture
def no_data(mt5: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> FakeMT5:
    """A terminal that returns no data / データを何も返さない端末"""
    for name in ("copy_rates_from_pos", "copy_rates_range", "symbol_info_tick", "copy_ticks_from", "copy_ticks_range",
                 "account_info", "symbols_get", "history_deals_get"):
        monkeypatch.setattr(mt5, name, lambda *_, **__: None, raising=False)
    monkeypatch.setattr(mt5, "symbol_select", lambda *_: False)
    mt5.error = (-1, "Terminal: Call failed")
    # These tests are not about times / 時刻の変換は関係しない
    monkeypatch.setattr(main.mt5_handler, "use_utc", False)
    return mt5


@pytest.mark.parametrize("value", ["2026", "202601", "20260101", "202601010930", " 20260101", "20260231"])
@pytest.mark.parametrize("path", ["/history/deals?start=", "/ticks_from/XAUUSD?start=", "/ticks_range/XAUUSD?start=0&end="])
def test_dates_without_separators(mt5: FakeMT5, path: str, value: str) -> None:
    """20260101 を、黙って 1970 年のタイムスタンプとして扱わない。"""
    response = api.get(path + value)
    assert response.status_code == 400 and "YYYY-MM-DD" in response.json()["detail"]


@pytest.mark.parametrize("value", ["0", "1", "100", "3600", "86400", "99999999", "1767225600", "9999999999", "1767225600.5"])
def test_timestamps_still_work(value: str) -> None:
    assert main.parse_datetime(value) == int(float(value))


@pytest.mark.parametrize("path", ["/rates/XAUUSD?timeframe=M1", "/ticks_from/XAUUSD?start=0"])
def test_count_limits(no_data: FakeMT5, path: str) -> None:
    for count in (0, -1, main.MAX_COUNT + 1, 2**64):
        assert api.get(f"{path}&count={count}").status_code == 422
    for count in (1, main.MAX_COUNT):
        assert api.get(f"{path}&count={count}").status_code == 500


@pytest.mark.parametrize("path", ["/rates/XAUUSD?", "/rates_range/XAUUSD?start=0&end=1&"])
def test_unknown_timeframe(mt5: FakeMT5, path: str) -> None:
    response = api.get(f"{path}timeframe=M2")
    assert response.status_code == 400 and "M15" in response.json()["detail"]


@pytest.mark.parametrize("path", DATA)
def test_why_there_is_no_data(no_data: FakeMT5, path: str) -> None:
    """シンボルの誤り・そのほかの失敗・端末との通信の失敗を区別する。"""
    response = api.get(path.format("XAUUSDX"))
    assert response.status_code == 404 and "XAUUSDX: unknown symbol" in response.json()["detail"]
    assert api.get(path.format("XAUUSD")).status_code == 500
    no_data.error = (-10004, "No IPC connection")
    for symbol in ("XAUUSD", "XAUUSDX"):
        response = api.get(path.format(symbol))
        assert response.status_code == 503 and "no connection" in response.json()["detail"]


@pytest.mark.parametrize("path", ["/account", "/symbols", "/history/deals?position=1"])
def test_lost_connection_without_a_symbol(no_data: FakeMT5, path: str) -> None:
    assert api.get(path).status_code == 500
    no_data.error = (-10005, "IPC timeout")
    assert api.get(path).status_code == 503


def test_terminal_that_does_not_start(mt5: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mt5, "initialize", lambda **_: False)
    for path in [p.format("XAUUSD") for p in DATA] + ["/account", "/symbols", "/positions", "/history/deals"]:
        assert api.get(path).status_code == 503, path
    for path, body in TRADES:
        assert api.post(path, json=body).status_code == 503, path
    assert mt5.requests == []


def test_order_for_an_unknown_symbol(no_data: FakeMT5) -> None:
    for symbol, status in (("XAUUSDX", 404), ("XAUUSD", 500)):
        assert api.post("/order", json={"symbol": symbol, "type": "BUY", "volume": 0.1}).status_code == status
    assert no_data.requests == []


def test_unknown_result_is_not_503(mt5: FakeMT5) -> None:
    """送った取引の結果が不明なときに 503 を返すと、再試行で二重の取引になりうる。"""
    mt5.positions = (mt5.position(),)
    mt5.results = [None]
    mt5.error = (-10005, "IPC timeout")
    for path, body in TRADES:
        assert api.post(path, json=body).status_code == 500, path


def test_earlier_failure_does_not_describe_a_sent_order(mt5: FakeMT5) -> None:
    """前の要求で記録された 503 や 400 を、結果の分からない注文の理由として返さない。"""
    mt5.positions = (mt5.position(),)
    mt5.error = (-10005, "IPC timeout")
    handler = main.mt5_handler
    for send in (
        lambda: handler.send_order("XAUUSD", "BUY", 0.1),
        lambda: handler.close_position(5),
        lambda: handler.modify_position(5, 1.0, None, True, False),
    ):
        mt5.results = [None]
        handler._failure.status = 503
        send()
        assert handler.take_failure_status() == 500
    # Also within one order that is tried with another filling / filling を変えて送り直したときも同じ
    mt5.results = [mt5.result(10014, "Unsupported filling"), None]
    handler.send_order("XAUUSD", "BUY", 0.1)
    assert handler.take_failure_status() == 500


def test_errors_of_trades(mt5: FakeMT5) -> None:
    order, close, modify = TRADES
    assert api.post("/modify", json={"ticket": 5}).status_code == 400
    for path, body in (close, modify):
        response = api.post(path, json=body)
        assert response.status_code == 404 and response.json()["detail"].endswith("Position 5 not found")
    mt5.positions = (mt5.position(),)
    for retcode, status in ((10014, 400), (10016, 400), (10018, 500), (10019, 500)):
        mt5.results = [mt5.result(retcode, "refused")]
        for path, body in (order, modify):
            assert api.post(path, json=body).status_code == status, (path, retcode)
    # The status of a failure does not leak into the next one / 前の失敗のステータスが、次の失敗に残らない
    mt5.results = [mt5.result(10018, "Market closed")]
    assert api.post(close[0], json=close[1]).status_code == 500


def test_close_in_progress(mt5: FakeMT5) -> None:
    main.mt5_handler._closing.add(5)
    assert api.post("/close", json={"ticket": 5}).status_code == 409


def test_status_belongs_to_the_thread(mt5: FakeMT5) -> None:
    """並行する要求の失敗の理由が混ざらない。"""
    handler = main.mt5_handler
    handler.close_position(5)
    other: list[int] = []
    thread = threading.Thread(target=lambda: other.append(handler.take_failure_status()))
    thread.start()
    thread.join()
    assert other == [500] and handler.take_failure_status() == 404 and handler.take_failure_status() == 500
