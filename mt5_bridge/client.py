import sys
import urllib.parse
import httpx
from typing import List, Dict, Optional, Any

def describe_error(e: httpx.HTTPError) -> str:
    """Describe an HTTP failure, with the reason given by the server / サーバーが返した理由を含めて失敗を説明する"""
    if isinstance(e, httpx.HTTPStatusError):
        return f"{e} {e.response.text}"
    if isinstance(e, httpx.TransportError) and not isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
        if e.request.method == "POST":
            # The server may have received it. Sending it again could trade twice /
            # サーバーには届いているかもしれないので、そのまま送り直すと二重の取引になりうる
            return f"{e} (no answer: the request may have been executed, so check the positions before retrying)"
    return str(e)

class BridgeClient:
    def __init__(self, base_url: str = "http://localhost:8000", api_key: Optional[str] = None):
        """
        Args:
            base_url: サーバーの URL
            api_key: サーバーの API キー（--api-key を付けて起動したサーバーに必要）
        """
        self.base_url = base_url.rstrip("/")
        # httpx に渡す引数（キーが無ければ何も足さない）
        self.auth: Dict[str, Any] = {"headers": {"X-API-Key": api_key}} if api_key else {}

        # Failure of the latest request, or None if it succeeded / 直近の要求の失敗（成功していれば None）
        self.last_error: Optional[str] = None
        # Warning of the server about the latest data, e.g. that times may be off /
        # 直近のデータについてのサーバーからの注意（時刻がずれている可能性など）
        self.last_warning: Optional[str] = None
        self._shown_warning: Optional[str] = None

    def _data(self, resp: httpx.Response) -> Any:
        """Return the data of a successful response / 成功した応答のデータを返す"""
        resp.raise_for_status()
        self.last_error = None
        warning = resp.headers.get("X-MT5-Bridge-Warning")
        self.last_warning = warning if isinstance(warning, str) else None
        if self.last_warning and self.last_warning != self._shown_warning:
            # Only once, not for every part of a long download / 分割して取得するたびに繰り返さない
            print(f"Warning: {self.last_warning}", file=sys.stderr)
            self._shown_warning = self.last_warning
        return resp.json()

    def _describe(self, e: httpx.HTTPError) -> str:
        """Describe a failure with the reason given by the server / サーバーが返した理由を含めて失敗を説明する"""
        self.last_error = describe_error(e)
        self.last_warning = None
        return self.last_error

    def _report(self, message: str, e: httpx.HTTPError) -> None:
        """Print a failure to stderr, keeping stdout for the data / 標準出力はデータ用なので、失敗は標準エラー出力に書く"""
        print(f"{message}: {self._describe(e)}", file=sys.stderr)

    def get_rates(self, symbol: str, timeframe: str = "M1", count: int = 1000) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/rates/{urllib.parse.quote(symbol, safe='')}"
        params = {"timeframe": timeframe, "count": count}
        try:
            resp = httpx.get(url, **self.auth, params=params, timeout=10.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            self._report("Error fetching rates", e)
            return []

    def get_rates_range(self, symbol: str, timeframe: str, start: int, end: int) -> List[Dict[str, Any]]:
        """
        日付範囲を指定して履歴レートを取得する。
        
        Args:
            symbol: シンボル名 (例: "XAUUSD")
            timeframe: 時間足 (例: "M1", "H1")
            start: 開始タイムスタンプ (UTC)
            end: 終了タイムスタンプ (UTC)
            
        Returns:
            レートデータの辞書リスト
        """
        url = f"{self.base_url}/rates_range/{urllib.parse.quote(symbol, safe='')}"
        params = {"timeframe": timeframe, "start": start, "end": end}
        try:
            resp = httpx.get(url, **self.auth, params=params, timeout=30.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            self._report("Error fetching rates range", e)
            return []

    def get_ticks_from(
        self,
        symbol: str,
        start: int,
        count: int = 1000,
        flags: str = "ALL"
    ) -> List[Dict[str, Any]]:
        """
        指定日時から過去ティックデータを取得する。
        
        Args:
            symbol: シンボル名 (例: "XAUUSD")
            start: 開始タイムスタンプ (UTC)
            count: 取得するティック数
            flags: ティックの種類 ("ALL", "INFO", "TRADE")
            
        Returns:
            ティックデータの辞書リスト
        """
        url = f"{self.base_url}/ticks_from/{urllib.parse.quote(symbol, safe='')}"
        params = {"start": start, "count": count, "flags": flags}
        try:
            # ティックデータは量が多い可能性があるためタイムアウトを長めに設定
            resp = httpx.get(url, **self.auth, params=params, timeout=60.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            self._report("Error fetching ticks from", e)
            return []

    def get_ticks_range(
        self,
        symbol: str,
        start: int,
        end: int,
        flags: str = "ALL"
    ) -> List[Dict[str, Any]]:
        """
        指定日時範囲の過去ティックデータを取得する。
        
        Args:
            symbol: シンボル名 (例: "XAUUSD")
            start: 開始タイムスタンプ (UTC)
            end: 終了タイムスタンプ (UTC)
            flags: ティックの種類 ("ALL", "INFO", "TRADE")
            
        Returns:
            ティックデータの辞書リスト
        """
        url = f"{self.base_url}/ticks_range/{urllib.parse.quote(symbol, safe='')}"
        params = {"start": start, "end": end, "flags": flags}
        try:
            # ティックデータは量が多い可能性があるためタイムアウトを長めに設定
            resp = httpx.get(url, **self.auth, params=params, timeout=120.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            self._report("Error fetching ticks range", e)
            return []

    def get_tick(self, symbol: str) -> Optional[Dict[str, Any]]:
        url = f"{self.base_url}/tick/{urllib.parse.quote(symbol, safe='')}"
        try:
            resp = httpx.get(url, **self.auth, timeout=5.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            self._report("Error fetching tick", e)
            return None

    def get_book(self, symbol: str) -> List[Dict[str, Any]]:
        """Get current market depth (Level 2)."""
        url = f"{self.base_url}/book/{urllib.parse.quote(symbol, safe='')}"
        try:
            resp = httpx.get(url, **self.auth, timeout=5.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            self._report("Error fetching market book", e)
            return []
    
    def get_account_info(self) -> Optional[Dict[str, Any]]:
        url = f"{self.base_url}/account"
        try:
            resp = httpx.get(url, **self.auth, timeout=5.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            self._report("Error fetching account info", e)
            return None
    
    def get_positions(self, symbols: Optional[List[str]] = None, magic: Optional[int] = None) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/positions"
        params = {}
        if symbols:
            params["symbols"] = ",".join(symbols)
        if magic is not None:
            params["magic"] = magic

        try:
            resp = httpx.get(url, **self.auth, params=params, timeout=5.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            self._report("Error fetching positions", e)
            return []
    
    def get_symbols(self) -> List[str]:
        """Get list of all available symbols."""
        url = f"{self.base_url}/symbols"
        try:
            resp = httpx.get(url, **self.auth, timeout=5.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            self._report("Error fetching symbols", e)
            return []
    
    def check_health(self) -> Dict[str, Any]:
        url = f"{self.base_url}/health"
        try:
            resp = httpx.get(url, **self.auth, timeout=5.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            return {"status": "error", "detail": self._describe(e)}

    def get_version(self) -> Dict[str, Any]:
        """
        現在稼働中の mt5-bridge サーバーのバージョンを取得します。

        Returns:
            バージョン情報を含む辞書
        """
        url = f"{self.base_url}/version"
        try:
            resp = httpx.get(url, **self.auth, timeout=5.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            return {"version": "unknown", "detail": self._describe(e)}

    def send_order(self, symbol: str, order_type: str, volume: float, sl: float = 0.0, tp: float = 0.0, comment: str = "", magic: int = 123456) -> Dict[str, Any]:
        url = f"{self.base_url}/order"
        data = {
            "symbol": symbol,
            "type": order_type,
            "volume": volume,
            "sl": sl,
            "tp": tp,
            "comment": comment,
            "magic": magic
        }
        try:
            resp = httpx.post(url, **self.auth, json=data, timeout=10.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            return {"status": "error", "detail": self._describe(e)}

    def close_position(self, ticket: int) -> Dict[str, Any]:
        url = f"{self.base_url}/close"
        data = {"ticket": ticket}
        try:
            resp = httpx.post(url, **self.auth, json=data, timeout=10.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            return {"status": "error", "detail": self._describe(e)}

    def modify_position(self, ticket: int, sl: Optional[float] = None, tp: Optional[float] = None) -> Dict[str, Any]:
        url = f"{self.base_url}/modify"
        data = {
            "ticket": ticket,
            "sl": sl,
            "tp": tp,
            "update_sl": sl is not None,
            "update_tp": tp is not None
        }
        try:
            resp = httpx.post(url, **self.auth, json=data, timeout=10.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            return {"status": "error", "detail": self._describe(e)}

    def get_history_deals(
        self,
        position: Optional[int] = None,
        ticket: Optional[int] = None,
        start: Optional[int] = None,
        end: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """
        取引履歴（約定履歴）を取得する。

        Args:
            position: ポジションIDによるフィルタ
            ticket: 注文のチケット番号によるフィルタ
            start: 開始タイムスタンプ (UTC)
            end: 終了タイムスタンプ (UTC)

        Returns:
            約定データの辞書リスト
        """
        url = f"{self.base_url}/history/deals"
        params = {}
        if position is not None:
            params["position"] = position
        if ticket is not None:
            params["ticket"] = ticket
        if start is not None:
            params["start"] = start
        if end is not None:
            params["end"] = end

        try:
            resp = httpx.get(url, **self.auth, params=params, timeout=30.0)
            return self._data(resp)
        except httpx.HTTPError as e:
            self._report("Error fetching history deals", e)
            return []
