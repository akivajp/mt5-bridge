"""Estimation of the server's UTC offset / サーバー時刻と UTC の差の推定"""

import contextlib
import time

import pytest

from fake_mt5 import FakeMT5
from mt5_bridge import main
from mt5_bridge.mt5_handler import ServerTimeUnknown

H = 3600


class Clock:
    """Moves the handler's clock and the ticks / ハンドラーの時計とティックを進める"""

    def __init__(self, mt5: FakeMT5) -> None:
        self.mt5 = mt5
        self.start = int(time.time())
        self.now = self.start

    def offset(self, advance: float, server_offset: int, stale: int = 0) -> int | None:
        """Get a tick after `advance` hours; the tick is `stale` seconds old / 時間を進めてティックを取得する"""
        self.now += int(advance * H)
        self.mt5.tick_time = self.now + server_offset - stale
        # Not known before the second quote / 2つ目のティックが来るまでは分からない
        with contextlib.suppress(ServerTimeUnknown):
            main.mt5_handler.get_tick("XAUUSD")
        return main.mt5_handler._server_offset_sec


@pytest.fixture
def clock(mt5: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock(mt5)
    monkeypatch.setattr(main.mt5_handler, "_OFFSET_WAIT_SEC", 0, raising=False)
    monkeypatch.setattr(main.mt5_handler, "_utc_now", lambda: float(clock.now), raising=False)
    return clock


def test_follows_daylight_saving(clock: Clock) -> None:
    """長く動かしたままでも、夏時間の切り替えに追従する。"""
    assert clock.offset(0, 2 * H) == 2 * H
    assert clock.offset(0.01, 2 * H) == 2 * H
    assert clock.offset(7, 3 * H) == 3 * H  # start of DST / 開始
    assert clock.offset(0.01, 3 * H) == 3 * H
    clock.offset(7, 2 * H)  # end of DST / 終了
    assert clock.offset(0.01, 2 * H) == 2 * H


def test_daily_break_is_not_daylight_saving(clock: Clock) -> None:
    """日次の休場（約1時間）でティックが止まっていても、差を1時間ずらさない。"""
    clock.offset(0, 3 * H)
    clock.offset(0.01, 3 * H)
    clock.offset(7, 3 * H, stale=10)
    for minutes in (20, 40, 58):
        assert clock.offset(20 / 60, 3 * H, stale=minutes * 60) == 3 * H
    assert clock.offset(0.1, 3 * H) == 3 * H


def test_recovers_from_a_start_while_closed(clock: Clock) -> None:
    """休場中に起動して推定を誤っても、取引が始まれば直る。"""
    clock.offset(0, 3 * H, stale=9 * H)
    assert clock.offset(5, 3 * H) == 3 * H


def test_estimate_is_cached(clock: Clock, mt5: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> None:
    clock.offset(0, 3 * H)
    clock.offset(0.01, 3 * H)
    monkeypatch.setattr(mt5, "symbol_select", lambda *_: pytest.fail("estimated again"))
    clock.offset(0.01, 3 * H)


def test_positions_are_corrected_on_the_first_call(mt5: FakeMT5) -> None:
    """起動して最初の要求が /positions でも、時刻は UTC になる。"""
    mt5.positions = (mt5.position(),)
    positions = main.mt5_handler.get_positions()
    assert positions is not None
    assert abs(positions[0]["time"] - time.time()) < 5
    assert abs(positions[0]["time_msc"] / 1000 - time.time()) < 5
