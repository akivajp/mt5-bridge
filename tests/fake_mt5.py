"""A stand-in for the Windows-only MetaTrader5 module / Windows 専用の MetaTrader5 モジュールの代役"""

import time
from types import SimpleNamespace
from typing import Any, Optional


class FakeMT5:
    """Terminal with one account; it records orders instead of sending them.

    注文を送らずに記録するだけの端末。定数の値は MetaTrader5 5.0.6231 に合わせている。
    """

    RES_S_OK = 1
    RES_E_NOT_FOUND = -4
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_SLTP = 6
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    TRADE_RETCODE_PLACED = 10008
    TRADE_RETCODE_DONE = 10009
    TRADE_RETCODE_DONE_PARTIAL = 10010
    TRADE_RETCODE_INVALID_FILL = 10030
    TIMEFRAME_M1 = 1
    TIMEFRAME_M5 = 5
    TIMEFRAME_M15 = 15
    TIMEFRAME_M30 = 30
    TIMEFRAME_H1 = 16385
    TIMEFRAME_H4 = 16388
    TIMEFRAME_D1 = 16408
    COPY_TICKS_ALL = -1
    COPY_TICKS_INFO = 1
    COPY_TICKS_TRADE = 2
    BOOK_TYPE_SELL = 1
    BOOK_TYPE_BUY = 2
    BOOK_TYPE_SELL_MARKET = 3
    BOOK_TYPE_BUY_MARKET = 4

    def __init__(self) -> None:
        self.error: tuple[int, str] = (1, "Success")
        self.requests: list[dict[str, Any]] = []
        # Results of order_send, in order; the last one repeats / order_send の結果（最後の値を繰り返す）
        self.results: list[Any] = [self.result(self.TRADE_RETCODE_DONE)]
        self.positions: Optional[tuple[Any, ...]] = ()
        self.login_ok = True
        self.logins = 0
        self.login_args: dict[str, Any] = {}
        # Account that is open in the terminal / 端末で開いている口座
        self.account = SimpleNamespace(login=999, server="Other")
        self.offset = 3 * 3600
        # Server time of the latest tick; None means "now" / 最新ティックの時刻（None なら現在）
        self.tick_time: Optional[int] = None
        # Quotes so far; each one is a second newer than the last / 配信したティックの数（1つごとに1秒新しくする）
        self.quotes = 0
        # Bars and ticks, with their server times / 足とティックのサーバー時刻
        self.data_times: list[int] = []
        self.data_ranges: list[tuple[int, int]] = []
        self.deal_ranges: list[tuple[int, int]] = []
        self.book: list[Any] = []

    @staticmethod
    def result(retcode: int, comment: str = "", volume: float = 0.1) -> SimpleNamespace:
        return SimpleNamespace(retcode=retcode, order=77, comment=comment, volume=volume)

    @staticmethod
    def position(ticket: int = 5, type: int = 0) -> SimpleNamespace:
        now = int(time.time()) + 3 * 3600
        return SimpleNamespace(
            ticket=ticket, symbol="XAUUSD", type=type, volume=0.1, price_open=1.0, comment="", magic=9,
            sl=1.5, tp=2.5, price_current=1.0, profit=0.0, time=now, time_msc=now * 1000,
        )

    def initialize(self, **_: Any) -> bool:
        return True

    def account_info(self) -> SimpleNamespace:
        return self.account

    def login(self, **kwargs: Any) -> bool:
        self.logins += 1
        self.login_args = kwargs
        return self.login_ok

    def terminal_info(self) -> object:
        return object()

    def last_error(self) -> tuple[int, str]:
        return self.error

    def symbol_select(self, *_: Any) -> bool:
        return True

    def symbol_info(self, symbol: str) -> Optional[SimpleNamespace]:
        return SimpleNamespace(name=symbol) if symbol == "XAUUSD" else None

    def symbols_get(self) -> Optional[tuple[Any, ...]]:
        return (SimpleNamespace(name="XAUUSD"),)

    def symbol_info_tick(self, _: str) -> SimpleNamespace:
        self.quotes += 1
        now = int(time.time()) + self.offset + self.quotes if self.tick_time is None else self.tick_time
        return SimpleNamespace(time=now, time_msc=now * 1000, bid=1.0, ask=2.0, last=0.0, volume=0)

    def positions_get(self, ticket: Optional[int] = None) -> Optional[tuple[Any, ...]]:
        if self.positions is None or ticket is None:
            return self.positions
        return tuple(p for p in self.positions if p.ticket == ticket)

    def order_send(self, request: dict[str, Any]) -> Any:
        self.requests.append(request)
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]

    def history_deals_get(self, date_from: Any, date_to: Any) -> tuple[Any, ...]:
        self.deal_ranges.append((int(date_from.timestamp()), int(date_to.timestamp())))
        return ()

    def _data(self) -> list[dict[str, Any]]:
        names = ("open", "high", "low", "close", "tick_volume", "spread", "real_volume", "bid", "ask", "last", "volume", "flags")
        return [{"time": t, "time_msc": t * 1000 + 7, **dict.fromkeys(names, 1)} for t in self.data_times]

    def copy_rates_from_pos(self, *_: Any) -> list[dict[str, Any]]:
        return self._data()

    def copy_ticks_from(self, symbol: str, date_from: Any, *_: Any) -> list[dict[str, Any]]:
        return self.copy_rates_range(symbol, 0, date_from, date_from)

    def copy_rates_range(self, _: str, __: int, date_from: Any, date_to: Any) -> list[dict[str, Any]]:
        self.data_ranges.append((int(date_from.timestamp()), int(date_to.timestamp())))
        return self._data()

    def copy_ticks_range(self, symbol: str, date_from: Any, date_to: Any, _: int) -> list[dict[str, Any]]:
        return self.copy_rates_range(symbol, 0, date_from, date_to)

    def market_book_add(self, _: str) -> bool:
        return True

    def market_book_get(self, _: str) -> list[Any]:
        return self.book
