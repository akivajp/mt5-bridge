"""Connection to the terminal / 端末との接続"""

import pytest

from fake_mt5 import FakeMT5
from mt5_bridge import main, mt5_handler


def test_failed_login_does_not_use_another_account(mt5: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> None:
    """ログインに失敗したとき、端末に残っている別の口座で取引しない。"""
    now = 1000.0
    monkeypatch.setattr(mt5_handler.time, "monotonic", lambda: now)
    handler = main.mt5_handler
    handler.login, handler.password, handler.server = 111, "wrong", "Broker"
    mt5.login_ok = False
    assert handler.initialize() is False
    # The terminal itself is alive / 端末は動いている
    assert handler.check_connection() is False
    assert handler.send_order("XAUUSD", "BUY", 0.1)[0] is None
    assert mt5.requests == []
    # Not hammering the broker / ログインを繰り返しすぎない
    assert mt5.logins == 1
    mt5.login_ok = True
    now += 61
    assert handler.check_connection() is True
    assert handler.send_order("XAUUSD", "BUY", 0.1) == (77, None)


def test_without_the_package(monkeypatch: pytest.MonkeyPatch) -> None:
    """MetaTrader5 が無い環境でも、例外で止まらない。"""
    monkeypatch.setattr(mt5_handler, "mt5", None)
    handler = mt5_handler.MT5Handler()
    assert handler.check_connection() is False
    assert handler.get_symbols() is None
    handler.shutdown()
