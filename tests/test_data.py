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


def test_symbol_errors_are_not_empty_lists(mt5: FakeMT5, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mt5, "symbols_get", lambda: None)
    assert api.get("/symbols").status_code == 500
