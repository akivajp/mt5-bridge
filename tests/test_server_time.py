"""Unknown offsets and daylight saving / 時差が分からないときと、夏時間をまたぐデータ"""

import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from fake_mt5 import FakeMT5
from mt5_bridge import main
from mt5_bridge.client import BridgeClient
from mt5_bridge.mt5_handler import MT5Handler, ServerTimezone

api = TestClient(main.app, raise_server_exceptions=False)

H = 3600
WARNING = "X-MT5-Bridge-Warning"
PERIOD = "start=1767225600&end=1767225601"
DATA = [
    "/rates/XAUUSD?timeframe=M1", f"/rates_range/XAUUSD?timeframe=M1&{PERIOD}", "/tick/XAUUSD",
    "/ticks_from/XAUUSD?start=1767225600", f"/ticks_range/XAUUSD?{PERIOD}", "/history/deals",
]


def ts(text: str) -> int:
    """UNIX timestamp of a time written in UTC, also used for server times / 日時の文字列をタイムスタンプにする"""
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp())


@pytest.fixture
def closed(mt5: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> FakeMT5:
    """Started while the market is closed: the last quote is 6 hours old / 休場中の起動。最後のティックは6時間前"""
    mt5.tick_time = int(time.time()) + mt5.offset - 6 * H
    mt5.data_times = [mt5.tick_time]
    mt5.positions = (mt5.position(),)
    monkeypatch.setattr(main.mt5_handler, "_OFFSET_WAIT_SEC", 0.3, raising=False)
    return mt5


@pytest.mark.parametrize("path", DATA)
@pytest.mark.parametrize("hours", [6, 40])
def test_unknown_time_is_an_error(closed: FakeMT5, path: str, hours: int) -> None:
    """数時間ずれた時刻やサーバー時刻を、UTC として黙って返さない。"""
    closed.tick_time = int(time.time()) + closed.offset - hours * H
    response = api.get(path)
    assert response.status_code == 503 and "--server-timezone" in response.json()["detail"]
    closed.tick_time = None  # the market opens / 取引の開始
    api.get(path)
    assert api.get(path).status_code == 200


def test_trading_does_not_need_the_time(closed: FakeMT5) -> None:
    """値段しか使わない注文と決済は、時差が分からなくても止めない。"""
    assert api.post("/order", json={"symbol": "XAUUSD", "type": "BUY", "volume": 0.1}).status_code == 200
    assert api.post("/close", json={"ticket": 5}).status_code == 200
    assert [r["price"] for r in closed.requests] == [2.0, 1.0]


def test_positions_are_returned_with_a_warning(closed: FakeMT5) -> None:
    """エラーにすると「ポジションなし」と取り違えられるので、一覧は返して注意を付ける。"""
    response = api.get("/positions")
    assert [p["ticket"] for p in response.json()] == [5]
    assert "off by hours" in response.headers[WARNING]


def test_does_not_wait_for_every_request(closed: FakeMT5) -> None:
    api.get("/tick/XAUUSD")
    with patch("mt5_bridge.mt5_handler.time.sleep", side_effect=AssertionError):
        assert api.get("/tick/XAUUSD").status_code == 503


def test_first_request_in_trading_hours(mt5: FakeMT5) -> None:
    """取引時間中なら、起動して最初の要求から正しい時刻を返す。"""
    response = api.get("/tick/XAUUSD")
    assert response.status_code == 200 and WARNING not in response.headers
    assert response.json()["time"] == pytest.approx(time.time(), abs=10)


def test_uses_a_symbol_that_trades_on_weekends(closed: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> None:
    """要求されたシンボルが休場でも、気配値表示にある別のシンボルから時差が分かる。"""
    live = closed.symbol_info_tick
    stale = closed.tick_time

    def tick(symbol: str) -> SimpleNamespace:
        closed.tick_time = None if symbol == "BTCUSD" else stale
        return live(symbol)

    monkeypatch.setattr(closed, "symbol_info_tick", tick)
    monkeypatch.setattr(closed, "symbols_get", lambda: (
        SimpleNamespace(name="XAUUSD", visible=True, time=stale),
        SimpleNamespace(name="BTCUSD", visible=True, time=stale + 6 * H),
        SimpleNamespace(name="ETHUSD", visible=False, time=stale + 7 * H),
    ))
    monkeypatch.setattr(main.mt5_handler, "_OFFSET_WAIT_SEC", 2)
    response = api.get("/rates/XAUUSD?timeframe=M1")
    assert response.status_code == 200
    assert response.json()[0]["time"] == pytest.approx(time.time() - 6 * H, abs=5)


# --- Daylight saving / 夏時間 ---------------------------------------


def test_warns_about_the_other_side_of_a_change(mt5: FakeMT5) -> None:
    """300日分のデータは必ず夏時間の切り替えをまたぐので、ずれうることを知らせる。"""
    now = int(time.time())
    mt5.data_times = [now + mt5.offset - 300 * 86400, now + mt5.offset]
    for path in ("/rates/XAUUSD?timeframe=M1", "/ticks_from/XAUUSD?start=0"):
        response = api.get(path)
        assert response.status_code == 200 and "one hour" in response.headers[WARNING]
    mt5.data_times = [now + mt5.offset]
    assert WARNING not in api.get("/rates/XAUUSD?timeframe=M1").headers


@pytest.mark.parametrize(
    "zone, server, utc",
    [
        # In winter and in summer / 冬と夏
        ("Europe/Athens", "2026-01-15 12:00", "2026-01-15 10:00"),
        ("Europe/Athens", "2026-07-15 12:00", "2026-07-15 09:00"),
        # Between the US change (8 March) and the European one (29 March) / 米国と欧州の切り替えの間
        ("Europe/Athens", "2026-03-16 12:00", "2026-03-16 10:00"),
        ("America/New_York+7", "2026-03-16 12:00", "2026-03-16 09:00"),
        ("America/New_York+7", "2026-01-15 00:00", "2026-01-14 22:00"),
        ("+3", "2026-01-15 12:00", "2026-01-15 09:00"),
        ("GMT+3", "2026-07-15 12:00", "2026-07-15 09:00"),
        ("+05:30", "2026-07-15 12:00", "2026-07-15 06:30"),
        ("-5", "2026-07-15 12:00", "2026-07-15 17:00"),
        # The sign in this name is the opposite, by definition / この名前の符号は、定義により逆
        ("Etc/GMT+3", "2026-07-15 12:00", "2026-07-15 15:00"),
    ],
)
def test_server_timezone(zone: str, server: str, utc: str) -> None:
    converter = ServerTimezone(zone)
    assert converter.to_utc(ts(server)) == ts(utc)
    assert converter.to_server(ts(utc)) == ts(server)


def test_every_hour_of_a_year() -> None:
    """往復で変わるのは、夏時間の終わりに2回ある1時間だけ。"""
    converter = ServerTimezone("America/New_York+7")
    hours = range(ts("2026-01-01"), ts("2027-01-01"), 900)
    wrong = [t for t in hours if converter.to_utc(int(converter.to_server(t))) != t]
    assert wrong == list(range(ts("2026-11-01 06:00"), ts("2026-11-01 07:00"), 900))


@pytest.mark.parametrize("zone", ["", "Mars/Base", "America", "+25", "3", "../etc/passwd", "Europe/Athens+"])
def test_unknown_timezone(zone: str) -> None:
    with pytest.raises(ValueError, match="Unknown time zone"):
        ServerTimezone(zone)


def test_all_endpoints_use_the_timezone(closed: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> None:
    """指定があれば、休場中でも、夏時間をまたぐデータでも、正しい時刻を注意なしで返す。"""
    monkeypatch.setattr(main.mt5_handler, "server_timezone", ServerTimezone("Europe/Athens"))
    summer, winter = ts("2026-07-15 12:00"), ts("2026-01-15 12:00")
    expected = [ts("2026-07-15 09:00"), ts("2026-01-15 10:00")]
    closed.data_times = [summer, winter]
    query = "timeframe=M1&start=2026-01-15T10:00:00Z&end=2026-07-15T09:00:00Z"
    for path in ("rates", "rates_range", "ticks_from", "ticks_range"):
        response = api.get(f"/{path}/XAUUSD?{query}")
        assert [r["time"] for r in response.json()] == expected
        assert WARNING not in response.headers
        if path.startswith("ticks"):
            assert [r["time_msc"] for r in response.json()] == [t * 1000 + 7 for t in expected]
    # ticks_from has no end / ticks_from には終わりが無い
    assert closed.data_ranges == [(winter, summer), (winter, winter), (winter, summer)]
    api.get(f"/history/deals?{query}")
    assert closed.deal_ranges == [(winter, summer)]
    closed.positions[0].time, closed.positions[0].time_msc = summer, summer * 1000
    response = api.get("/positions")
    assert (response.json()[0]["time"], response.json()[0]["time_msc"]) == (expected[0], expected[0] * 1000)
    assert WARNING not in response.headers
    closed.tick_time = winter
    assert api.get("/tick/XAUUSD").json()["time"] == expected[1]


def test_no_utc_is_unchanged(closed: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main.mt5_handler, "use_utc", False)
    for path in DATA:
        response = api.get(path)
        assert response.status_code == 200 and WARNING not in response.headers
    assert api.get("/tick/XAUUSD").json()["time"] == closed.tick_time


@pytest.mark.parametrize(
    "options, error",
    [(["--server-timezone", "Europe/Athens"], None), (["--server-timezone", "+3"], None),
     (["--server-timezone", "Mars/Base"], "Mars/Base"), (["--server-timezone", "+3", "--no-utc"], "together")],
)
def test_option(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], options: list[str], error: str | None,
) -> None:
    run = MagicMock()
    monkeypatch.setattr(main, "mt5_handler", MT5Handler())
    monkeypatch.setattr(main.uvicorn, "run", run)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["mt5-bridge", "server", *options])
    if error is None:
        main.main()
        assert main.mt5_handler.server_timezone is not None
    else:
        with pytest.raises(SystemExit):
            main.main()
        assert error in capsys.readouterr().err
    assert run.called is (error is None)


def test_client_shows_the_warning_once(capsys: pytest.CaptureFixture[str]) -> None:
    client = BridgeClient()
    answer = MagicMock(headers={WARNING: "one hour"})
    answer.json.return_value = []
    with patch("httpx.get", return_value=answer):
        client.get_rates("X")
        client.get_rates("X")
        assert client.last_warning == "one hour"
        answer.headers = {}
        client.get_rates("X")
        assert client.last_warning is None
    assert capsys.readouterr().err.count("one hour") == 1


@pytest.mark.parametrize("zone", [None, "+3", "-5"])
def test_from_the_beginning(mt5: FakeMT5, zone: str | None) -> None:
    """start=0（最初から）は、Windows でもエラーにならず、1970 年より前にもならない。"""
    if zone:
        main.mt5_handler.server_timezone = ServerTimezone(zone)
    else:
        main.mt5_handler.use_utc = False
    end = 1767225600
    offset = {None: 0, "+3": 3 * H, "-5": -5 * H}[zone]
    for path in (f"/rates_range/XAUUSD?timeframe=M1&start=0&end={end}", f"/ticks_range/XAUUSD?start=0&end={end}"):
        assert api.get(path).status_code == 200, path
        assert mt5.data_ranges[-1] == (max(offset, 0), end + offset)
    assert api.get("/ticks_from/XAUUSD?start=0").status_code == 200
    assert mt5.data_ranges[-1][0] == max(offset, 0)
