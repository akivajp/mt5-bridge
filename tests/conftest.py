"""Shared fixtures / 共通のフィクスチャ"""

import pytest

from fake_mt5 import FakeMT5
from mt5_bridge import main, mt5_handler


@pytest.fixture
def mt5(monkeypatch: pytest.MonkeyPatch) -> FakeMT5:
    """Replace the MetaTrader5 module and give the API a fresh handler / モジュールを差し替え、API のハンドラーを新しくする"""
    fake = FakeMT5()
    monkeypatch.setattr(mt5_handler, "mt5", fake)
    monkeypatch.setattr(main, "mt5_handler", mt5_handler.MT5Handler())
    return fake
