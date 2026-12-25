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
    # FastAPI cannot echo NaN back in a 422, so it may be a 500 / NaN は 422 の応答に書けず 500 になることがある
    assert api.post(path, content=body, headers={"content-type": "application/json"}).status_code in (422, 500)
    assert mt5.requests == []
