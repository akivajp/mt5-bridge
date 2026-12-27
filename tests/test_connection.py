"""Connection to the terminal / 端末との接続"""

import sys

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


@pytest.mark.parametrize("given", [{}, {"server": "Broker"}, {"password": "pw"}, {"password": "pw", "server": "Broker"}])
def test_requested_account_is_used_or_nothing(
    mt5: FakeMT5, given: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    """パスワードやサーバー名が無くても、端末で開いている別の口座で黙って取引しない。"""
    handler = main.mt5_handler
    handler.login = 111
    handler.password, handler.server = given.get("password"), given.get("server")
    mt5.login_ok = False
    assert handler.send_order("XAUUSD", "BUY", 0.1)[0] is None
    assert handler.check_connection() is False
    assert mt5.requests == []
    # The terminal needs the server name to find a saved password / 保存されたパスワードを使うにもサーバー名が必要
    assert ("--mt5-server" in caplog.text) is ("server" not in given)
    # Missing values are not passed / 無い値は渡さない
    assert mt5.login_args == {"login": 111, **given}
    mt5.login_ok, handler._login_retry_at = True, 0.0
    assert handler.send_order("XAUUSD", "BUY", 0.1) == (77, None)


def test_account_that_is_already_open(mt5: FakeMT5) -> None:
    """指定の口座がすでに開いていれば、パスワードが保存されていなくても使える。"""
    handler = main.mt5_handler
    handler.login = 999
    mt5.login_ok = False
    assert handler.initialize() is True and mt5.logins == 0
    # The same number at another broker is another account / 番号が同じでも、サーバーが違えば別の口座
    handler.server = "Broker"
    assert handler.initialize() is False


def test_open_account_without_a_login(mt5: FakeMT5) -> None:
    """口座の指定が無ければ、これまでどおり端末で開いている口座を使う。"""
    assert main.mt5_handler.initialize() is True and mt5.logins == 0


@pytest.mark.parametrize("options", [["--mt5-password", "pw"], ["--mt5-server", "Broker"]])
def test_credentials_without_a_login(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], options: list[str],
) -> None:
    """口座の番号を付け忘れた起動を、黙って続けない。"""
    monkeypatch.setattr(main.uvicorn, "run", lambda *_, **__: pytest.fail("started"))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["mt5-bridge", "server", *options])
    with pytest.raises(SystemExit) as error:
        main.main()
    assert error.value.code == 2 and "--mt5-login" in capsys.readouterr().err
