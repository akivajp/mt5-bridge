import sys
import logging
import threading
import time

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Conditional import for MetaTrader5
if sys.platform == 'win32':
    try:
        import MetaTrader5 as mt5
    except ImportError:
        mt5 = None
        logger.warning("MetaTrader5 package not found")
else:
    mt5 = None

import pandas as pd
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import logging
from typing import Any, Optional, Dict, List, Union
from zoneinfo import ZoneInfo

_EPOCH = datetime(1970, 1, 1)


class ServerTimeUnknown(RuntimeError):
    """The offset between server time and UTC is not known / サーバー時刻と UTC の差が分からない"""

    def __init__(self) -> None:
        super().__init__(
            "The time zone of the trade server is not known yet, because no live quote has arrived "
            "(the market may be closed). Start the server with --server-timezone to set it, "
            "or with --no-utc to get server time"
        )


class ServerTimezone:
    """
    Time zone of the trade server, including its daylight saving rule.

    `spec` は、タイムゾーンの名前（Europe/Athens）、固定の時差（+3、+05:30）、またはその組み合わせ。
    ニューヨークの夏時間に合わせて GMT+2 / +3 を切り替えるサーバーは America/New_York+7 と書ける。

    Raises:
        ValueError: `spec` を読めないとき
    """

    def __init__(self, spec: str) -> None:
        self._zone, self._shift = self._parse(spec.strip())
        # Records come in long runs of close times, so look up each quarter of an hour only once /
        # 近い時刻のデータが大量に続くので、15分ごとに1回だけ調べる
        self._offset_at = lru_cache(maxsize=4096)(self._find_offset)

    @staticmethod
    def _parse(spec: str) -> tuple[ZoneInfo, int]:
        """Split into a zone and a shift in seconds / タイムゾーンと、そこからのずれ（秒）に分ける"""
        # The whole text first: names such as Etc/GMT+3 contain a sign / 符号を含む名前があるので、まず全体を名前とみなす
        match = re.fullmatch(r"(.*?)([+-])(\d{1,2})(?::?([0-5]\d))?", spec)
        candidates = [(spec, 0)]
        if match:
            shift = int(match[3]) * 3600 + int(match[4] or 0) * 60
            if shift <= 14 * 3600:
                candidates.append((match[1] or "UTC", -shift if match[2] == "-" else shift))
        for name, shift in candidates:
            try:
                return ZoneInfo(name), shift
            except (KeyError, ValueError, OSError):  # Unknown name, bad path, directory / 無い名前や、名前でないもの
                continue
        raise ValueError(f"Unknown time zone: {spec!r} (examples: Europe/Athens, America/New_York+7, +3)")

    def _find_offset(self, quarter: int) -> int:
        """Offset from UTC in seconds, for a server time in units of 15 minutes / 15分単位のサーバー時刻に対する差"""
        local = _EPOCH + timedelta(seconds=quarter * 900 - self._shift)
        offset = self._zone.utcoffset(local)
        assert offset is not None
        return int(offset.total_seconds()) + self._shift

    def to_utc(self, server_ts: int) -> int:
        """Convert server time to UTC; in the repeated hour at the end of DST, the first one is assumed.

        サーバー時刻を UTC にする。夏時間の終わりに2回ある1時間は、1回目とみなす
        """
        return server_ts - self._offset_at(server_ts // 900)

    def to_server(self, utc_ts: float) -> float:
        """Convert UTC to server time / UTC をサーバー時刻にする"""
        utc = (_EPOCH + timedelta(seconds=utc_ts)).replace(tzinfo=timezone.utc)
        offset = utc.astimezone(self._zone).utcoffset()
        assert offset is not None
        return utc_ts + offset.total_seconds() + self._shift


class MT5Handler:
    # サーバータイムゾーンオフセットとして現実的に取りうる範囲 (秒)。
    # 実在するブローカーのサーバー時間は概ね UTC-12 ～ UTC+14 に収まる。
    _MIN_OFFSET_SEC = -12 * 3600
    _MAX_OFFSET_SEC = 14 * 3600
    # 再推定時に許容するオフセットの変動幅 (秒)。
    # サーバーのタイムゾーンが変わるのは夏時間切り替え時のみで、その幅は最大1時間。
    _MAX_OFFSET_DRIFT_SEC = 3600
    # Codes from here down mean that the terminal did not answer (RES_E_INTERNAL_*) / これ以下のコードは端末との通信の失敗
    _RES_E_INTERNAL = -10000
    # Refusals caused by the values of the request: invalid volume, invalid stops / 数量・SL/TP の指定の誤りによる拒否
    _INVALID_VALUE_RETCODES = (10014, 10016)
    # How long the first request waits for a live quote, and the pause before waiting again (seconds) /
    # 最初の要求で新しいティックを待つ秒数と、待っても来なかったときに次に待つまでの秒数
    _OFFSET_WAIT_SEC = 2.5
    _OFFSET_WAIT_PAUSE_SEC = 60
    # Pause after a refused login (seconds) / ログインを拒否された後、次に試すまでの秒数
    _LOGIN_RETRY_SEC = 60

    def __init__(
        self,
        program_path: Optional[str] = None,
        login: Optional[int] = None,
        password: Optional[str] = None,
        server: Optional[str] = None,
        use_utc: bool = True,
        offset_ttl_hours: float = 6.0,
        server_timezone: Optional[ServerTimezone] = None
    ):
        self.connected = False
        self.program_path = program_path
        self.login = login
        self.password = password
        self.server = server
        self.use_utc = use_utc
        # If given, nothing is estimated / 指定があれば推定しない
        self.server_timezone = server_timezone
        self._server_offset_sec: Optional[int] = None
        # offsetキャッシュのTTL管理(長期間起動で古いoffsetが使われ続け、
        # 夏時間切り替えやMT5端末再接続後のサーバー時刻変動に追従できなくなる問題の対策)
        self._offset_updated_at: Optional[float] = None
        # Symbol of the last estimate, and unconfirmed estimates (offset, server time) by symbol /
        # 最後に推定に使ったシンボルと、シンボルごとの未確認の推定値（差、サーバー時刻）
        self._offset_symbol: Optional[str] = None
        self._offset_estimates: Dict[str, tuple[int, int]] = {}
        self._offset_ttl_sec: float = offset_ttl_hours * 3600.0
        self._offset_wait_after = 0.0
        # State of a refused login / 拒否されたログインの状態
        self._login_failed = False
        self._login_retry_at = 0.0
        # HTTP status for the latest failure in this thread; each request runs in one thread /
        # このスレッドで直近に起きた失敗の HTTP ステータス（1つの要求は1つのスレッドで処理される）
        self._failure = threading.local()
        # Tickets being closed now / 決済の処理中のチケット
        self._closing: set[int] = set()
        self._closing_lock = threading.Lock()

    def take_failure_status(self) -> int:
        """
        Return and clear the HTTP status that describes the latest failure (default: 500).

        失敗を None や False で返す各メソッドの戻り値を変えずに、理由を API に伝える。503 は、端末に
        接続できず、注文も送っていないときだけに使う（送った注文の結果が不明なときは 500 のまま）。
        """
        status = getattr(self._failure, "status", 500)
        self._failure.status = 500
        return status

    def _note_failed_call(self, symbol: Optional[str] = None) -> None:
        """Find out why a call that only reads data failed / データを読むだけの呼び出しが失敗した理由を調べる"""
        if mt5.last_error()[0] <= self._RES_E_INTERNAL:
            self._failure.status = 503
        elif symbol is not None and mt5.symbol_info(symbol) is None:
            # Without a connection, no symbol is found either / 接続が切れたときも、シンボルは見つからない
            self._failure.status = 503 if mt5.last_error()[0] <= self._RES_E_INTERNAL else 404

    def _send(self, request: Dict[str, Any]) -> Any:
        """
        Send an order; from here on, the failure may no longer be reported as "not sent".

        前に記録された理由（接続なしの 503 など）が残っていると、結果の分からない注文が「送っていない」と
        伝わり、再試行で二重の取引になる。送る直前に必ず消す。
        """
        self._failure.status = 500
        return mt5.order_send(request)

    def initialize(self) -> bool:
        """
        Initialize connection to MetaTrader 5 terminal.
        """
        self._failure.status = 503
        if not self._initialize():
            return False
        self._failure.status = 500
        return True

    def _initialize(self) -> bool:
        """Connect and log in / 接続してログインする"""
        # Do not repeat a refused login for every request / 拒否されたログインを、要求のたびに繰り返さない
        if self._login_failed and time.monotonic() < self._login_retry_at:
            return False

        # If path is specified, use it
        init_args = {}
        if self.program_path:
            init_args["path"] = self.program_path
            
        if mt5 is None:
            logger.error("MetaTrader5 is not available on this platform (Windows only).")
            self.connected = False
            return False

        if not mt5.initialize(**init_args):
            logger.error("initialize() failed, error code = %s", mt5.last_error())
            self.connected = False
            return False
            
        # A requested account is always used, or trading is refused. A missing password or server must not
        # silently mean "whatever account is open" /
        # 口座の指定があれば必ずその口座を使い、使えなければ接続しない。パスワードやサーバー名が無くても、
        # 端末で開いている別の口座を黙って使うことはしない
        if self.login is not None and not self._uses_requested_account():
            credentials = {"login": self.login}
            # Without a password, the terminal uses the one it has saved, but only if the server is given: login()
            # with the number alone fails with (-2, 'Terminal: Invalid params') /
            # パスワードを省くと端末に保存されたものが使われるが、サーバー名は必要（番号だけでは -2 で失敗する）
            if self.password:
                credentials["password"] = self.password
            if self.server:
                credentials["server"] = self.server
            if not mt5.login(**credentials):
                logger.error("failed to connect at account #%d, error code: %s", self.login, mt5.last_error())
                if not self.server:
                    logger.error("The account is not open in the terminal. Give its server name too (--mt5-server)")
                self.connected = False
                self._login_failed = True
                self._login_retry_at = time.monotonic() + self._LOGIN_RETRY_SEC
                return False
            logger.info("MT5 login successful")
        self._login_failed = False

        logger.info("MT5 initialized successfully")
        self.connected = True
        return True

    def _uses_requested_account(self) -> bool:
        """
        Whether a login without a password is unnecessary, because the terminal already uses the account.

        パスワードが保存されていない端末でも、すでに指定の口座を開いていればそのまま使えるようにする。
        パスワードの指定があるときは、これまでどおり必ずログインする。
        """
        if self.password:
            return False
        account = mt5.account_info()
        if account is None or account.login != self.login:
            return False
        return not self.server or account.server == self.server

    def check_connection(self) -> bool:
        """
        Check if connection is still alive using terminal_info.
        Attempt to reconnect if lost.
        """
        # After a refused login the terminal is alive, but with another account. Do not trade with it /
        # ログインに失敗しても端末は動いていて、別の口座に接続していることがある。その口座は使わない
        if mt5 is None or self._login_failed or not mt5.terminal_info():
            self.connected = False
            logger.warning("Connection lost. Attempting to reconnect...")
            return self.initialize()

        self.connected = True
        return True

    def shutdown(self):
        """
        Shutdown connection to MetaTrader 5.
        """
        if mt5 is not None:
            mt5.shutdown()
        self.connected = False
        logger.info("MT5 connection shutdown")

    def _is_plausible_offset(self, offset_sec: int) -> bool:
        """
        推定されたサーバータイムゾーンオフセットが妥当かどうかを判定する。

        市場クローズ中は symbol_info_tick() が直前の営業終了時のティックを返し続けるため、
        オフセットが「真の値 - 市場停止からの経過時間」として大幅に誤推定される。
        以下の2条件で明らかに不正な推定値を弾く。

        1. 実在するタイムゾーンの範囲 (UTC-12 ～ UTC+14) に収まっていること
        2. 既にオフセットが分かっている場合、そこから1時間を超えて小さくならないこと

        Args:
            offset_sec: 推定されたオフセット (秒)

        Returns:
            妥当と判断できる場合 True
        """
        if not (self._MIN_OFFSET_SEC <= offset_sec <= self._MAX_OFFSET_SEC):
            return False
        # An old tick can only make the estimate too small, so a larger value is always better /
        # 古いティックは推定値を小さくするだけなので、前より大きい値は常に正しいほうに近い
        if self._server_offset_sec is not None:
            if self._server_offset_sec - offset_sec > self._MAX_OFFSET_DRIFT_SEC:
                return False
        return True

    @staticmethod
    def _utc_now() -> float:
        """Current time as a unix timestamp / 現在時刻（UNIX タイムスタンプ）"""
        return time.time()

    def _offset_is_fresh(self) -> bool:
        """Whether a confirmed offset is still within its TTL / 確かな推定値が有効期限内か"""
        return self._offset_updated_at is not None and self._utc_now() - self._offset_updated_at < self._offset_ttl_sec

    def _update_server_offset(self, symbol: str):
        """
        Estimate server timezone offset relative to UTC using the given symbol's tick time.
        Offset = ServerTime - UTC.
        """
        if self.server_timezone is not None:
            return

        # TTL内ならキャッシュ使用。TTL超過で再計算(古いoffsetの永続キャッシュ問題を回避)。
        if self._offset_is_fresh():
            return

        # Ensure symbol is selected to get fresh tick
        if not mt5.symbol_select(symbol, True):
            logger.warning(f"Failed to select symbol {symbol} for offset calculation")

        tick = mt5.symbol_info_tick(symbol)
        server_ts = 0
        
        if tick is not None:
            server_ts = int(tick.time)
        else:
            logger.warning(f"Tick not available for {symbol}, trying last rate for offset")
            # Try to fetch just 1 bar of M1 to guess time
            rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 0, 1)
            if rates is not None and len(rates) > 0:
                server_ts = int(rates[0]['time'])
            else:
                logger.error(f"Could not determine server time for {symbol} (no tick, no rates)")
                return

        # Use simple utc timestamp
        utc_ts = self._utc_now()
        
        diff = server_ts - utc_ts
        # Round to nearest 15 minutes (900s) to handle latency and candle close lag
        rounded_diff = int(round(diff / 900) * 900)

        # The estimate is reliable once a newer tick of the same symbol gives the same value. While the
        # market is closed the tick does not advance /
        # 同じシンボルの新しいティックでも同じ値になれば、確かな推定とみなす。休場中はティックが進まない
        previous = self._offset_estimates.get(symbol)
        repeated = previous is not None and previous[0] == rounded_diff
        confirmed = repeated and server_ts > previous[1]
        if not repeated:
            self._offset_estimates[symbol] = (rounded_diff, server_ts)

        # 市場クローズ中の誤推定を採用しないよう妥当性を検証する。
        # 棄却時は _offset_updated_at を更新しないため、次回呼び出しで再試行され、
        # 市場再開後は速やかに正しいオフセットへ復帰する。
        if not self._is_plausible_offset(rounded_diff):
            if repeated:
                pass  # Already logged / 同じ値の警告を繰り返さない
            elif self._server_offset_sec is None:
                logger.error(
                    f"Implausible server timezone offset {rounded_diff}s discarded "
                    f"(using {symbol}, raw_diff={diff:.1f}s); market may be closed. "
                    f"Time correction is disabled until a valid offset is obtained."
                )
            else:
                logger.warning(
                    f"Implausible server timezone offset {rounded_diff}s discarded "
                    f"(using {symbol}, raw_diff={diff:.1f}s); "
                    f"keeping previous offset {self._server_offset_sec}s."
                )
            return

        # A smaller value is either the end of daylight saving (exactly one hour) or an old tick, for
        # example in the daily break. Wait until it is confirmed /
        # 前より小さい値は、夏時間の終わり（ちょうど1時間）か、日次の休場などで止まったティックによるもの
        drift = 0 if self._server_offset_sec is None else rounded_diff - self._server_offset_sec
        if drift < 0 and not (confirmed and drift == -self._MAX_OFFSET_DRIFT_SEC):
            return

        if self._server_offset_sec != rounded_diff:
            logger.info(f"Server timezone offset estimated: {rounded_diff}s (using {symbol}, raw_diff={diff:.1f}s)")
        self._server_offset_sec = rounded_diff
        self._offset_symbol = symbol
        # Until it is confirmed, estimate again on the next call / 確かになるまでは、次の呼び出しでも推定する
        if confirmed:
            self._offset_updated_at = utc_ts
            self._offset_estimates.clear()

    def _latest_symbol(self) -> Optional[str]:
        """Symbol in Market Watch with the latest quote / 気配値表示のうち、最後に値が付いたシンボル"""
        symbols = [s for s in mt5.symbols_get() or () if getattr(s, "visible", False)]
        return max(symbols, key=lambda s: getattr(s, "time", 0)).name if symbols else None

    def _require_server_offset(self, symbol: str) -> None:
        """
        Make sure that the offset is reliable, or raise ServerTimeUnknown.

        休場中のティックは止まっているので、そこから計算した差は数時間ずれうる。値の新しいティックが来て
        差を確認できるまでは、間違った時刻を黙って返さずに例外にする。一度確認できれば、休場中もその値を使う。
        """
        if not self.use_utc or self.server_timezone is not None:
            return
        self._update_server_offset(symbol)
        if self._offset_updated_at is not None:
            return
        if time.monotonic() >= self._offset_wait_after:
            # Usually the next quote arrives within a second. Another symbol may trade while this one does not /
            # 取引時間中なら、普通は1秒以内に次のティックが来る。このシンボルが休場でも、ほかは動いていることがある
            symbols = {symbol, self._latest_symbol() or symbol}
            deadline = time.monotonic() + self._OFFSET_WAIT_SEC
            while time.monotonic() < deadline:
                time.sleep(0.25)
                for name in symbols:
                    self._update_server_offset(name)
                if self._offset_updated_at is not None:
                    return
            # Do not make every request wait while the market is closed / 休場中に、要求のたびに待たせない
            self._offset_wait_after = time.monotonic() + self._OFFSET_WAIT_PAUSE_SEC
        raise ServerTimeUnknown()

    def time_warning(self, times: List[int]) -> Optional[str]:
        """
        Describe why converted times may be wrong, or return None.

        Args:
            times: 応答に含まれる時刻（変換後）
        """
        if not self.use_utc or self.server_timezone is not None or not times:
            return None
        if self._offset_updated_at is None:
            return (
                "The time zone of the trade server is not known yet, so times may be off by hours. "
                "Set --server-timezone"
            )
        # The rule of the server is unknown, so test the usual ones: US and European daylight saving /
        # サーバーの規則は分からないので、よく使われる米国と欧州の夏時間で調べる
        now = self._utc_now()
        times = [ts for ts in times if ts > 0] or [int(now)]
        samples = [*range(min(times), max(times), 30 * 86400), max(times)]
        for name in ("America/New_York", "Europe/London"):
            zone = ZoneInfo(name)
            current = datetime.fromtimestamp(now, tz=zone).utcoffset()
            if any(datetime.fromtimestamp(ts, tz=zone).utcoffset() != current for ts in samples):
                return (
                    "Times from the other side of a daylight saving change may be off by one hour. "
                    "Set --server-timezone"
                )
        return None

    def _to_server_time(self, utc_ts: float) -> float:
        """Convert UTC to server time for a query; the reverse of _apply_time_correction / 問い合わせ用の逆変換"""
        if not self.use_utc:
            return utc_ts
        if self.server_timezone is not None:
            return self.server_timezone.to_server(utc_ts)
        return utc_ts + (self._server_offset_sec or 0)

    def _query_time(self, utc_ts: float) -> datetime:
        """
        Server time to pass to MetaTrader5, never before 1970.

        タイムゾーンなしの datetime は使わない。Windows では 1970 年の直後の値を変換できず、
        「最初から」のつもりの start=0 がエラーになる。
        """
        return datetime.fromtimestamp(max(self._to_server_time(utc_ts), 0), tz=timezone.utc)

    def _apply_time_correction(self, ts: int) -> int:
        """Convert server timestamp to UTC if use_utc is True."""
        if not self.use_utc:
            return ts
        if self.server_timezone is not None:
            return self.server_timezone.to_utc(ts)
        # If offset not yet calculated, we can't correct yet (or assume 0)
        # We rely on _update_server_offset being called before or during.
        return int(ts - (self._server_offset_sec or 0))

    def _apply_time_correction_msc(self, ts_msc: int) -> int:
        """
        ミリ秒精度のサーバータイムスタンプをUTCへ変換する。

        MT5が返す time_msc は time と同じくサーバー時間基準であるため、
        秒精度側と同一のオフセットをミリ秒スケールで適用しないと、
        time と time_msc の間にサーバーのタイムゾーン分のズレが生じてしまう。

        Args:
            ts_msc: サーバー時間基準のミリ秒タイムスタンプ

        Returns:
            UTC基準のミリ秒タイムスタンプ。use_utc=False の場合は入力をそのまま返す。
        """
        if not self.use_utc:
            return ts_msc
        # time_msc が未設定(0)のレコードは補正すると負値になるため対象外とする
        if ts_msc == 0:
            return 0
        if self.server_timezone is not None:
            return self.server_timezone.to_utc(ts_msc // 1000) * 1000 + ts_msc % 1000
        return int(ts_msc - (self._server_offset_sec or 0) * 1000)

    def get_rates(self, symbol: str, timeframe_str: str, num_bars: int) -> Optional[List[Dict]]:
        """
        Get historical rates for a symbol.
        
        Args:
            symbol: Symbol name (e.g., "XAUUSD")
            timeframe_str: Timeframe string (e.g., "M1", "H1")
            num_bars: Number of bars to fetch
            
        Returns:
            List of dictionaries containing rate data, or None if failed.
        """
        if not self.connected:
            if not self.initialize():
                return None

        # Map timeframe string to MT5 constant
        tf_map = {
            "M1": mt5.TIMEFRAME_M1,
            "M5": mt5.TIMEFRAME_M5,
            "M15": mt5.TIMEFRAME_M15,
            "M30": mt5.TIMEFRAME_M30,
            "H1": mt5.TIMEFRAME_H1,
            "H4": mt5.TIMEFRAME_H4,
            "D1": mt5.TIMEFRAME_D1,
            "W1": getattr(mt5, "TIMEFRAME_W1", None),
            "MN1": getattr(mt5, "TIMEFRAME_MN1", None),
        }
        
        mt5_tf = tf_map.get(timeframe_str)
        if mt5_tf is None:
            logger.error(f"Invalid timeframe: {timeframe_str}")
            return None

        # Copy rates from current time backwards
        rates = mt5.copy_rates_from_pos(symbol, mt5_tf, 0, num_bars)
        
        if rates is None:
            logger.error(f"Failed to get rates for {symbol}")
            self._note_failed_call(symbol)
            return None
            
        self._require_server_offset(symbol)

        # Convert to list of dicts (handling numpy types)
        # rates is a numpy record array
        result = []
        for rate in rates:
            result.append({
                "time": self._apply_time_correction(int(rate['time'])),
                "open": float(rate['open']),
                "high": float(rate['high']),
                "low": float(rate['low']),
                "close": float(rate['close']),
                "tick_volume": int(rate['tick_volume']),
                "spread": int(rate['spread']),
                "real_volume": int(rate['real_volume'])
            })
            
        return result

    def get_rates_range(self, symbol: str, timeframe_str: str, date_from: datetime, date_to: datetime) -> Optional[List[Dict]]:
        """
        Get historical rates for a symbol within a date range.
        
        Args:
            symbol: Symbol name
            timeframe_str: Timeframe string
            date_from: Start date (datetime)
            date_to: End date (datetime)
            
        Returns:
            List of dictionaries containing rate data.
        """
        if not self.connected:
            if not self.initialize():
                return None

        # Map timeframe string to MT5 constant
        tf_map = {
            "M1": mt5.TIMEFRAME_M1,
            "M5": mt5.TIMEFRAME_M5,
            "M15": mt5.TIMEFRAME_M15,
            "M30": mt5.TIMEFRAME_M30,
            "H1": mt5.TIMEFRAME_H1,
            "H4": mt5.TIMEFRAME_H4,
            "D1": mt5.TIMEFRAME_D1,
            "W1": getattr(mt5, "TIMEFRAME_W1", None),
            "MN1": getattr(mt5, "TIMEFRAME_MN1", None),
        }
        
        mt5_tf = tf_map.get(timeframe_str)
        if mt5_tf is None:
            logger.error(f"Invalid timeframe: {timeframe_str}")
            return None

        # copy_rates_range はサーバー時間を受け取ることを期待するため、
        # UTC -> ServerTime の逆変換を適用する
        self._require_server_offset(symbol)
        
        server_from = self._query_time(date_from.timestamp())
        server_to = self._query_time(date_to.timestamp())

        rates = mt5.copy_rates_range(symbol, mt5_tf, server_from, server_to)
        
        if rates is None:
            logger.error(f"Failed to get rates range for {symbol} ({mt5.last_error()})")
            self._note_failed_call(symbol)
            return None
            
        result = []
        for rate in rates:
            result.append({
                "time": self._apply_time_correction(int(rate['time'])),
                "open": float(rate['open']),
                "high": float(rate['high']),
                "low": float(rate['low']),
                "close": float(rate['close']),
                "tick_volume": int(rate['tick_volume']),
                "spread": int(rate['spread']),
                "real_volume": int(rate['real_volume'])
            })
            
        return result

    def _read_tick(self, symbol: str) -> Optional[Any]:
        """
        Get the latest tick as it is, in server time.

        注文と決済は値段しか使わないので、時差が分からなくても止めないようにこちらを使う。
        """
        if not self.connected:
            if not self.initialize():
                return None
                
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            logger.error(f"Failed to get tick for {symbol}")
            self._note_failed_call(symbol)
        return tick

    def get_tick(self, symbol: str) -> Optional[Dict]:
        """
        Get latest tick data.
        """
        tick = self._read_tick(symbol)
        if tick is None:
            return None
        if self.use_utc and self.server_timezone is None and self._offset_updated_at is None:
            self._require_server_offset(symbol)
            # It may have waited, so do not return an old price / 待った場合に、古い値段を返さない
            tick = self._read_tick(symbol) or tick
        else:
            self._require_server_offset(symbol)

        return {
            "time": self._apply_time_correction(int(tick.time)),
            "time_msc": self._apply_time_correction_msc(int(tick.time_msc)),
            "bid": float(tick.bid),
            "ask": float(tick.ask),
            "last": float(tick.last),
            "volume": int(tick.volume)
        }

    def get_ticks_from(
        self,
        symbol: str,
        date_from: datetime,
        count: int,
        flags: str = "ALL"
    ) -> Optional[List[Dict]]:
        """
        指定日時から指定件数の過去ティックデータを取得する。
        
        Args:
            symbol: シンボル名 (例: "XAUUSD")
            date_from: 開始日時 (datetime, UTC推奨)
            count: 取得するティック数
            flags: ティックの種類 ("ALL", "INFO", "TRADE")
                   - ALL: すべてのティック
                   - INFO: Bid/Ask変更のティック
                   - TRADE: Last/Volume変更のティック
            
        Returns:
            ティックデータの辞書リスト、またはエラー時None
        """
        if not self.connected:
            if not self.initialize():
                return None
        
        # フラグのマッピング
        flag_map = {
            "ALL": mt5.COPY_TICKS_ALL,
            "INFO": mt5.COPY_TICKS_INFO,
            "TRADE": mt5.COPY_TICKS_TRADE,
        }
        mt5_flags = flag_map.get(flags.upper(), mt5.COPY_TICKS_ALL)
        
        # UTC -> ServerTime の逆変換を適用
        self._require_server_offset(symbol)
        
        server_from = self._query_time(date_from.timestamp())
        
        ticks = mt5.copy_ticks_from(symbol, server_from, count, mt5_flags)
        
        if ticks is None:
            logger.error(f"Failed to get ticks from {symbol}: {mt5.last_error()}")
            self._note_failed_call(symbol)
            return None
        
        if len(ticks) == 0:
            logger.warning(f"No ticks returned for {symbol} from {date_from}")
            return []
        
        # numpy配列を辞書リストに変換
        result = []
        for tick in ticks:
            result.append({
                "time": self._apply_time_correction(int(tick['time'])),
                "time_msc": self._apply_time_correction_msc(int(tick['time_msc'])),  # ミリ秒精度のタイムスタンプ (UTC)
                "bid": float(tick['bid']),
                "ask": float(tick['ask']),
                "last": float(tick['last']),
                "volume": int(tick['volume']),
                "flags": int(tick['flags']),  # ティック変更フラグ
            })
        
        return result

    def get_ticks_range(
        self,
        symbol: str,
        date_from: datetime,
        date_to: datetime,
        flags: str = "ALL"
    ) -> Optional[List[Dict]]:
        """
        指定日時範囲の過去ティックデータを取得する。
        
        Args:
            symbol: シンボル名 (例: "XAUUSD")
            date_from: 開始日時 (datetime, UTC推奨)
            date_to: 終了日時 (datetime, UTC推奨)
            flags: ティックの種類 ("ALL", "INFO", "TRADE")
            
        Returns:
            ティックデータの辞書リスト、またはエラー時None
        """
        if not self.connected:
            if not self.initialize():
                return None
        
        # フラグのマッピング
        flag_map = {
            "ALL": mt5.COPY_TICKS_ALL,
            "INFO": mt5.COPY_TICKS_INFO,
            "TRADE": mt5.COPY_TICKS_TRADE,
        }
        mt5_flags = flag_map.get(flags.upper(), mt5.COPY_TICKS_ALL)
        
        # UTC -> ServerTime の逆変換を適用
        self._require_server_offset(symbol)
        
        server_from = self._query_time(date_from.timestamp())
        server_to = self._query_time(date_to.timestamp())
        
        ticks = mt5.copy_ticks_range(symbol, server_from, server_to, mt5_flags)
        
        if ticks is None:
            logger.error(f"Failed to get ticks range for {symbol}: {mt5.last_error()}")
            self._note_failed_call(symbol)
            return None
        
        if len(ticks) == 0:
            logger.warning(f"No ticks returned for {symbol} in range {date_from} to {date_to}")
            return []
        
        # numpy配列を辞書リストに変換
        result = []
        for tick in ticks:
            result.append({
                "time": self._apply_time_correction(int(tick['time'])),
                "time_msc": self._apply_time_correction_msc(int(tick['time_msc'])),  # ミリ秒精度のタイムスタンプ (UTC)
                "bid": float(tick['bid']),
                "ask": float(tick['ask']),
                "last": float(tick['last']),
                "volume": int(tick['volume']),
                "flags": int(tick['flags']),  # ティック変更フラグ
            })
        
        return result

    def get_account_info(self) -> Optional[Dict]:
        """
        Get account information (balance, equity, etc.).
        """
        if not self.connected:
            if not self.initialize():
                return None
                
        account_info = mt5.account_info()
        if account_info is None:
            logger.error(f"Failed to get account info: {mt5.last_error()}")
            self._note_failed_call()
            return None
            
        return {
            "login": int(account_info.login),
            "balance": float(account_info.balance),
            "equity": float(account_info.equity),
            "margin": float(account_info.margin),
            "margin_free": float(account_info.margin_free),
            "margin_level": float(account_info.margin_level),
            "leverage": int(account_info.leverage),
            "currency": str(account_info.currency),
            "server": str(account_info.server)
        }

    def _find_positions(self, **filters: int) -> Optional[tuple]:
        """
        Call positions_get(); None only on a real error.

        「ポジションなし」と「取得の失敗」を区別する。失敗を空の一覧にすると、呼び出し側が
        ポジションが無いと思って重ねて注文してしまう。
        """
        positions = mt5.positions_get(**filters)
        if positions is None and mt5.last_error()[0] in (mt5.RES_S_OK, mt5.RES_E_NOT_FOUND):
            return ()
        return positions

    def get_positions(
        self,
        symbols: Optional[List[str]] = None,
        magic: Optional[int] = None,
    ) -> Optional[List[Dict]]:
        """
        Get current open positions with optional filtering.
        
        Args:
            symbols: If provided, only return positions for these symbols.
            magic: If provided, only return positions with this magic number.
        
        Returns:
            List of position dictionaries, or None if failed.
        """
        if not self.connected:
            if not self.initialize():
                return None
                
        positions = self._find_positions()
        if positions is None:
            logger.error(f"Failed to get positions: {mt5.last_error()}")
            self._note_failed_call()
            return None

        # Without this, the times stay in server time until some price is requested /
        # 価格の要求が一度も無いうちは、時刻がサーバー時刻のまま返ってしまう
        # An unknown offset is not an error here: callers must not take it for "no positions". See time_warning() /
        # 差が分からなくても、ここではエラーにしない。呼び出し側が「ポジションなし」と取り違えると危ない
        if self.use_utc and positions:
            self._update_server_offset(positions[0].symbol)

        result = []
        for pos in positions:
            # magic number フィルタ
            pos_magic = int(getattr(pos, "magic", 0))
            if magic is not None and pos_magic != magic:
                continue
            
            # symbol フィルタ
            pos_symbol = pos.symbol
            if symbols is not None and pos_symbol not in symbols:
                continue
            
            result.append({
                "ticket": int(pos.ticket),
                "symbol": pos_symbol,
                "type": "BUY" if pos.type == mt5.ORDER_TYPE_BUY else "SELL",
                "volume": float(pos.volume),
                "price_open": float(pos.price_open),
                # deep-trader 側で「自分のポジだけ」を安全に識別するために必要
                "comment": str(getattr(pos, "comment", "")),
                "magic": pos_magic,
                "sl": float(pos.sl),
                "tp": float(pos.tp),
                "price_current": float(pos.price_current),
                "profit": float(pos.profit),
                "time": self._apply_time_correction(int(pos.time)),
                "time_msc": self._apply_time_correction_msc(int(getattr(pos, "time_msc", 0)))
            })
            
        return result

    def get_history_deals(
        self,
        position: Optional[int] = None,
        ticket: Optional[int] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
    ) -> Optional[List[Dict]]:
        """
        Get historical deals (completed transactions).

        Only the first of `position`, `ticket` (of the order, not of the deal) and the period
        is used / position、ticket（約定ではなく注文のチケット）、期間のうち、最初に指定のあるものだけを使う
        """
        if not self.connected:
            if not self.initialize():
                return None

        # Determine timezone offset
        if self.use_utc and self.server_timezone is None and not self._offset_is_fresh():
            # Listing all symbols is slow, so prefer the one used before / 全シンボルの取得は遅いので、前に使ったものを優先する
            symbols = None if self._offset_symbol else mt5.symbols_get()
            if self._offset_symbol:
                self._require_server_offset(self._offset_symbol)
            elif symbols and len(symbols) > 0:
                self._require_server_offset(symbols[0].name)
            else:
                self._require_server_offset("XAUUSDz")

        if position is not None:
            deals = mt5.history_deals_get(position=position)
        elif ticket is not None:
            deals = mt5.history_deals_get(ticket=ticket)
        else:
            # An open end means "until now" or "from the beginning"; without both, the last 24 hours /
            # 片方だけの指定は「現在まで」「最初から」、両方とも無ければ直近24時間
            to_ts = date_to.timestamp() if date_to is not None else datetime.now(timezone.utc).timestamp()
            if date_from is not None:
                from_ts = date_from.timestamp()
            else:
                from_ts = 0 if date_to is not None else to_ts - 86400
            server_from = self._query_time(from_ts)
            server_to = self._query_time(to_ts)
            deals = mt5.history_deals_get(server_from, server_to)

        if deals is None:
            logger.error(f"Failed to get history deals: {mt5.last_error()}")
            self._note_failed_call()
            return None

        result = []
        for deal in deals:
            result.append({
                "ticket": int(deal.ticket),
                "order": int(deal.order),
                "time": self._apply_time_correction(int(deal.time)),
                "time_msc": self._apply_time_correction_msc(int(deal.time_msc)),
                "type": "BUY" if deal.type == 0 else "SELL" if deal.type == 1 else str(deal.type),
                "entry": "IN" if deal.entry == 0 else "OUT" if deal.entry == 1 else "INOUT" if deal.entry == 2 else str(deal.entry),
                "position_id": int(deal.position_id),
                "volume": float(deal.volume),
                "price": float(deal.price),
                "commission": float(deal.commission),
                "swap": float(deal.swap),
                "profit": float(deal.profit),
                "comment": str(getattr(deal, "comment", "")),
                "magic": int(deal.magic),
                "symbol": str(deal.symbol)
            })

        return result

    def send_order(
        self,
        symbol: str,
        order_type: str,
        volume: float,
        sl: float = 0.0,
        tp: float = 0.0,
        comment: str = "",
        magic: int = 123456,
    ) -> tuple[Optional[int], Optional[str]]:
        """
        Send a market order.
        
        Args:
            symbol: Symbol to trade.
            order_type: "BUY" or "SELL".
            volume: Lot size.
            sl: Stop Loss price.
            tp: Take Profit price.
            comment: Order comment.
            
        Returns:
            (ticket, None) if filled, (ticket, warning) if accepted but not confirmed as
            fully filled, (None, error) if failed.
        """
        # Anything but BUY used to become a SELL order / BUY 以外の文字列を、売り注文として扱わない
        order_type = order_type.upper()
        if order_type not in ("BUY", "SELL"):
            return None, f"Order type must be BUY or SELL: {order_type!r}"

        if not self.connected:
            if not self.initialize():
                message = "Could not connect to MT5"
                return None, message
                
        # Get current price for filling request
        tick = self._read_tick(symbol)
        if tick is None:
            message = f"Could not get a quote for {symbol}"
            logger.error(message)
            return None, message
            
        action = mt5.TRADE_ACTION_DEAL
        mt5_type = mt5.ORDER_TYPE_BUY if order_type == "BUY" else mt5.ORDER_TYPE_SELL
        price = float(tick.ask if order_type == "BUY" else tick.bid)
        
        base_request = {
            "action": action,
            "symbol": symbol,
            "volume": volume,
            "type": mt5_type,
            "price": price,
            "sl": sl,
            "tp": tp,
            "deviation": 20,  # Slippage tolerance
            "magic": magic,   # Magic number
            "comment": comment,
            "type_time": mt5.ORDER_TIME_GTC,
        }

        # filling の切り替えは「filling 起因の失敗」のときだけ行う。
        # 例: Invalid stops(10016) は filling を変えても解決しないので、総当たりしない。
        invalid_fill_retcode = getattr(mt5, "TRADE_RETCODE_INVALID_FILL", 10030)

        # まずはデフォルト（type_filling未指定）を試し、
        # 「Unsupported filling mode / Invalid filling」等の場合のみ filling を変えて再試行する。
        fillings = [
            None,
            mt5.ORDER_FILLING_IOC,
            mt5.ORDER_FILLING_FOK,
            mt5.ORDER_FILLING_RETURN,
        ]
        last_error: Optional[str] = None
        for filling in fillings:
            request = dict(base_request)
            if filling is not None:
                request["type_filling"] = filling
            filling_label = "default" if filling is None else str(filling)
            result = self._send(request)
            if result is None:
                # result=None は通信/端末側の問題の可能性が高く、filling を変えても改善しないことが多い
                error_code = mt5.last_error()
                last_error = f"order_send returned None with filling={filling_label} (error={error_code}). Request: {request}"
                logger.error(last_error)
                break
            if result.retcode == mt5.TRADE_RETCODE_DONE:
                logger.info(f"Order sent successfully: {result.order} (filling={filling_label})")
                return result.order, None
            # Accepted, though not (yet) filled in full. Reporting a failure would invite a second order /
            # 一部だけの約定や受付済みの注文は、もう有効になっている。失敗と返すと、再試行で二重の注文になる
            if result.retcode in (mt5.TRADE_RETCODE_DONE_PARTIAL, mt5.TRADE_RETCODE_PLACED):
                warning = (
                    f"Order accepted but not confirmed as fully filled ({result.retcode} {result.comment}, "
                    f"filled volume={result.volume} of {volume}); check the positions"
                )
                logger.warning("Order %s: %s", result.order, warning)
                return result.order, warning
            last_error = f"Failed with filling={filling_label} ({result.retcode} {result.comment})"
            logger.warning("Order send failed: %s", last_error)
            if int(result.retcode) in self._INVALID_VALUE_RETCODES:
                self._failure.status = 400

            # filling 起因の失敗（Unsupported/Invalid filling）のときだけ次の filling を試す。
            # それ以外（例: Invalid stops）は即座に中断して返す。
            if int(result.retcode) == int(invalid_fill_retcode) or "filling" in str(result.comment).lower():
                continue
            break
        message = last_error or "The order failed with every filling mode"
        return None, message

    def close_position(self, ticket: int) -> tuple[bool, str]:
        """
        Close an existing position.
        Returns: (success, message)
        """
        # Requests run in parallel threads. Two closes of one position must not both be sent /
        # 要求は並行して処理されるので、同じポジションの決済を二重に送らない
        with self._closing_lock:
            if ticket in self._closing:
                self._failure.status = 409
                return False, f"Position {ticket} is already being closed"
            self._closing.add(ticket)
        try:
            return self._close_position(ticket)
        finally:
            with self._closing_lock:
                self._closing.discard(ticket)

    def _close_position(self, ticket: int) -> tuple[bool, str]:
        """Send the closing order / 決済の注文を送る"""
        if not self.connected:
            if not self.initialize():
                return False, "Failed to connect to MT5"
                
        # Get position details to know volume and symbol
        positions = self._find_positions(ticket=ticket)
        if positions is None:
            message = f"Failed to look up position {ticket}: {mt5.last_error()}"
            self._note_failed_call()
            return False, message
        if len(positions) == 0:
            logger.error(f"Position {ticket} not found")
            self._failure.status = 404
            return False, f"Position {ticket} not found"
            
        pos = positions[0]
        symbol = pos.symbol
        volume = pos.volume
        
        # Determine opposite type
        order_type = mt5.ORDER_TYPE_SELL if pos.type == mt5.ORDER_TYPE_BUY else mt5.ORDER_TYPE_BUY
        
        # Get current price
        tick = self._read_tick(symbol)
        if tick is None:
            return False, f"Failed to get tick for {symbol}"
            
        price = float(tick.bid if order_type == mt5.ORDER_TYPE_SELL else tick.ask)
        
        base_request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": volume,
            "type": order_type,
            "position": ticket,
            "price": price,
            "deviation": 20,
            "magic": 123456,
            "comment": "Close position",
            "type_time": mt5.ORDER_TIME_GTC,
        }

        # filling の切り替えは「filling 起因の失敗」のときだけ行う。
        invalid_fill_retcode = getattr(mt5, "TRADE_RETCODE_INVALID_FILL", 10030)

        fillings = [
            None,
            mt5.ORDER_FILLING_IOC,
            mt5.ORDER_FILLING_FOK,
            mt5.ORDER_FILLING_RETURN,
        ]
        last_error: Optional[str] = None
        for filling in fillings:
            request = dict(base_request)
            if filling is not None:
                request["type_filling"] = filling
            filling_label = "default" if filling is None else str(filling)
            result = self._send(request)
            if result is None:
                error_code = mt5.last_error()
                last_error = f"order_send returned None with filling={filling_label} (error={error_code})"
                logger.error(last_error)
                # The first request may have been executed. On a netting account, a second one would
                # open the opposite position / 届いていた場合に送り直すと、ネッティング口座では反対のポジションが建つ
                break
            if result.retcode == mt5.TRADE_RETCODE_DONE:
                logger.info("Position %s closed successfully (filling=%s)", ticket, filling_label)
                return True, "Success"
            if result.retcode in (mt5.TRADE_RETCODE_DONE_PARTIAL, mt5.TRADE_RETCODE_PLACED):
                last_error = (
                    f"Close order accepted but not confirmed as fully filled ({result.retcode} {result.comment}, "
                    f"filled volume={result.volume} of {volume}); the position may be still open, "
                    "so check the positions before retrying"
                )
                logger.warning("Position %s: %s", ticket, last_error)
                break
            last_error = f"Failed with filling={filling_label} ({result.retcode} {result.comment})"
            logger.warning("Close position failed: %s", last_error)

            # filling 起因の失敗（Unsupported/Invalid filling）のときだけ次の filling を試す。
            # それ以外（例: Invalid stops）は即座に中断して返す。
            if int(result.retcode) == int(invalid_fill_retcode) or "filling" in str(result.comment).lower():
                continue
            break

        message = last_error or "Close position failed"
        return False, message

    def modify_position(self, ticket: int, sl: Optional[float], tp: Optional[float], update_sl: bool, update_tp: bool) -> tuple[bool, str]:
        """Adjust stop loss / take profit for an existing position."""

        if not update_sl and not update_tp:
            self._failure.status = 400
            return False, "Nothing to update"

        if not self.connected:
            if not self.initialize():
                return False, "Failed to connect to MT5"

        positions = self._find_positions(ticket=ticket)
        if positions is None:
            message = f"Failed to look up position {ticket}: {mt5.last_error()}"
            self._note_failed_call()
            return False, message
        if len(positions) == 0:
            logger.error(f"Position {ticket} not found")
            self._failure.status = 404
            return False, f"Position {ticket} not found"

        pos = positions[0]
        symbol = pos.symbol
        action = getattr(mt5, "TRADE_ACTION_SLTP", None)
        if action is None:
            logger.error("MT5 does not support TRADE_ACTION_SLTP")
            return False, "TRADE_ACTION_SLTP not available"

        sl_value = float(pos.sl or 0.0)
        tp_value = float(pos.tp or 0.0)

        if update_sl:
            sl_value = 0.0 if sl is None else float(sl)

        if update_tp:
            tp_value = 0.0 if tp is None else float(tp)

        request = {
            "action": action,
            "position": ticket,
            "symbol": symbol,
            "sl": sl_value,
            "tp": tp_value,
        }

        result = self._send(request)
        if result is None:
            logger.error("Modify position failed: result is None")
            return False, "order_send returned None"

        if result.retcode != mt5.TRADE_RETCODE_DONE:
            error_msg = f"{result.comment} ({result.retcode})"
            logger.error(f"Modify position failed: {error_msg}")
            if int(result.retcode) in self._INVALID_VALUE_RETCODES:
                self._failure.status = 400
            return False, error_msg

        logger.info(f"Protection updated for ticket {ticket}")
        return True, "Success"

    def get_market_book(self, symbol: str) -> Optional[List[Dict]]:
        """
        Get market depth (Level 2) data for a symbol.
        Automatically handles subscription.
        """
        if not self.connected:
            if not self.initialize():
                return None

        # Ensure symbol is selected
        if not mt5.symbol_select(symbol, True):
            logger.error(f"Failed to select symbol {symbol}")
            self._note_failed_call(symbol)
            return None

        # Subscribe to market book (must be done to use MarketBookGet)
        if not mt5.market_book_add(symbol):
            logger.error(f"Failed to subscribe to market book for {symbol}: {mt5.last_error()}")
            self._note_failed_call(symbol)
            return None

        # Retrieve the book
        items = mt5.market_book_get(symbol)
        if items is None:
            # Note: Sometimes it returns None if the book is not yet populated
            return []

        result = []
        for item in items:
            result.append({
                "type": "BUY" if item.type == mt5.BOOK_TYPE_BUY else 
                        "SELL" if item.type == mt5.BOOK_TYPE_SELL else 
                        "BUY_MARKET" if item.type == mt5.BOOK_TYPE_BUY_MARKET else
                        "SELL_MARKET" if item.type == mt5.BOOK_TYPE_SELL_MARKET else "OTHER",
                "price": float(item.price),
                "volume": float(item.volume),
                #"volume_real": float(item.volume_real)
                "volume_dbl": float(item.volume_dbl)
            })
        
        return result

    def get_symbols(self) -> Optional[List[str]]:
        """Get list of all available symbols in the terminal, or None if failed."""
        if not self.connected:
            if not self.initialize():
                return None

        symbols = mt5.symbols_get()
        if symbols is None:
            logger.error(f"Failed to get symbols: {mt5.last_error()}")
            self._note_failed_call()
            return None
        return [s.name for s in symbols]
