"""Orders, closes and modifications / 注文・決済・変更"""

import threading
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fake_mt5 import FakeMT5
from mt5_bridge import main

api = TestClient(main.app, raise_server_exceptions=False)


def order(**fields: Any) -> Any:
    return api.post("/order", json={"symbol": "XAUUSD", "type": "BUY", "volume": 0.1, **fields})


@pytest.mark.parametrize(
    "side, order_type, price", [("BUY", 0, 2.0), ("buy", 0, 2.0), ("SELL", 1, 1.0), ("sell", 1, 1.0)]
)
def test_side_and_price(mt5: FakeMT5, side: str, order_type: int, price: float) -> None:
    """小文字の buy が売り注文にならない。買いは ask、売りは bid を使う。"""
    assert order(type=side).json() == {"status": "ok", "ticket": 77}
    assert (mt5.requests[0]["type"], mt5.requests[0]["price"]) == (order_type, price)


@pytest.mark.parametrize("side", ["", "LONG", "BUY_LIMIT", " BUY"])
def test_unknown_side_is_refused(mt5: FakeMT5, side: str) -> None:
    """BUY 以外の文字列を、黙って売り注文にしない。"""
    assert order(type=side).status_code == 422
    assert main.mt5_handler.send_order("XAUUSD", side, 0.1)[0] is None
    assert mt5.requests == []


@pytest.mark.parametrize("path", ["/order", "/modify"])
@pytest.mark.parametrize("value", ["NaN", "Infinity", '"nan"'])
def test_not_a_number_is_refused(mt5: FakeMT5, path: str, value: str) -> None:
    mt5.positions = (mt5.position(),)
    body = f'{{"symbol": "XAUUSD", "type": "BUY", "volume": 0.1, "ticket": 5, "update_sl": true, "sl": {value}}}'
    response = api.post(path, content=body, headers={"content-type": "application/json"})
    assert response.status_code == 422 and response.json()["detail"][0]["loc"][0] == "body"
    assert mt5.requests == []


@pytest.mark.parametrize("retcode", [FakeMT5.TRADE_RETCODE_DONE_PARTIAL, FakeMT5.TRADE_RETCODE_PLACED])
def test_accepted_order_is_not_a_failure(mt5: FakeMT5, retcode: int) -> None:
    """一部だけ約定・受付済みの注文を失敗と返すと、呼び出し側の再試行で二重の注文になる。"""
    mt5.results = [mt5.result(retcode, volume=0.04)]
    response = order()
    assert response.status_code == 200
    assert response.json()["ticket"] == 77
    assert str(retcode) in response.json()["warning"]
    assert len(mt5.requests) == 1


def test_order_retries_only_filling_errors(mt5: FakeMT5) -> None:
    mt5.results = [mt5.result(mt5.TRADE_RETCODE_INVALID_FILL), mt5.result(mt5.TRADE_RETCODE_DONE)]
    assert order().status_code == 200
    assert [r.get("type_filling") for r in mt5.requests] == [None, mt5.ORDER_FILLING_IOC]
    mt5.requests.clear()
    mt5.results = [mt5.result(10016, "Invalid stops")]
    assert order().status_code == 400
    assert len(mt5.requests) == 1


def test_order_failure_is_reported_in_english(mt5: FakeMT5) -> None:
    mt5.results = [mt5.result(10016, "Invalid stops")]
    assert order().json()["detail"] == "Failed with filling=default (10016 Invalid stops)"


def test_close_is_not_resent_without_an_answer(mt5: FakeMT5) -> None:
    """結果が不明な決済を送り直すと、ネッティング口座では反対のポジションが建つ。"""
    mt5.positions = (mt5.position(),)
    mt5.results = [None]
    mt5.error = (-10005, "IPC timeout")
    response = api.post("/close", json={"ticket": 5})
    assert response.status_code == 500 and "IPC timeout" in response.text
    assert len(mt5.requests) == 1


def test_partial_close_is_a_failure(mt5: FakeMT5) -> None:
    """一部だけ決済されたときは、残りがあるので成功と返さない。"""
    mt5.positions = (mt5.position(),)
    mt5.results = [mt5.result(mt5.TRADE_RETCODE_DONE_PARTIAL)]
    response = api.post("/close", json={"ticket": 5})
    assert response.status_code == 500 and "still open" in response.text


def test_simultaneous_closes_send_one_order(mt5: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> None:
    mt5.positions = (mt5.position(),)
    sending, proceed = threading.Event(), threading.Event()
    send = mt5.order_send

    def slow_send(request: dict[str, Any]) -> Any:
        sending.set()
        proceed.wait(5)
        return send(request)

    monkeypatch.setattr(mt5, "order_send", slow_send)
    first: list[Any] = []
    thread = threading.Thread(target=lambda: first.append(main.mt5_handler.close_position(5)))
    thread.start()
    assert sending.wait(5)
    # Let the second one finish even if it is (wrongly) sent / 誤って送られた場合でもテストを止めない
    threading.Timer(0.3, proceed.set).start()
    second = main.mt5_handler.close_position(5)
    thread.join(5)
    assert first == [(True, "Success")]
    assert second[0] is False and "already" in second[1]
    assert len(mt5.requests) == 1
    # The ticket is released afterwards / 終わった後は、また決済できる
    assert main.mt5_handler.close_position(5)[0] is True


def test_position_errors_are_not_empty_lists(mt5: FakeMT5) -> None:
    """取得の失敗を「ポジションなし」と返すと、呼び出し側が重ねて注文する。"""
    assert api.get("/positions").json() == []
    mt5.positions = None
    assert api.get("/positions").json() == []  # last_error is "Success" / エラーではない
    mt5.error = (-10004, "No IPC connection")
    assert api.get("/positions").status_code == 503
    for path, body in (("/close", {}), ("/modify", {"update_sl": True})):
        response = api.post(path, json={"ticket": 5, **body})
        assert response.status_code == 503 and "No IPC connection" in response.text


def test_modify_keeps_the_other_price(mt5: FakeMT5) -> None:
    mt5.positions = (mt5.position(),)
    assert api.post("/modify", json={"ticket": 5, "sl": 1.7, "update_sl": True}).status_code == 200
    assert api.post("/modify", json={"ticket": 5, "tp": 0, "update_tp": True}).status_code == 200
    assert [(r["sl"], r["tp"]) for r in mt5.requests] == [(1.7, 2.5), (1.5, 0.0)]
