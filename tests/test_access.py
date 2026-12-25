"""API への要求を受け付ける条件（API キー・別サイトからの操作の拒否）のテスト"""

import runpy
import sys
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from mt5_bridge import main
from mt5_bridge.client import BridgeClient

ORDER = b'{"symbol": "XAUUSD", "type": "BUY", "volume": 0.01}'


@pytest.fixture
def send_order() -> Iterator[MagicMock]:
    """MT5 の代わりに注文を受け取るモック。"""
    with patch.object(main.mt5_handler, "send_order", return_value=(1, None)) as mock:
        yield mock


def post_order(base_url: str = "http://localhost:8000", **headers: str) -> int:
    client = TestClient(main.app, base_url=base_url)
    return client.post("/order", content=ORDER, headers=headers).status_code


JSON = {"content-type": "application/json"}


def test_programs_can_order(send_order: MagicMock) -> None:
    """プログラムからの要求（Origin なし）は、これまでどおり通る。"""
    assert post_order(**JSON) == 200
    send_order.assert_called_once()


@pytest.mark.parametrize(
    "base_url, origin",
    [
        # Content-Type を付けない POST は、別サイトのページからも確認なしで送れる
        ("http://localhost:8000", "https://evil.example"),
        ("http://localhost:8000", "http://localhost:3000"),
        ("http://192.168.1.10:8000", "null"),
        # DNS リバインディング: 自分のドメインを、利用者の PC のアドレスに向ける
        ("http://evil.example:8000", "http://evil.example:8000"),
    ],
)
def test_other_websites_cannot_order(send_order: MagicMock, base_url: str, origin: str) -> None:
    assert post_order(base_url, origin=origin) == 403
    assert post_order(base_url, origin=origin, **JSON) == 403
    send_order.assert_not_called()


@pytest.mark.parametrize("base_url", ["http://localhost:8000", "http://192.168.1.10:8000", "http://trading-pc:8000"])
def test_own_docs_page_can_order(send_order: MagicMock, base_url: str) -> None:
    """サーバー自身の /docs のページからの操作は通る。"""
    assert post_order(base_url, origin=base_url, **JSON) == 200


def test_ipv6_origin() -> None:
    """IPv6 のアドレス（TestClient では送れないので、判定の関数で確かめる）。"""
    assert not main.is_foreign_origin("http://[::1]:8000", "[::1]:8000")
    assert main.is_foreign_origin("http://[::2]:8000", "[::1]:8000")


def test_api_key_is_required(monkeypatch: pytest.MonkeyPatch, send_order: MagicMock) -> None:
    monkeypatch.setattr(main, "api_key", "k3y")
    client = TestClient(main.app)
    assert client.get("/health").status_code == 401
    assert client.get("/health", headers={"X-API-Key": "wrong"}).status_code == 401
    # ASCII 以外の値でもエラーにならない
    assert client.get("/health", headers={"X-API-Key": "キー".encode()}).status_code == 401
    assert post_order(**JSON) == 401
    send_order.assert_not_called()
    assert client.get("/health", headers={"X-API-Key": "k3y"}).status_code == 200
    assert post_order(**{"X-API-Key": "k3y"}, **JSON) == 200


@patch("httpx.post")
@patch("httpx.get")
def test_client_sends_the_key(get: MagicMock, post: MagicMock) -> None:
    client = BridgeClient(api_key="k3y")
    client.check_health()
    client.close_position(1)
    for mock in (get, post):
        assert mock.call_args.kwargs["headers"] == {"X-API-Key": "k3y"}
    BridgeClient().check_health()
    assert "headers" not in get.call_args.kwargs


@pytest.mark.parametrize(
    "options, warned",
    [([], False), (["--host", "0.0.0.0"], True), (["--host", "0.0.0.0", "--api-key", ""], True),
     (["--api-key", "k3y"], False), (["--host", "127.0.0.1"], False)],
)
def test_warns_when_anyone_could_trade(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], options: list[str], warned: bool,
) -> None:
    run: Any = MagicMock()
    monkeypatch.delenv("MT5_BRIDGE_API_KEY", raising=False)
    monkeypatch.setattr(main, "api_key", None)
    monkeypatch.setattr(main.uvicorn, "run", run)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["mt5-bridge", "server", *options])
    main.main()
    run.assert_called_once()
    assert ("without an API key" in capsys.readouterr().err) is warned


@pytest.mark.parametrize(
    "options, key, host",
    [
        ([], None, "127.0.0.1"),
        (["--api-key", ""], None, "127.0.0.1"),
        ([], "k3y", "0.0.0.0"),
        (["--api-key", "k3y"], None, "0.0.0.0"),
        (["--host", "0.0.0.0"], None, "0.0.0.0"),
        (["--host", "127.0.0.1"], "k3y", "127.0.0.1"),
    ],
)
def test_default_host(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], options: list[str], key: str | None, host: str,
) -> None:
    """キーも --host も無いときだけ、このマシンからの接続に限り、そのことを知らせる。"""
    run: Any = MagicMock()
    monkeypatch.delenv("MT5_BRIDGE_API_KEY", raising=False)
    if key:
        monkeypatch.setenv("MT5_BRIDGE_API_KEY", key)
    monkeypatch.setattr(main, "api_key", None)
    monkeypatch.setattr(main.uvicorn, "run", run)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "argv", ["mt5-bridge", "server", *options])
    main.main()
    assert run.call_args.kwargs["host"] == host
    notice = key is None and "--host" not in options and "k3y" not in options
    assert ("--host 0.0.0.0" in capsys.readouterr().err) is notice


@pytest.mark.parametrize("options, host", [([], "127.0.0.1"), (["--host", "0.0.0.0"], "0.0.0.0")])
def test_mcp_default_host(monkeypatch: pytest.MonkeyPatch, options: list[str], host: str) -> None:
    """MCP サーバーには認証が無いので、既定ではこのマシンからの接続だけを受け付ける。"""
    run: Any = MagicMock()
    monkeypatch.setattr("fastmcp.FastMCP.run", run)
    monkeypatch.setattr(sys, "argv", ["mcp_server.py", "--http", *options])
    runpy.run_path(str(Path(main.__file__).with_name("mcp_server.py")), run_name="__main__")
    assert run.call_args.kwargs["host"] == host
