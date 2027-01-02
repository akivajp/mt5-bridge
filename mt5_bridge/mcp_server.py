"""
MCP server bridging Copilot CLI to MT5 Bridge.
"""

from __future__ import annotations

import os
import sys
import urllib.parse
from typing import Any, Dict, List, Optional, Literal

import httpx
from fastmcp import FastMCP

# Also runnable as a script / スクリプトとしても実行できるようにする
try:
    from .client import describe_error
except ImportError:
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from mt5_bridge.client import describe_error

BASE_URL = os.getenv("MT5_BRIDGE_BASE_URL", "http://localhost:8000")
# API key of the bridge, if it requires one / ブリッジの API キー（必要な場合）
API_KEY = os.getenv("MT5_BRIDGE_API_KEY")

mcp = FastMCP(
    "mt5-bridge",
    instructions=(
        #"Tools proxy the mt5-bridge FastAPI for chart data and trading. "
        #"Set MT5_BRIDGE_BASE_URL if the API is not at http://localhost:8000."
        "MT5を用いたチャートデータやポジション情報の取得、実際の取引注文を行います。"
        "レートの取得やチャート分析が求められた場合などは必ずこのツールを使用してください。"
    ),
)

def _quote(symbol: str) -> str:
    """Escape a symbol such as #AAPL or EUR/USD for a URL path / シンボルを URL のパスに使えるようにする"""
    return urllib.parse.quote(symbol, safe="")

def _request(
    method: str,
    path: str,
    *,
    json: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
) -> Any:
    # Single HTTP request wrapper with consistent error reporting / 一貫したエラーハンドリング付きのHTTPラッパー
    try:
        headers = {"X-API-Key": API_KEY} if API_KEY else {}
        with httpx.Client(base_url=BASE_URL, headers=headers, timeout=10.0) as client:
            response = client.request(method, path, json=json, params=params)
            response.raise_for_status()
            if response.headers.get("content-type", "").startswith("application/json"):
                return response.json()
            return response.text
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text
        raise RuntimeError(f"MT5 Bridge error {exc.response.status_code}: {detail}") from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Failed to reach MT5 Bridge: {describe_error(exc)}") from exc


@mcp.tool()
def health() -> Dict[str, Any]:
    """Check MT5 Bridge health / ブリッジのヘルスを確認"""
    return _request("GET", "/health")


@mcp.tool()
def get_version() -> Dict[str, Any]:
    """Get MT5 Bridge version / ブリッジのバージョンを確認"""
    return _request("GET", "/version")


@mcp.tool()
def get_rates(symbol: str, timeframe: str = "M1", count: int = 100) -> List[Dict[str, Any]]:
    """Fetch OHLCV bars / OHLCVバーを取得"""
    return _request("GET", f"/rates/{_quote(symbol)}", params={"timeframe": timeframe, "count": count})


@mcp.tool()
def get_tick(symbol: str) -> Dict[str, Any]:
    """Fetch latest tick / 最新ティックを取得"""
    return _request("GET", f"/tick/{_quote(symbol)}")


@mcp.tool()
def list_positions() -> List[Dict[str, Any]]:
    """List open positions / オープンポジション一覧"""
    return _request("GET", "/positions")


@mcp.tool()
def send_order(
    symbol: str,
    side: Literal["BUY", "SELL"],
    volume: float,
    sl: float = 0.0,
    tp: float = 0.0,
    comment: str = "",
) -> Dict[str, Any]:
    """Submit market order / 成行注文を送信"""
    payload = {"symbol": symbol, "type": side, "volume": volume, "sl": sl, "tp": tp, "comment": comment}
    return _request("POST", "/order", json=payload)


@mcp.tool()
def close_position(ticket: int) -> Dict[str, Any]:
    """Close position by ticket / チケット指定で決済"""
    return _request("POST", "/close", json={"ticket": ticket})


@mcp.tool()
def modify_position(
    ticket: int,
    sl: Optional[float] = None,
    tp: Optional[float] = None,
    update_sl: bool = False,
    update_tp: bool = False,
) -> Dict[str, Any]:
    """Update SL/TP for a position / ポジションのSL/TPを更新

    Prices that are not given stay as they are. To remove one, pass 0 /
    指定しない価格は変わらない。取り消すときは 0 を渡す
    """
    # A given price was ignored if its flag was missing / フラグを付け忘れた価格が、黙って無視されないようにする
    payload = {
        "ticket": ticket,
        "sl": sl,
        "tp": tp,
        "update_sl": update_sl or sl is not None,
        "update_tp": update_tp or tp is not None,
    }
    return _request("POST", "/modify", json=payload)


@mcp.tool()
def get_history_deals(
    position: Optional[int] = None,
    ticket: Optional[int] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch historical deals (completed transactions) / 取引履歴（約定履歴）を取得"""
    params = {}
    if position is not None:
        params["position"] = position
    if ticket is not None:
        params["ticket"] = ticket
    if start is not None:
        params["start"] = start
    if end is not None:
        params["end"] = end
    return _request("GET", "/history/deals", params=params)



if __name__ == "__main__":
    import argparse

    # Parse CLI args so operator can set API base URL and MCP listen address /
    # APIベースURLとMCP待受アドレスをCLI引数で設定
    parser = argparse.ArgumentParser(description="Run the MT5 Bridge MCP server (stdio by default, HTTP with --http)")
    parser.add_argument("--http", action="store_true", help="Run MCP over HTTP (default: stdio)")
    parser.add_argument("--api-base", default=BASE_URL, help="MT5 Bridge API base URL (default: env MT5_BRIDGE_BASE_URL or http://localhost:8000)")
    parser.add_argument("--host", default="127.0.0.1", help="MCP listen host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8001, help="MCP listen port (default: 8001)")
    args = parser.parse_args()

    # Override BASE_URL from CLI / CLI指定でBASE_URLを上書き
    #global BASE_URL
    BASE_URL = args.api_base

    if args.http:
        # The tools can trade, and MCP over HTTP has no authentication here /
        # 注文もできるツールなので、認証なしで外から届く状態なら知らせる
        if args.host not in ("127.0.0.1", "::1", "localhost"):
            print(
                f"WARNING: Anyone who can reach port {args.port} can trade through this MCP server. "
                "Use --host 127.0.0.1 unless you trust the whole network.",
                file=sys.stderr,
            )
        mcp.run(host=args.host, port=args.port, transport="http")
    else:
        mcp.run(transport="stdio")
