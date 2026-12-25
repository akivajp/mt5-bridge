"""How the CLI, the client and the MCP server report failures / CLI・クライアント・MCP サーバーの失敗の伝え方"""

import json
import sys
from typing import Any, Callable

import httpx
import pytest

from mt5_bridge import main, mcp_server
from mt5_bridge.client import BridgeClient

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def answer(monkeypatch: pytest.MonkeyPatch) -> Callable[[Handler], None]:
    """Answer all HTTP requests in the test, without a network / 通信せずに応答を返す"""

    make = httpx.Client

    def install(handler: Handler) -> None:
        def client(**kwargs: Any) -> httpx.Client:
            return make(**{**kwargs, "transport": httpx.MockTransport(handler)})

        def call(method: str) -> Callable[..., httpx.Response]:
            def send(url: str, timeout: float, **kwargs: Any) -> httpx.Response:
                with client() as c:
                    return c.request(method, url, **kwargs)
            return send

        monkeypatch.setattr(httpx, "Client", client)
        monkeypatch.setattr(httpx, "get", call("GET"))
        monkeypatch.setattr(httpx, "post", call("POST"))

    return install


def refuse(_: httpx.Request) -> httpx.Response:
    return httpx.Response(500, json={"detail": "10016 Invalid stops"})


def time_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timed out", request=request)


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def run_cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["mt5-bridge", "client", *args])
    try:
        main.main()
    except SystemExit as e:
        return int(e.code or 0)
    return 0


@pytest.mark.parametrize(
    "command", ["health", "version", "symbols", "account", "positions", "history_deals", "rates X", "tick X", "book X",
                "rates_range X --start 0 --end 1", "ticks_from X --start 0", "ticks_range X --start 0 --end 1",
                "order X BUY 0.1", "close 1", "modify 1 --sl 2"],
)
def test_failures_have_an_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], answer: Any, command: str,
) -> None:
    answer(refuse)
    assert run_cli(monkeypatch, *command.split()) == 1
    out, err = capsys.readouterr()
    assert "Invalid stops" in out + err
    if not command.startswith("ticks"):
        json.loads(out)  # The error message does not break the JSON / 標準出力は JSON のまま


def test_success_exits_with_zero(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    answer(lambda _: httpx.Response(200, json=[]))
    assert run_cli(monkeypatch, "positions") == 0


def test_last_error_is_about_the_latest_request(answer: Any) -> None:
    client = BridgeClient()
    answer(refuse)
    assert client.get_positions() == [] and "Invalid stops" in str(client.last_error)
    answer(lambda _: httpx.Response(200, json=[]))
    assert client.get_positions() == [] and client.last_error is None


def test_unknown_result_of_an_order(answer: Any) -> None:
    """応答が無かった注文は届いているかもしれないので、確認せずに送り直さないよう伝える。"""
    client = BridgeClient()
    answer(time_out)
    for result in (client.send_order("X", "BUY", 0.1), client.close_position(1), client.modify_position(1, 2.0)):
        assert result["status"] == "error" and "may have been executed" in result["detail"]
    with pytest.raises(RuntimeError, match="may have been executed"):
        mcp_server._request("POST", "/order", json={})
    with pytest.raises(RuntimeError) as error:
        mcp_server._request("GET", "/positions")
    assert "may have been executed" not in str(error.value)


def test_order_that_was_not_sent(answer: Any) -> None:
    answer(unreachable)
    assert "may have been executed" not in BridgeClient().send_order("X", "BUY", 0.1)["detail"]
    with pytest.raises(RuntimeError) as error:
        mcp_server._request("POST", "/order", json={})
    assert "may have been executed" not in str(error.value)


def test_mcp_modify_applies_the_given_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    """渡した SL・TP が、フラグの付け忘れで無視されない。"""
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_server, "_request", lambda *_, json: sent.append(json))
    modify = getattr(mcp_server.modify_position, "fn", mcp_server.modify_position)
    modify(1, sl=2.0, tp=3.0, update_sl=True)
    modify(1, sl=2.0)
    modify(1, update_tp=True)
    assert [(s["update_sl"], s["update_tp"]) for s in sent] == [(True, True), (True, False), (False, True)]
